"""SQLite and synthetic transport only. Never use an enrolled account or the network."""
from datetime import datetime, timezone
import json
import socket
import time
from types import SimpleNamespace
import uuid
from zoneinfo import ZoneInfo

import pytest

from adapters.youtube_rss_replay import CHISE, SOURCE, project
from services.hub import ops_youtube as ops
from services.hub.budget import Budget
from services.hub.db import encode
from services.hub.errors import HubError
from services.hub.locks import resource_guard
from test_replay_fifo_v4 import fifo, seed, plan_one
from test_youtube_download_v4 import configure_v4


def utc(value):
    return datetime.fromtimestamp(value,timezone.utc).isoformat()


@pytest.fixture()
def pending(fifo,monkeypatch):
    f=configure_v4(fifo)
    f.q.initialize()
    f.vid='fakeTOPIC01'
    now=time.time()
    f.at=now-3800
    f.feed='a'*64
    f.entry=dict(video_id=f.vid,channel_id=CHISE,published_at=utc(now-7200))
    f.req=dict(mode='execute',video_id=f.vid,revision=9,feed_sha=f.feed,
               cooldown_seconds=3600,approval_id=str(uuid.uuid4()),
               expires_at=now+24*3600,probe_sha256='f'*64)
    f.calls=0
    with f.db.transaction() as db:
        db.execute("""CREATE TABLE replay_rss_candidates_v1(
            video_id TEXT PRIMARY KEY,entry TEXT NOT NULL,feed_sha TEXT NOT NULL,
            state TEXT NOT NULL,next_check REAL NOT NULL,error_code TEXT)""")
        db.execute("INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,'held',?,?)",
                   (f.vid,encode(f.entry),f.feed,f.at+1800,ops.REASON))
        db.execute("""UPDATE youtube_acquisition_access SET paused=1,error_code=?,
            revision=9,not_before=?,updated_at=?""",(ops.REASON,f.at,f.at))
        db.execute("INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)",
                   (f.at,'system:youtube-access','pause_acquisition',ops.PROVIDER,ops.REASON))
        for name,stamp,data in (
            ('pipeline.stalled',f.at+.01,dict(queue='video',provider=ops.PROVIDER,code=ops.REASON,
                                              job_id=None,manual_resume_required=True)),
            ('review.required',f.at+.02,dict(source_id=f.vid,code=ops.REASON))):
            db.execute('INSERT INTO events(event_id,name,occurred_at,data) VALUES(?,?,?,?)',
                       (str(uuid.uuid4()),name,stamp,encode(data)))

    def no_network(*args,**kwargs):
        pytest.fail('offline test contacted network')
    monkeypatch.setattr(socket.socket,'connect',no_network)
    monkeypatch.setattr(ops.Settings,'load',lambda:f.s)
    monkeypatch.setattr(ops,'_context',lambda *_:None)
    monkeypatch.setattr(ops.shutil,'disk_usage',lambda *_:SimpleNamespace(free=10**12))

    def fake(attempt):
        f.calls+=1
        assert f.calls==1 and attempt.video==f.vid
        attempt.check()
        assert f.db.query("SELECT paused FROM youtube_acquisition_access")==[{'paused':1}]
        assert f.db.query("SELECT target FROM audit WHERE action=? ORDER BY seq",(ops.RESERVED,))==[
            {'target':f.vid}]*(2 if 'prior_disk_probe_id' in attempt.req else 1)
        assert not f.db.query("SELECT * FROM youtube_videos WHERE video_id=?",(f.vid,))
        b=Budget(f.db,{ops.PROVIDER:dict(max_call_usd=0,paid_authorized=False,daily_usd=0,
                                         monthly_usd=0,daily_calls=50,monthly_calls=100)})
        for _ in range(3):
            b.finish(b.reserve(ops.PROVIDER,attempt.probe_id),'done')
        proof={'version':SOURCE,'atom':f.entry,'feed_sha256':f.feed,'watch_sha256':'b'*64,
               'checked_at':time.time(),'playability':'OK',
               'video':dict(videoId=f.vid,channelId=CHISE,title='owned',lengthSeconds='120',
                            isPrivate=False,isLiveContent=True),
               'microformat':dict(externalChannelId=CHISE,isUnlisted=False,publishDate=f.entry['published_at'],
                                  lengthSeconds='120',liveBroadcastDetails=dict(isLiveNow=False,
                                    startTimestamp=utc(now-6800),endTimestamp=utc(now-6680)))}
        result=dict(job_id=attempt.probe_id,mode='dedicated',source_id=f.vid,stage='verified',ok=True,
                    verified_watch=project(proof),initial_status='OK',challenge_prompt=False,
                    human_verification=False,dedicated_session_loaded=True,live_status='was_live',
                    required_free_bytes=19*10**9,provider_requests=3,http_responses=3,
                    tracks=[dict(kind=k,http=206,checked_bytes=1024,format_id=fmt) for k,fmt in
                            (('video','299'),('audio','140'))])
        return result
    f.fake=fake
    monkeypatch.setattr(ops,'_probe',fake)
    return f


