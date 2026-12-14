"""Synthetic H.264 + AAC only. No requests, credentials or public posts."""
import os
import sys
from pathlib import Path
import json
import subprocess
import pytest
from services.hub import rolling_replay as rolling
from services.hub.errors import HubError
from adapters.media_tools import inspect_media,packet_evidence,empty_evidence
from adapters.ytdlp_replay import source_packet_evidence

@pytest.fixture
def tracks(tmp_path):
    def ff(*args):
        subprocess.run(['ffmpeg','-nostdin','-loglevel','error',*args],cwd=tmp_path,check=True,timeout=30)
    ff('-f','lavfi','-i','testsrc2=size=320x180:rate=60','-t','7','-c:v','libx264','-threads','1','-g','60','-pix_fmt','yuv420p','v.mp4')
    ff('-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','7','-c:a','aac','a.m4a')
    return [tmp_path/'v.mp4',tmp_path/'a.m4a']

@pytest.mark.skipif(sys.platform!='linux',reason='Linux controlled descriptor muxing')
def test_streamed_parts(tmp_path,tracks):
    check=lambda:None
    spec=dict(parts=3,cap=2_000_000,floor=0,headroom=0,seconds=7,timeout=15)
    expected=source_packet_evidence(tracks,check)
    combined=empty_evidence()
    tmp=rolling.temporary(tmp_path/'parts-v4')
    hashes=[]
    for i in range(3):
        info,rows=rolling.produce(tracks,tmp,spec,i,check)
        hashes.append(info['sha256'])
        actual=inspect_media(tmp,include_frame_rates=True)
        combined=packet_evidence(tmp,actual['stream_types'],initial=combined)
        assert len(list(tmp.parent.iterdir()))==1
        assert actual['stream_config']['video']['width']==320
        rolling.discard_temp(tmp)
    assert combined==expected
    for i in range(3):
        assert rolling.produce(tracks,tmp,spec,i,check)[0]['sha256']==hashes[i]
    assert len(set(hashes))==3


def test_capacity(monkeypatch):
    p=dict(planning_policy=dict(raw_track_release_after_verified_merge=True,
        prefer_single_whole_passthrough_v5=True,max_parts=32,max_part_seconds=36000,
        max_part_bytes=14_000_000_000,disk_floor_bytes=15*1024**3,workspace_overhead_bytes=32_000_000,
        max_total_packets=64_000_000,max_processing_seconds=7200),duration=42900.,
        whole_budget=dict(source_tracks_bytes=25_394_214_517,required_working_bytes=52_996_429_034))
    assert rolling.enabled(p) is None
    spec=rolling.strategy(p)
    assert spec['parts']==3 and spec['free_bytes']==55_756_341_877
    monkeypatch.setenv('HUB_DIRECT_REPLAY','1')
    if sys.platform=='linux':
        assert rolling.evaluate(p,spec['free_bytes'],{})['state']=='ready'
        assert rolling.evaluate(p,spec['free_bytes']-1,{})['state']=='waiting_resource'
    p.update(duration=36000)
    p['whole_budget']['source_tracks_bytes']=14_000_000_000
    assert rolling.strategy(p) is None


