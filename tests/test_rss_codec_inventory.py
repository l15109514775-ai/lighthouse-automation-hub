"""Offline reconstruction of incomplete public HLS lists and scoped handoff."""
import json
import time
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.common import InfoExtractor
from adapters import ytdlp_whole_v4 as whole
from adapters.youtube_rss_replay import CHISE, SOURCE, project
from services.hub import rss_replay_discovery as rss, rss_track_check_v2 as check
from services.hub.errors import HubError
from services.hub.replay_fifo_v4 import ReplayFIFOV4
from services.hub.replay_multipart_v4 import validate_whole_replay_plan
from services.hub.youtube_download_v4 import transfer_plan, validate_transfer_plan
from services.hub.youtube_natural_plan_v3 import natural_source_plan,validate_natural_plan
from test_youtube_real_inventory_v5 import actual,plan
from test_whole_inventory_comparison_v1 import inventory


def hls_audio():
    manifest=('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="main",URI="audio.m3u8"\n')
    with YoutubeDL({'quiet':True,'cachedir':False},auto_init=False) as dl:
        dl.urlopen=lambda *args:pytest.fail('no network')
        formats,_=InfoExtractor(dl)._parse_m3u8_formats_and_subtitles(
            manifest,'https://fixture.invalid/index.m3u8',ext='mp4',entry_protocol='m3u8_native')
    row,=formats
    assert row['vcodec']=='none' and row.get('acodec') is None
    return row


@pytest.mark.parametrize('sample',['6wHqfDmNF0U','YsSXSIYtCoE'])
def test_hls_rendition_cannot_replace_verified_tracks(sample):
    fixture,raw,info=actual(sample)
    before=plan(fixture,raw,info)['source_plan_basis']
    side=hls_audio()
    if sample=='YsSXSIYtCoE':
        side.update(vbr=0,video_ext='none')
    info['formats'].insert(0,side)
    original=deepcopy(info)
    full=plan(fixture,raw,info)
    basis=full['source_plan_basis']
    assert info==original and 'fixture.invalid' not in json.dumps(basis)
    assert before['inventory_sha256']!=basis['inventory_sha256']
    assert basis['selected_formats']==before['selected_formats']
    assert [f['format_id'] for f in basis['selected_formats']]==['299','140']
    assert basis['source_inventory'][0]['acodec']=='opaque_hls'
    assert basis['source_inventory'][0]['fragmented']
    assert validate_whole_replay_plan(full,fixture['planning_policy'],official_raw=raw)==full
    assert validate_transfer_plan(transfer_plan(full))==transfer_plan(full)
    v3=natural_source_plan(raw,info,activated_at=fixture['planning_policy']['source_not_before'],
        observed_at=fixture['observed_at'],now=datetime.fromisoformat(fixture['observed_at']).timestamp())
    assert validate_natural_plan(v3,official_raw=raw)==v3


@pytest.mark.parametrize('change',[
    {'vcodec':None},{'vcodec':'avc1'},{'protocol':'https'},{'ext':'webm'},{'height':2160},
    {'fps':60},{'width':3840},{'has_drm':True},{'manifest_url':None},{'manifest_url':'file:///fake'},
    {'acodec':False},{'acodec':'invalid codec'},{'acodec':'mp4a.40.2','abr':500},
    {'abr':512.0,'tbr':512.0},{'vbr':1536},{'vbr':False},{'video_ext':'mp4'},
])
def test_uncertain_media_cannot_be_silently_ignored(change):
    fixture,raw,info=actual()
    info['formats'].insert(0,{**hls_audio(),**change})
    with pytest.raises(HubError):
        plan(fixture,raw,info)


def test_unclassified_direct_track_never_downgrades_to_next_tier():
    fixture,raw,info=actual()
    next(f for f in info['formats'] if f['format_id']=='299').pop('vcodec')
    with pytest.raises(HubError,match='YOUTUBE_NATURAL_CODEC_METADATA_INCOMPLETE') as caught:
        plan(fixture,raw,info)
    assert caught.value.codec_field=='video' and caught.value.review