def closed(f):
    assert f.db.query('SELECT paused FROM youtube_acquisition_access')==[{'paused':1}]
    assert not f.db.query("SELECT 1 FROM youtube_videos WHERE video_id=?",(f.vid,))
    assert not f.db.query("SELECT 1 FROM replay_fifo_v4 WHERE source_id=?",(f.vid,))
    assert not f.db.query("SELECT 1 FROM jobs WHERE source_id=?",(f.vid,))
    assert not f.db.query("SELECT 1 FROM audit WHERE action='rss_dual_track_admitted_v2'")


def test_unrelated_item_hold_cannot_block_owner_grant(pending):
    f=pending
    with f.db.transaction() as db:
        db.execute("INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,'held',0,?)",
                   ('otherSRC123','{}','e'*64,'YOUTUBE_RSS_ITEM_PRIVATE'))
    assert ops.main(dict(f.req,mode='check'))['ok']
    assert f.calls==0
    closed(f)


def test_dry_run_and_atomic_success(pending):
    f=pending
    dry=ops.main(dict(f.req,mode='check'))
    assert dry==dict(ok=True,code='OPS_YT_READY',consumed=False,resumed=False,provider_requests=0)
    assert not f.calls and not f.db.query('SELECT * FROM api_calls')
    closed(f)
    response=ops.main(f.req)
    assert response['ok'] and response['resumed'] and response['provider_requests']==3
    assert f.db.query('SELECT revision,paused,error_code FROM youtube_acquisition_access')==[
        dict(revision=10,paused=0,error_code=None)]
    assert f.db.query("SELECT state,error_code FROM replay_rss_candidates_v1")==[dict(state='ended',error_code=None)]
    assert f.db.query("SELECT state,source_api FROM youtube_videos")==[dict(state='ended',source_api=SOURCE)]
    assert len(f.db.query("SELECT * FROM audit WHERE action='resume_acquisition'"))==1
    assert len(f.db.query("SELECT * FROM audit WHERE action='rss_dual_track_admitted_v2'"))==1
    assert not f.db.query('SELECT * FROM jobs') and not f.db.query('SELECT * FROM publications')
    assert not ops.main(f.req)['ok'] and f.calls==1
    assert len(f.db.query('SELECT * FROM api_calls'))==3
    assert f.db.query('PRAGMA foreign_key_check')==[]


@pytest.mark.parametrize('change',[
    {'mode':'retry'},{'revision':True},{'revision':8},{'cooldown_seconds':20},
    {'video_id':'../../etc/passwd'},{'feed_sha':'e'*64},{'approval_id':''},
    {'expires_at':float('nan')},{'expires_at':1},{'secret':'fixture-should-never-appear'},
    {'probe_sha256':'../bad'}])
def test_approval_is_closed_by_default(pending,change):
    f=pending
    reply=ops.main(dict(f.req,**change))
    assert not reply['ok'] and not reply['consumed'] and not f.calls
    assert 'fixture-should-never-appear' not in json.dumps(reply)
    assert not ops.main(None)['ok'] and not ops.main({})['ok']
    closed(f)


