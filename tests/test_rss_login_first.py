"""Synthetic channel, real SQLite, no credentials or provider calls."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import time

import pytest

from adapters.youtube_rss_replay import CHISE, SOURCE, project
from services.hub import rss_replay_discovery as d, rss_track_check_v2 as w
from services.hub.errors import HubError
from services.hub.replay_fifo_v4 import ReplayFIFOV4


VID='example1234'


def stamp(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


@pytest.fixture
def case(runtime,monkeypatch):
    settings,store=runtime
    ReplayFIFOV4(settings,store).initialize()
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    monkeypatch.setenv('HUB_RSS_LOGIN_FIRST','1')
    monkeypatch.setenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED','1')
    monkeypatch.setattr(d,'observe',lambda *_:pytest.fail('anonymous player request'))
    entry={'video_id':VID,'channel_id':CHISE,'published_at':stamp(time.time()-600)}
    feed={'channel_id':CHISE,'videos':[entry],'feed_sha256':'a'*64}
    assert d.collect(store,feed,0)=={'pending_dedicated':1}
    assert d.collect(store,feed,0)=={}
    assert not store.query("select * from youtube_videos")
    job=store.claim('video',300,4)
    assert job['source_id']==VID+':dedicated' and job['payload']['route']=='login_first'
    return settings,store,feed,job


def simulate(case,monkeypatch,error=None,status='OK',missing=False):
    settings,store,feed,job=case
    entry=feed['videos'][0]
    now=time.time()
    claimed=[]
    def run(cmd,**kwargs):
        assert cmd[-2]=='dedicated' and not claimed
        claimed.append(True)
        receipt=dict(job_id=job['job_id'],source_id=VID,mode='dedicated',dedicated_session_loaded=True,
            stage='player',initial_status=status,error=error,ok=False,tracks=[])
        if not error:
            proof={'version':SOURCE,'atom':entry,'feed_sha256':feed['feed_sha256'],'watch_sha256':'b'*64,'checked_at':now,
                'playability':'OK','video':{'videoId':VID,'channelId':CHISE,'title':'Example','lengthSeconds':'120',
                'isPrivate':False,'isLiveContent':True},'microformat':{'externalChannelId':CHISE,'isUnlisted':False,
                'publishDate':entry['published_at'],'lengthSeconds':'120','liveBroadcastDetails':{'isLiveNow':False,
                'startTimestamp':stamp(now-400),'endTimestamp':stamp(now-280)}}}
            tracks=[dict(kind='video',http=206,checked_bytes=1024,format_id='299')]
            if not missing:tracks.append(dict(kind='audio',http=206,checked_bytes=1024,format_id='140'))
            receipt.update(ok=True,stage='verified',verified_watch=project(proof),live_status='was_live',tracks=tracks)
        return SimpleNamespace(returncode=0,stdout=json.dumps(receipt).encode())
    monkeypatch.setattr(w.subprocess,'run',run)
    result=w.run(settings,store,job)
    store.finish(job,'completed',result=result)
    return result


def test_direct_and_duplicate(case,monkeypatch):
    settings,store,feed,job=case
    assert simulate(case,monkeypatch)['candidate_state']=='ended'
    assert d.collect(store,feed,0)=={}
    assert len(store.query('select * from youtube_videos'))==1
    assert len(store.query("select * from jobs where job_type='rss_track_check_v2'"))==1


@pytest.mark.parametrize('code,status,gate',[
    ('YOUTUBE_RSS_PLAYER_UNKNOWN','LOGIN_REQUIRED',True),
    ('YOUTUBE_PLAYER_CHALLENGE','LOGIN_REQUIRED',True),
    ('YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED','UNPLAYABLE',True),
    ('YOUTUBE_DOWNLOAD_RATE_LIMITED','UNKNOWN',True),
    ('YOUTUBE_RSS_SIGN_IN_REQUIRED','LOGIN_REQUIRED',True),
    ('YOUTUBE_SESSION_ACCOUNT_PIN_MISMATCH',None,True),
    ('YOUTUBE_RSS_ITEM_PRIVATE','LOGIN_REQUIRED',False),
    ('YOUTUBE_RSS_PLAYER_UNKNOWN','UNKNOWN',False),
    (None,'OK',False),
])
def test_no_automatic_fallback(case,monkeypatch,code,status,gate):
    settings,store,feed,job=case
    with pytest.raises(HubError):simulate(case,monkeypatch,code,status,missing=not code)
    assert bool(store.query('select paused from youtube_acquisition_access')[0]['paused'])==gate
    assert store.query('select state from replay_rss_candidates_v1')[0]['state']=='held'
    assert not store.query('select * from youtube_videos')
    assert not d.collect(store,feed,0).get('pending_dedicated')


@pytest.mark.parametrize('code',['YOUTUBE_RSS_NOT_ENDED','YOUTUBE_RSS_DURATION_UNCONFIRMED'])
def test_normal_wait(case,monkeypatch,code):
    settings,store,feed,job=case
    state='waiting_for_end' if code.endswith('NOT_ENDED') else 'waiting_for_processing'
    assert simulate(case,monkeypatch,code)['candidate_state']==state
    assert d.collect(store,feed,0)=={}
    if state=='waiting_for_end':
        feed['videos'][0]['published_at']=stamp(time.time()-450)
        feed['feed_sha256']='c'*64
    else:
        with store.transaction() as db:db.execute('update replay_rss_candidates_v1 set next_check=0')
    assert d.collect(store,feed,0)=={'pending_dedicated':1}
    new=store.claim('video',300,4)
    assert new['job_id']==job['job_id'] and new['attempts']==2
    assert simulate((settings,store,feed,new),monkeypatch)['candidate_state']=='ended'


def test_owner_once_cannot_retry_on_live(case,monkeypatch):
    settings,store,feed,job=case
    job['payload']['route']='owner_once'
    with store.transaction() as db:
        db.execute('update jobs set payload=? where job_id=?',(json.dumps(job['payload']),job['job_id']))
    with pytest.raises(HubError,match='YOUTUBE_RSS_NOT_ENDED'):simulate(case,monkeypatch,'YOUTUBE_RSS_NOT_ENDED')
    assert d.collect(store,feed,0)=={}


def test_pin_required_before_probe(case,monkeypatch):
    monkeypatch.delenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED')
    monkeypatch.setattr(w.subprocess,'run',lambda *_a,**_kw:pytest.fail('probe'))
    with pytest.raises(HubError,match='RSS_TRACK_SCOPE_CHANGED'):w.run(case[0],case[1],case[3])


def test_old_anonymous_permit_is_not_a_login_grant(case):
    settings,store,feed,_=case
    vid='example4321'
    with store.transaction() as db:d.record(db,vid,d.RECHECK_SCHEDULED,{'synthetic':True})
    feed['videos'][0]['video_id']=vid
    assert d.collect(store,feed,0)=={'held':1}
    assert not store.query("select * from jobs where source_id=?",(vid+':dedicated',))
