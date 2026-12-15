"""Real SQLite and parser, synthetic watch and public track responses only."""
from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace

import pytest

from adapters import youtube_rss_replay as rss
from services.hub import rss_replay_discovery as discovery, rss_track_check_v2 as worker
from services.hub.config import Settings
from services.hub.db import Store
from services.hub.errors import HubError
from services.hub.replay_fifo_v4 import ReplayFIFOV4


VID = 'sample_0001'
GENERIC = {'status':'ERROR','reason':'Transient player status'}


def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


@pytest.fixture
def case(runtime,monkeypatch):
    settings,store=runtime
    ReplayFIFOV4(settings,store).initialize()
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    monkeypatch.setattr(Settings,'load',lambda:settings)
    start=int(time.time())
    clock=[start]
    monkeypatch.setattr(discovery,'time',SimpleNamespace(time=lambda:clock[0]))
    entry=dict(video_id=VID,channel_id=rss.CHISE,published_at=iso(start-3600))
    feed=dict(channel_id=rss.CHISE,videos=[entry],feed_sha256='a'*64)
    ended={'playabilityStatus':{'status':'OK'},
           'videoDetails':dict(videoId=VID,channelId=rss.CHISE,title='Synthetic replay',
                               lengthSeconds='120',isPrivate=False,isLiveContent=True),
           'microformat':{'playerMicroformatRenderer':dict(externalChannelId=rss.CHISE,
               isUnlisted=False,publishDate=entry['published_at'],lengthSeconds='120',
               liveBroadcastDetails=dict(isLiveNow=False,startTimestamp=iso(start-200),endTimestamp=iso(start-80)))}}
    responses=[]
    calls=[]

    def request(url,domains,*,headers):
        assert headers is None and domains==['www.youtube.com']
        assert url=='https://www.youtube.com/watch?v='+VID
        calls.append(clock[0])
        reply=responses.pop(0)
        if isinstance(reply,BaseException):
            raise reply
        if callable(reply):
            reply=reply()
        status=reply if type(reply) is int else 200
        if isinstance(reply,dict) and 'status' in reply:
            reply={'playabilityStatus':reply}
        body=b'var ytInitialPlayerResponse = '+json.dumps(reply).encode()
        return SimpleNamespace(close=lambda:None),SimpleNamespace(status=status,read=lambda _:body)
    monkeypatch.setattr(rss,'open_request',request)
    def collect():
        return discovery.collect(Store(settings.db_path),feed,0)
    def row():
        return store.query('SELECT * FROM replay_rss_candidates_v1 WHERE video_id=?',(VID,))[0]
    def schedule(first=GENERIC):
        responses.append(first)
        assert collect()=={'retry':1}
        assert row()['error_code']==discovery.RECHECK_PENDING
        assert row()['next_check']==start+1800
        assert not store.query("SELECT 1 FROM events WHERE name='review.required'")
        assert not store.query('SELECT * FROM jobs')
        clock[0]=start+1800
    return SimpleNamespace(**locals())


def test_unknown_once_then_terminal_even_after_feed_refresh_and_restart(case):
    f=case
    f.schedule({'status':'UNKNOWN'})
    f.clock[0]-=1
    f.feed.update(feed_sha256='b'*64)
    f.entry['published_at']=iso(f.start-3000)
    assert f.collect()=={}
    assert f.calls==[f.start]
    f.clock[0]+=1
    f.responses.append(GENERIC)
    assert f.collect()=={'held':1}
    assert f.row()['error_code']==discovery.UNKNOWN
    f.clock[0]+=86400
    assert f.collect()=={} and f.calls==[f.start,f.start+1800]
    assert len(f.store.query("select 1 from events where name='review.required'"))==1
    assert not f.store.query('select * from jobs')
    decisions=[json.loads(item['outcome']) for item in f.store.query(
        "select outcome from audit where action='rss_watch_decision_v1' order by seq")]
    assert [(d['stage'],d['decision']) for d in decisions]==[('anonymous_watch','retry'),('anonymous_recheck','held')]
    assert decisions[-1]['feed_sha']=='b'*64