def test_existing_lease_blocks_and_cooldown_cannot_consume_permit(pending):
    f=pending
    with resource_guard(f.s.root/'data/locks/video'):
        assert ops.main(f.req)['code']=='HEAVY_RESOURCE_BUSY'
    deferred=ops.main(dict(f.req,cooldown_seconds=7200))
    assert deferred['code']=='OPS_YT_COOLDOWN' and deferred['next_eligible_at']==f.at+7200
    assert not f.calls and not f.db.query("SELECT 1 FROM audit WHERE action=?",(ops.RESERVED,))
    closed(f)


def test_full_day_keeps_gate_closed_and_does_not_pay_for_a_probe(pending):
    f=pending
    for i in range(4):
        raw,info=seed(f,i)
        f.q.register_all_observed()
        plan_one(f,{raw['id']:info})
        jid=f.q.enqueue_download_tick(f.handlers,f.whole,free_bytes=10**12)['created'][0]
        with f.db.transaction() as db:
            db.execute("UPDATE jobs SET state='completed' WHERE job_id=?",(jid,))
            db.execute("UPDATE replay_fifo_v4 SET state='completed' WHERE download_job_id=?",(jid,))
    reply=ops.main(f.req)
    assert reply['code']=='OPS_YT_DAILY_FULL'
    assert datetime.fromtimestamp(reply['next_eligible_at'], ZoneInfo('Asia/Shanghai')).hour==0
    assert not f.calls and not f.db.query('SELECT 1 FROM api_calls')
    closed(f)


@pytest.mark.parametrize('reason',[
    'YOUTUBE_RSS_SIGN_IN_REQUIRED','YOUTUBE_RSS_WATCH_HTTP_401','YOUTUBE_RSS_WATCH_HTTP_403',
    'YOUTUBE_RSS_WATCH_HTTP_429','YOUTUBE_DOWNLOAD_RATE_LIMITED','YOUTUBE_PLAYER_CHALLENGE',
    'YOUTUBE_SIGN_IN_REQUIRED','YOUTUBE_AGE_RESTRICTED','YOUTUBE_REGION_RESTRICTED',
    'YOUTUBE_SESSION_AUTH_EXPIRED','YOUTUBE_NATURAL_POST_LIVE_NOT_READY'])
def test_explicit_denial_or_processing_is_never_reclassified(pending,reason):
    f=pending
    with f.db.transaction() as db:
        db.execute('UPDATE replay_rss_candidates_v1 SET error_code=?',(reason,))
    assert not ops.main(f.req)['ok'] and not f.calls
    closed(f)


@pytest.mark.parametrize('case',['prior_attempt','tombstone','duplicate','another_held','missing_event','job_rejection','paused'])
def test_scope_is_narrower_than_a_generic_pause(pending,case):
    f=pending
    if case in ('tombstone','duplicate'):
        evidence=f.db.enqueue('maintenance','owned-record','owner_check','system',{},'test')
    with f.db.transaction() as db:
        if case=='prior_attempt':
            db.execute("INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)",
                       (f.at,'worker:acquisition','rss_track_check_started_v2',f.vid,'{}'))
        if case=='tombstone':
            db.execute("INSERT INTO source_tombstones VALUES(?,?,?,?,?,?)",
                       ('youtube',f.vid,'OWNER_BACKLOG_CLEARED',f.at,evidence,'owner_clear_all'))
        if case=='duplicate':
            db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       ('key',evidence,'bilibili','youtube',f.vid,'account','video','unknown',None,None,f.at))
        if case=='another_held':
            db.execute("INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,'held',0,?)",
                       ('ownedXYZ123','{}','b'*64,ops.REASON))
        if case=='missing_event':
            db.execute("DELETE FROM events WHERE name='review.required'")
        if case=='job_rejection':
            db.execute("UPDATE events SET data=json_set(data,'$.job_id','a-job') WHERE name='pipeline.stalled'")
        if case=='paused':
            db.execute("UPDATE pipelines SET paused=1 WHERE name='video'")
    assert not ops.main(f.req)['ok'] and not f.calls
    closed(f)