@pytest.mark.parametrize('mutation',['removed','relabelled','higher_unknown','drm'])
def test_fresh_inventory_cannot_drop_or_relabel_bound_audio(inventory,mutation):
    info,binding=inventory
    info['formats'].insert(0,hls_audio())
    full=whole.plan_from_info(info,binding)
    binding={**binding,'whole_replay_plan':full,'source_plan':transfer_plan(full)}
    assert [f['format_id'] for f in whole.select_from_info(info,binding)]==['299','140']
    if mutation=='removed':
        info['formats'].pop(0)
    elif mutation=='relabelled':
        info['formats'][0].update(acodec='opus')
    elif mutation=='higher_unknown':
        info['formats'][0].update(vcodec=None,height=2160,width=3840,fps=60)
    else:
        info['formats'][0].update(has_drm=True)
    with pytest.raises(HubError):
        whole.select_from_info(info,binding)


@pytest.mark.parametrize('condition',['public','bad_job','bad_source','stale','dedicated','malformed','access','paused','other_error','replayed'])
def test_only_bound_public_metadata_gaps_request_one_dedicated_check(runtime,monkeypatch,condition):
    settings,store=runtime
    ReplayFIFOV4(settings,store).initialize()
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    monkeypatch.setenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED','1')
    now=time.time()
    utc=lambda ts:datetime.fromtimestamp(ts,timezone.utc).isoformat()
    vid='ownedABC123'
    entry={'video_id':vid,'channel_id':CHISE,'published_at':utc(now-500)}
    proof={'version':SOURCE,'atom':entry,'feed_sha256':'a'*64,'watch_sha256':'b'*64,'playability':'OK',
        'checked_at':now-303 if condition=='stale' else now,
        'video':{'videoId':vid,'channelId':CHISE,'title':'owned','lengthSeconds':'120','isPrivate':False,'isLiveContent':True},
        'microformat':{'externalChannelId':CHISE,'isUnlisted':False,'publishDate':entry['published_at'],'lengthSeconds':'120',
        'liveBroadcastDetails':{'isLiveNow':False,'startTimestamp':utc(now-400),'endTimestamp':utc(now-280)}}}
    raw=project(proof)
    mode='dedicated' if condition=='dedicated' else 'public'
    def observe(*args):
        if mode=='dedicated':raise HubError('YOUTUBE_RSS_SIGN_IN_REQUIRED',review=True)
        return 'ended',raw
    monkeypatch.setattr(rss,'observe',observe)
    feed={'channel_id':CHISE,'videos':[entry],'feed_sha256':'a'*64}
    rss.collect(store,feed,now-2000)
    job=store.claim('video',180,4,job_types=('rss_track_check_v2',))
    if condition=='replayed':
        store.enqueue('maintenance',vid+':dedicated','rss_track_check_v2','video',{'mode':'dedicated','video_id':vid},'replay-fifo-v4')
    payload={'ok':False,'job_id':job['job_id'],'source_id':vid,'stage':'plan','mode':mode,'live_status':'was_live',
        'initial_status':'OK','dedicated_session_loaded':mode=='dedicated','human_verification':False,
        'challenge_prompt':False,'format_count':50,'av_formats':44,'tracks':[],'verified_watch':raw,
        'error':'YOUTUBE_NATURAL_CODEC_METADATA_INCOMPLETE','plan_fault':'codec_metadata_incomplete',
        'codec_field':'audio','codec_index':4}
    if condition=='bad_job':payload['job_id']='another'
    if condition=='bad_source':payload['verified_watch']['id']='changed'
    if condition=='malformed':payload['codec_index']=True
    if condition=='access':payload['error']='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'
    if condition=='other_error':payload['error']='YOUTUBE_NATURAL_SOURCE_PLAN_INVALID'
    def probe(*args,**kw):
        if condition=='paused':
            with store.transaction() as db:
                db.execute('UPDATE youtube_acquisition_access SET paused=1')
        return SimpleNamespace(returncode=0,stdout=json.dumps(payload).encode())
    monkeypatch.setattr(check.subprocess,'run',probe)
    if condition=='public':
        assert check.run(settings,store,job)['candidate_state']=='pending_dedicated'
        assert rss.collect(store,feed,now-2000)=={}
    else:
        with pytest.raises(HubError):check.run(settings,store,job)
        assert store.query('SELECT state FROM replay_rss_candidates_v1')[0]['state']=='held'
    assert not store.query('SELECT * FROM youtube_videos') and not store.query('SELECT * FROM publications')
    assert len(store.query("SELECT 1 FROM jobs WHERE source_id=?",(vid+':dedicated',)))==int(condition in ('public','dedicated','replayed'))
    if condition=='access':assert store.query('SELECT paused FROM youtube_acquisition_access')[0]['paused']==1