@pytest.mark.parametrize('reply',[
    {'status':'LOGIN_REQUIRED','reason':'unclassified prompt'},
    {'status':'ERROR','reason':'Sign in to continue'},
    {'status':'ERROR','reason':'You must be signed in'},
    {'status':'ERROR','reason':'Please log-in first'},
    {'status':'UNKNOWN','reason':'Account authorization required'},
    {'status':'ERROR','messages':['security check']},
    {'status':'ERROR','messages':['请先登录']},
    {'status':'ERROR','errorScreen':{'action':'AUTH_REQUIRED'}},
    {'status':'AGE_CHECK_REQUIRED'}, {'status':'UNKNOWN','reason':'Permission required'},
    {'status':'LOGIN_NEEDED'}, {'status':'UNPLAYABLE','reason':'Private video'},
    {'status':'ERROR','reason':'This video is members-only'},
])
def test_no_recheck_for_restrictions_or_untrusted_status(case,reply):
    f=case
    f.responses.append(reply)
    assert f.collect()=={'held':1}
    f.clock[0]+=86400
    assert f.collect()=={} and len(f.calls)==1
    assert not f.store.query('SELECT * FROM jobs')
    assert not f.store.query('SELECT 1 FROM audit WHERE action=?',(discovery.RECHECK_SCHEDULED,))


@pytest.mark.parametrize('reply,global_stop',[
    (401,True),(403,True),(429,True),
    ({'status':'ERROR','reason':'Unusual traffic'},True),
    ({'status':'LOGIN_REQUIRED','reason':'Sign in to confirm you’re not a bot'},True),
    ({'status':'ERROR','reason':'Access denied'},True),
    ({'status':'LOGIN_REQUIRED','reason':'Please sign in to continue.'},False),
    ({'status':'ERROR','reason':'Private video'},False),
    (TimeoutError(),False),
])
def test_recheck_never_upgrades_to_session_or_network_retry(case,reply,global_stop):
    f=case
    f.schedule()
    f.responses.append(reply)
    assert f.collect()=={'held':1}
    f.clock[0]+=86400
    assert f.collect()==({'access_paused':1} if global_stop else {})
    assert len(f.calls)==2 and not f.store.query('SELECT * FROM jobs')
    gate=f.store.query('SELECT * FROM youtube_acquisition_access')[0]
    assert bool(gate['paused'])==global_stop
    if reply==429:assert gate['error_code']=='YOUTUBE_DOWNLOAD_RATE_LIMITED'


def test_disappearing_feed_and_overlapping_collectors_cannot_duplicate(case):
    f=case
    f.schedule()
    f.feed['videos']=[]
    def overlapping():
        assert f.row()['error_code']==discovery.RECHECK_RUNNING
        assert f.collect()=={}
        with f.store.transaction() as db:
            assert db.execute('select count(*) from audit where action=?',(discovery.RECHECK_STARTED,)).fetchone()[0]==1
        return f.ended
    f.responses.append(overlapping)
    assert f.collect()=={'pending_public':1}
    assert f.collect()=={} and f.row()['state']=='pending_public'
    assert len(f.calls)==2
    assert f.store.query('select source_id,job_type from jobs')==[
        dict(source_id=VID+':public',job_type='rss_track_check_v2')]
    assert not f.store.query('select * from youtube_videos')
    assert not f.store.query('select * from replay_fifo_v4')


def test_concurrent_claim_uses_one_stale_snapshot(case):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    f=case
    f.schedule()
    before=f.row()
    barrier=threading.Barrier(2,timeout=10)
    def take():
        other=Store(f.settings.db_path)
        barrier.wait()
        return discovery._claim_recheck(other,before.copy(),True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(take) for _ in range(2)]
        assert {task.result() for task in futures}=={None,discovery.RECHECK_RUNNING}
    assert f.store.query('SELECT count(*) n FROM audit WHERE action=?',(discovery.RECHECK_STARTED,))==[{'n':1}]
    assert f.collect()=={} and len(f.calls)==1