@pytest.mark.parametrize('fault',['challenge','login','wrong_track','short_range','both_video','stale_watch',
                                  'over_budget','wrong_count','missing_ledger','disk','drift','duplicate','transaction'])
def test_no_commit_or_retry_after_reserved_failure(pending,monkeypatch,fault):
    f=pending
    def tampered(attempt):
        v=f.fake(attempt)
        if fault=='challenge':v['challenge_prompt']=True
        if fault=='login':v['initial_status']='LOGIN_REQUIRED'
        if fault=='wrong_track':v['tracks'][1]['http']=200
        if fault=='short_range':v['tracks'][1]['checked_bytes']=1000
        if fault=='both_video':v['tracks'][1]['kind']='video'
        if fault=='stale_watch':v['verified_watch']['source_evidence']['checked_at']-=60
        if fault=='over_budget':v['provider_requests']=v['http_responses']=25
        if fault=='wrong_count':v['provider_requests']=4
        if fault=='disk':v['required_free_bytes']=10**13
        with f.db.transaction() as db:
            if fault=='missing_ledger':db.execute("UPDATE api_calls SET state='reserved'")
            if fault=='drift':db.execute("UPDATE youtube_acquisition_access SET revision=10")
            if fault=='duplicate':
                db.execute("INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)",
                           (f.at,'worker:acquisition','rss_track_check_started_v2',f.vid,'{}'))
            if fault=='transaction':
                db.execute("""CREATE TRIGGER no_open BEFORE UPDATE OF paused ON youtube_acquisition_access
                              BEGIN SELECT RAISE(ABORT,'private-raw-message'); END""")
        return v
    monkeypatch.setattr(ops,'_probe',tampered)
    result=ops.main(f.req)
    assert result['consumed'] and not result['ok'] and not result['resumed']
    assert 'private-raw-message' not in json.dumps(result)
    assert not ops.main(dict(f.req,approval_id=str(uuid.uuid4())))['ok']
    assert f.calls==1 and len(f.db.query('SELECT 1 FROM api_calls'))==3
    closed(f)


def test_disk_guard_keeps_unconsumed_approval(pending,monkeypatch):
    f=pending
    floor=15*1024**3
    monkeypatch.setattr(ops.shutil,'disk_usage',lambda *_:SimpleNamespace(free=floor))
    result=ops.main(f.req)
    assert result['code']=='DISK_LOW' and not result['consumed'] and not f.calls
    assert result['capacity']==dict(stage='access_guard',required_free_bytes=floor+1,
                                    available_bytes=floor,shortfall_bytes=1)
    closed(f)


@pytest.mark.parametrize('duration',[120,120.0,120.5])
def test_verified_plan_shortfall_is_audited_once(pending,monkeypatch,duration):
    f=pending
    from services.hub.replay_multipart_v4 import _assemble
    from services.hub.youtube_highest_plan_v2 import OUTPUT_ALLOWANCE_BYTES
    size=2_000_000_000
    basis=dict(video_id=f.vid,channel_id=CHISE,source_bytes=size,
               planned_output_max_bytes=size+OUTPUT_ALLOWANCE_BYTES,duration=duration,
               source_actual_start_time=utc(f.at-7200),source_actual_end_time=utc(f.at-7080))
    required=_assemble(basis,f.whole)['whole_budget']['required_free_bytes']
    free=required-1
    def valid(attempt):
        return dict(f.fake(attempt),required_free_bytes=required,source_bytes=size,duration=duration)
    monkeypatch.setattr(ops,'_probe',valid)
    monkeypatch.setattr(ops.shutil,'disk_usage',lambda *_:SimpleNamespace(free=free))
    result=ops.main(f.req)
    assert result['consumed'] and result['code']=='OPS_YT_VERIFIED' and result['resumed']
    assert result['capacity']==dict(stage='verified_tracks_plan',required_free_bytes=free+1,
                                    available_bytes=free,shortfall_bytes=1)
    rows=f.db.query('SELECT outcome FROM audit WHERE action=?',(ops.FINISHED,))
    ident=str(uuid.uuid5(uuid.UUID(f.req['approval_id']),f'{f.vid}:9'))
    assert len(rows)==1 and json.loads(rows[0]['outcome'])==dict(result,probe_id=ident)
    assert not ops.main(f.req)['ok'] and f.calls==1
    assert f.db.query('SELECT paused FROM youtube_acquisition_access')==[{'paused':0}]
    assert f.db.query('SELECT state FROM youtube_videos')==[{'state':'ended'}]
    assert not f.db.query('SELECT 1 FROM jobs')
    assert not f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')