@pytest.mark.skipif(sys.platform!='linux',reason='Linux synthetic worker')
def test_lifecycle(tmp_path,tracks,monkeypatch):
    import sys
    from services.hub import replay_parts_v5 as parts
    from services.hub.db import encode
    from services.hub.youtube_download_v4 import STATE
    from types import SimpleNamespace
    sys.path.insert(0,str(Path(parts.__file__).resolve().parents[2]/'tests'))
    from conftest import runtime
    from test_replay_fifo_v4 import fifo
    from test_replay_delivery_v5 import delivery
    from test_replay_parts_v5 import publisher
    from adapters import media_tools
    # Change only the size boundary for a one-second real H264/AAC pair.
    def spec(plan):
        return dict(model=rolling.MODEL,parts=2,cap=8_000_000,floor=0,headroom=0,seconds=1.,
                    working_bytes=12_000_000,free_bytes=12_000_000,max_seconds=36000,
                    source_bytes=plan['whole_budget']['source_tracks_bytes'],packets=50000,timeout=60)
    monkeypatch.setattr(rolling,'strategy',spec)
    monkeypatch.setenv('HUB_DIRECT_REPLAY','1')
    monkeypatch.setattr(rolling.shutil,'disk_usage',lambda x: SimpleNamespace(free=80_000_000_000))
    video=tmp_path/'v1080.mp4'
    audio=tmp_path/'audio.m4a'
    for arg in (['-i','testsrc2=size=1920x1080:rate=60','-t','1','-g','15','-c:v','libx264','-preset','ultrafast','-threads','1',str(video)],
                ['-i','sine=frequency=440:sample_rate=48000','-t','1','-c:a','aac',str(audio)]):
        subprocess.run(['ffmpeg','-v','error','-nostdin','-f','lavfi',*arg],check=True,timeout=25)
    f=fifo.__wrapped__(runtime.__wrapped__(tmp_path))
    f=delivery.__wrapped__(f,(video,audio),monkeypatch)
    monkeypatch.setattr(parts,'MAX_SINGLE_BYTES',8_000_000)
    monkeypatch.setattr(parts,'MAX_SINGLE_SECONDS',0.85)
    f=publisher.__wrapped__(f)
    src=f.db.get(f.job['job_id'])
    manifest=src['result'][STATE]['delivery_v5']
    assert manifest['processing_model']==rolling.MODEL
    area=Path(manifest['manifest']).parent.parent
    assert not (area/'original.mp4').exists() and not list((area/'parts-v4').glob('*.mp4'))
    group=f.groups.create(src['job_id'])
    ids=f.db.query('select child_job_id from replay_part_children_v5 where parent_job_id=? order by part_index',(group,))
    assert len(ids)==2
    service=parts.ReplayPartVideoWeb(f.s,f.db,part_index=0)
    job,binding,_=service.snapshot(ids[0]['child_job_id'],write=False)
    rolling.ensure_selected(service,job,binding)
    rolling.ensure_selected(service,job,binding)
    service.snapshot(job['job_id'])
    first=Path(binding['file'])
    assert first.is_file()
    two=parts.ReplayPartVideoWeb(f.s,f.db,part_index=1)
    child,second,_=two.snapshot(ids[1]['child_job_id'],write=False)
    with pytest.raises(HubError):
        rolling.ensure_selected(two,child,second)
    assert first.exists() and not Path(second['file']).exists()
    assert len(list(area.glob('stream-*')))==2
    assert not f.db.query('select * from publications')
    # Simulate success only at the existing public lookup boundary.
    monkeypatch.setattr(two,'_previous_parts_complete',lambda *args:None)
    original=rolling.produce
    def failed(*args):
        raise HubError('OWNED_SIMULATED_INTERRUPT',review=True)
    monkeypatch.setattr(rolling,'produce',failed)
    with pytest.raises(HubError,match='OWNED_SIMULATED_INTERRUPT'):
        rolling.ensure_selected(two,child,second)
    assert not first.exists() and len(list(area.glob('stream-*')))==2
    monkeypatch.setattr(rolling,'produce',original)
    rolling.ensure_selected(two,child,second)
    assert not first.exists() and Path(second['file']).is_file()
    two.snapshot(child['job_id'])
    assert len(f.db.query("select 1 from audit where action='rolling_release_done_v1'"))==1
    assert len(list(area.glob('stream-*')))==2 and not f.db.query('SELECT 1 FROM publications')
    assert f.calls==['owned_track_copy_not_youtube']


@pytest.mark.skipif(sys.platform!='linux',reason='Linux file controls')
def test_protection(tracks,tmp_path):
    spec=dict(parts=3,cap=2_000_000,floor=10**15,headroom=0,seconds=7,timeout=15)
    tmp=rolling.temporary(tmp_path/'staging')
    before=tracks[0].read_bytes()
    with pytest.raises(HubError,match='DISK_LOW'):
        rolling.produce(tracks,tmp,spec,0,lambda:None)
    assert not tmp.exists()
    tmp.symlink_to(tracks[0])
    with pytest.raises(HubError):
        rolling.discard_temp(tmp)
    assert tracks[0].read_bytes()==before