def test_incomplete_recheck_does_not_select_dedicated(case):
    f=case
    f.schedule()
    f.ended['videoDetails'].pop('lengthSeconds')
    f.responses.append(f.ended)
    assert f.collect()=={'held':1}
    assert f.row()['error_code']=='YOUTUBE_RSS_PUBLIC_DETAILS_INCOMPLETE'
    assert not f.store.query('SELECT * FROM jobs')


def test_unbound_recheck_cannot_route_to_worker(case,monkeypatch):
    f=case
    f.schedule()
    monkeypatch.setattr(discovery,'observe',lambda *_:('ended',{'id':VID}))
    assert f.collect()=={'held':1}
    assert f.row()['error_code']=='RSS_RECHECK_EVIDENCE_INVALID'
    assert not f.store.query('SELECT * FROM jobs')


def test_interrupted_recheck_fails_closed_without_another_request(case):
    f=case
    f.schedule()
    f.responses.append(RuntimeError('simulated process exit'))
    with pytest.raises(RuntimeError):f.collect()
    assert f.collect()=={}
    f.clock[0]+=301
    assert f.collect()=={'held':1}
    assert f.row()['error_code']=='RSS_RECHECK_INTERRUPTED_REVIEW'
    assert len(f.calls)==2 and not f.store.query('select * from jobs')


def test_previous_hold_is_never_released_even_when_due(case):
    f=case
    f.responses.append(dict(status='LOGIN_REQUIRED',reason='Unknown prompt'))
    assert f.collect()=={'held':1}
    before=f.row()
    f.clock[0]+=86400
    f.entry['published_at']=iso(f.start-100)
    assert f.collect()=={} and f.row()==before and len(f.calls)==1


def test_paused_gate_preserves_due_item_and_disabled_policy_fails_closed(case,monkeypatch):
    f=case
    f.schedule()
    before=f.row()
    with f.store.transaction() as db:
        db.execute("update youtube_acquisition_access set paused=1,error_code='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'")
    assert f.collect()=={'access_paused':1} and f.row()==before
    monkeypatch.delenv('HUB_RSS_TRACK_POLICY')
    assert f.collect()=={'held':1} and f.row()['error_code']=='RSS_RECHECK_POLICY_CHANGED'
    assert len(f.calls)==1 and not f.store.query('select * from jobs')


def test_same_source_already_cleared_does_not_contact_platform(case):
    f=case
    f.schedule()
    evidence=f.store.enqueue('youtube',VID,'synthetic_history','video',{},'fixture')
    with f.store.transaction() as db:
        db.execute("update jobs set state='failed' where job_id=?",(evidence,))
        db.execute("insert into source_tombstones values('youtube',?,'OWNER_BACKLOG_CLEARED',?,?,'owner_clear_all')",
                   (VID,f.start,evidence))
    before=f.store.query('select * from jobs')
    assert f.collect()=={'held':1} and f.row()['error_code']=='RSS_RECHECK_SOURCE_CONFLICT'
    assert len(f.calls)==1 and f.store.query('select * from jobs')==before


def public_receipt(f,job):
    proof=dict(version=rss.SOURCE,atom=f.entry,feed_sha256=f.feed['feed_sha256'],
               watch_sha256='c'*64,checked_at=time.time(),playability='OK',
               video=f.ended['videoDetails'],microformat=f.ended['microformat']['playerMicroformatRenderer'])
    return dict(ok=True,stage='verified',verified_watch=rss.project(proof),mode='public',
                job_id=job['job_id'],source_id=VID,dedicated_session_loaded=False,live_status='was_live',
                tracks=[dict(kind=k,http=206,checked_bytes=1024,format_id=t)
                        for k,t in [('audio','140'),('video','299')]])