@pytest.mark.parametrize('seconds',[False,True,'120',None,0,-1,float('nan'),float('inf'),10**20])
def test_capacity_rejects_invalid_duration(pending,monkeypatch,seconds):
    def invalid(attempt):
        return dict(pending.fake(attempt),source_bytes=2_000_000_000,duration=seconds)
    monkeypatch.setattr(ops,'_probe',invalid)
    monkeypatch.setattr(ops.shutil,'disk_usage',lambda *_:SimpleNamespace(free=18*10**9))
    result=ops.main(pending.req)
    assert result['code']=='OPS_YT_INVALID_CAPACITY' and not result['resumed']
    closed(pending)


def test_verified_plan_exact_fit_is_accepted(pending,monkeypatch):
    monkeypatch.setattr(ops.shutil,'disk_usage',lambda *_:SimpleNamespace(free=19*10**9))
    assert ops.main(pending.req)['resumed']


@pytest.mark.parametrize('bad',[None,True,0,19e9,2**63])
def test_invalid_capacity_is_not_a_disk_alarm(pending,monkeypatch,bad):
    def invalid(attempt):
        return dict(pending.fake(attempt),required_free_bytes=bad)
    monkeypatch.setattr(ops,'_probe',invalid)
    result=ops.main(pending.req)
    assert result['code']=='OPS_YT_INVALID_CAPACITY' and 'capacity' not in result
    closed(pending)


@pytest.mark.parametrize('change',['ok','legacy','cooldown','no_new_grant','wrong_probe','wrong_revision','previous_denial',
                                   'previous_open','ledger_error','lease_active','feed_change','same_approval'])
def test_prior_disk_probe_requires_distinct_owner_grant(pending,change):
    f=pending
    old=str(uuid.uuid4())
    probe=str(uuid.uuid5(uuid.UUID(old),f'{f.vid}:9'))
    prior=dict(mode='dedicated',probe_id=probe,approval_id=old,started=f.at+1,expires_at=f.at+150,
               feed_sha=f.feed,revision=9,probe_sha256=f.req['probe_sha256'],cooldown_seconds=3600)
    end=dict(consumed=True,resumed=False,ok=False,code='DISK_LOW',probe_id=probe,provider_requests=3)
    req=dict(f.req,prior_disk_probe_id=probe)
    if change in ('legacy','cooldown'):prior.pop('cooldown_seconds')
    if change=='cooldown':req['cooldown_seconds']=7200
    if change=='no_new_grant':req.pop('prior_disk_probe_id')
    if change=='wrong_probe':req['prior_disk_probe_id']=str(uuid.uuid5(uuid.UUID(old),'other'))
    if change=='wrong_revision':prior['revision']=8
    if change=='previous_denial':end['code']=ops.REASON
    if change=='previous_open':end['resumed']=True
    if change=='lease_active':prior['expires_at']=time.time()+30
    if change=='feed_change':prior['feed_sha']='b'*64
    if change=='same_approval':req['approval_id']=old
    with f.db.transaction() as db:
        for i in range(3):
            db.execute("""INSERT INTO api_calls(call_id,provider,job_id,started_at,finished_at,
                          cost_usd,state,units) VALUES(?,?,?,?,?,0,?,1)""",
                       (str(uuid.uuid4()),ops.PROVIDER,probe,f.at+2,f.at+3,
                        'failed' if change=='ledger_error' else 'done'))
        for action,note,at in [(ops.RESERVED,prior,f.at+1),(ops.FINISHED,end,f.at+4)]:
            db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                       (at,'maintenance',action,f.vid,encode(note)))
        db.execute('INSERT INTO events(event_id,name,occurred_at,data) VALUES(?,?,?,?)',
                   (str(uuid.uuid4()),'review.required',f.at+4,encode(dict(source_id=f.vid,code=end['code']))))
    result=ops.main(req)
    if change in ('ok','legacy'):
        assert result['ok'] and result['resumed'] and f.calls==1
        assert not ops.main(req)['ok'] and f.calls==1
        assert len(f.db.query('SELECT 1 FROM audit WHERE action=?',(ops.FINISHED,)))==2
    else:
        assert not result['ok'] and f.calls==0
        closed(f)


def test_crash_after_reservation_is_terminal(pending,monkeypatch):
    f=pending
    def crash(attempt):
        f.calls+=1
        raise SystemExit(70)
    monkeypatch.setattr(ops,'_probe',crash)
    with pytest.raises(SystemExit):
        ops.main(f.req)
    blocked=ops.main(f.req)
    assert not blocked['ok'] and blocked['consumed'] and blocked['code']=='OPS_YT_ALREADY_CONSUMED'
    assert f.calls==1
    closed(f)


@pytest.mark.parametrize('http',[401,403,429])
def test_http_rejection_keeps_closed_and_honors_retry_after(pending,monkeypatch,http):
    f=pending
    before=time.time()
    def refused(attempt):
        f.calls+=1
        gate=ops._Pacing(attempt)
        gate.response(http,None,attempt.probe_id)
    monkeypatch.setattr(ops,'_probe',refused)
    reply=ops.main(f.req)
    assert reply['consumed'] and not reply['resumed'] and f.calls==1
    if http==429:
        gate=f.db.query('SELECT * FROM youtube_acquisition_access')[0]
        assert gate['not_before'] >= before+3600 and reply['code']=='YOUTUBE_DOWNLOAD_RATE_LIMITED'
    else:
        assert reply['code']==ops.REASON
    assert not ops.main(f.req)['ok'] and f.calls==1
    closed(f)


def test_portal_cannot_supply_a_new_expiry_inside_the_execution(pending,monkeypatch):
    f=pending
    def stop(attempt):
        f.calls+=1
        attempt.req['expires_at']=time.time()-1
        attempt.check()
    monkeypatch.setattr(ops,'_probe',stop)
    result=ops.main(f.req)
    assert result['code']=='OPS_YT_APPROVAL_EXPIRED' and result['consumed']
    closed(f)


@pytest.mark.parametrize('fault',['untrusted','policy','unbound','locked','writable','wrong_profile','digest'])
def test_platform_and_profile_enrollment_gates(runtime,monkeypatch,fault):
    settings,_=runtime
    profile=settings.root/'data/browser-profiles/youtube'
    profile.mkdir(parents=True,exist_ok=True)
    if fault=='locked':
        (profile/'SingletonLock').touch()
    monkeypatch.setattr(ops,'_runtime_allowed',lambda settings:fault!='untrusted')
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2' if fault!='policy' else '')
    monkeypatch.setenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED','1' if fault!='unbound' else '0')
    monkeypatch.setattr(ops.legacy,'_session_profile_readonly',lambda p:fault!='writable')
    monkeypatch.setattr(ops.legacy,'_pinned_browser_slot',lambda s,p:p/('Default' if fault=='wrong_profile' else 'Profile 1'))
    module=settings.root/'adapters/rss_track_probe_v2.py'
    module.parent.mkdir(parents=True,exist_ok=True)
    module.write_bytes(b'# offline module')
    with pytest.raises(HubError):
        ops._context(settings,{'probe_sha256':'a'*64})


def test_approval_cannot_race_a_new_review_in_the_middle_of_a_request(pending,monkeypatch):
    f=pending
    def conflicted(attempt):
        f.calls+=1
        gate=ops._Pacing(attempt)
        def mutate(_):
            f.db.event('review.required',{'source_id':f.vid,'code':'YOUTUBE_PLAYER_CHALLENGE'})
        gate.sleep=mutate
        gate.before_request(media=False,check=attempt.check)
    monkeypatch.setattr(ops,'_probe',conflicted)
    result=ops.main(f.req)
    assert result['code']=='OPS_YT_PUBLIC_ORIGIN_REQUIRED' and result['consumed']
    closed(f)