def test_success_enters_original_fifo_once_only_after_dual_track_evidence(case,monkeypatch):
    from test_replay_fifo_v4 import fifo,plan_one,inventory_fixture
    f=case
    original=fifo.__wrapped__((f.settings,f.store))
    channel=original.p['allowed_channel_ids'][0]
    for module in (rss,discovery,worker):
        monkeypatch.setattr(module,'CHISE',channel)
    f.entry['channel_id']=f.feed['channel_id']=channel
    f.ended['videoDetails']['channelId']=channel
    f.ended['microformat']['playerMicroformatRenderer']['externalChannelId']=channel
    f.schedule()
    f.responses.append(f.ended)
    assert f.collect()=={'pending_public':1}
    assert not original.q.register_all_observed()['registered']
    job=f.store.claim('video',180,4,job_types=('rss_track_check_v2',))
    receipt=public_receipt(f,job)
    def probe(argv,**kw):
        assert argv[-2]=='public'
        return SimpleNamespace(returncode=0,stdout=json.dumps(receipt).encode())
    with monkeypatch.context() as m:
        m.setattr(worker.subprocess,'run',probe)
        outcome=worker.run(f.settings,f.store,job)
    f.store.finish(job,'completed',result=outcome)
    assert f.collect()=={}
    assert len(original.q.register_all_observed()['registered'])==1
    assert original.q.register_all_observed()['registered']==[]
    _,info=inventory_fixture()
    info.update(id=VID,channel_id=channel,duration=120)
    original.clock[0]=time.time()
    plan_one(original,{VID:info})
    dispatch=original.q.enqueue_download_tick(original.handlers,original.whole,free_bytes=10**15)
    assert len(dispatch['created'])==1
    assert original.q.enqueue_download_tick(original.handlers,original.whole,free_bytes=10**15)['created']==[]
    assert len(f.store.query('select * from replay_fifo_dispatches_v4'))==1
    assert not f.store.query('select * from publications')


@pytest.mark.parametrize('outcome',['ok','login','partial','codec','missing_audio'])
def test_public_worker_still_requires_fresh_track_evidence(case,monkeypatch,outcome):
    f=case
    f.schedule()
    f.responses.append(f.ended)
    assert f.collect()=={'pending_public':1}
    job=f.store.claim('video',180,4,job_types=('rss_track_check_v2',))
    assert json.loads(f.row()['entry'])==f.entry and job['payload']['mode']=='public'
    receipt=public_receipt(f,job)
    if outcome in ('login','partial'):
        receipt.update(ok=False,error='YOUTUBE_RSS_SIGN_IN_REQUIRED' if outcome=='login' else 'YOUTUBE_RSS_PUBLIC_DETAILS_INCOMPLETE')
    if outcome=='codec':
        receipt.update(ok=False,error='YOUTUBE_NATURAL_CODEC_METADATA_INCOMPLETE',tracks=[],
                       stage='plan',plan_fault='codec_metadata_incomplete',initial_status='OK',
                       codec_field='video',format_count=10,codec_index=1,human_verification=False,
                       challenge_prompt=False,http_status=None)
        monkeypatch.setenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED','1')
        assert worker.public_codec_gap(receipt,f.row(),job)
    if outcome=='missing_audio':receipt['tracks']=receipt['tracks'][1:]
    def probe(argv,**kw):
        assert argv[-2]=='public'
        return SimpleNamespace(returncode=0,stdout=json.dumps(receipt).encode())
    monkeypatch.setattr(worker.subprocess,'run',probe)
    if outcome=='ok':
        assert worker.run(f.settings,f.store,job)['candidate_state']=='ended'
        assert f.store.query('select video_id from youtube_videos')==[{'video_id':VID}]
    else:
        with pytest.raises(HubError):worker.run(f.settings,f.store,job)
        assert f.row()['state']=='held' and not f.store.query('select * from youtube_videos')
    assert len(f.store.query('select * from jobs'))==1
    assert not f.store.query('select * from publications')
