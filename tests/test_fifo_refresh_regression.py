"""Bounded FIFO refresh regressions. SQLite fixtures, no external requests."""
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from services.hub.replay_fifo_v4 import PLAN_JOB, DOWNLOAD_JOB, REFRESH_JOB
from services.hub import replay_fifo_v4 as runtime_v4
from services.hub.errors import HubError
from test_replay_fifo_v4 import fifo, seed, plan_one


def prepared(f, count=1):
    source=[seed(f,i) for i in range(count)]
    f.q.register_all_observed()
    infos={raw['id']:info for raw,info in source}
    for _ in source:
        plan_one(f,infos)
    return [raw for raw,_ in source]


def candidate(f,raw):
    return f.db.query('SELECT * FROM replay_fifo_v4 WHERE source_id=?',(raw['id'],))[0]


def test_no_pre_download_refresh_after_quota_then_resume_in_configured_timezone(fifo,monkeypatch):
    f=fifo
    raw=prepared(f,8)
    tz=ZoneInfo(f.p['dispatch_timezone'])
    day=datetime.fromtimestamp(f.clock[0],tz)+timedelta(days=1)
    f.clock[0]=day.replace(hour=22,minute=24,second=0,microsecond=0).timestamp()
    with f.db.transaction() as db:
        db.execute('UPDATE youtube_videos SET last_api_check=?',(f.clock[0],))
    for _ in range(4):
        assert len(dispatch(f,monkeypatch)['created'])==1
    snapshots=[candidate(f,v) for v in raw]
    for _ in range(3):
        f.clock[0]+=360
        observed=dispatch(f,monkeypatch)
        assert observed['state']=='daily_dispatch_limit' and not observed['created']
        assert not f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(REFRESH_JOB,))
        assert [candidate(f,v) for v in raw]==snapshots
    f.clock[0]=(day+timedelta(days=1)).replace(hour=0,minute=0,second=1).timestamp()
    assert dispatch(f,monkeypatch)['state']=='waiting_backlog'
    assert len(f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(REFRESH_JOB,)))==4
    assert len(f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4'))==4
    assert all(candidate(f,v)['state']=='waiting_source' for v in raw[4:])


def test_no_pre_download_refresh_while_heavy_worker_busy(fifo,monkeypatch):
    f=fifo
    _,second=prepared(f,2)
    first,=dispatch(f,monkeypatch)['created']
    job=f.db.claim('video',60,4,job_types=(DOWNLOAD_JOB,))
    assert job['job_id']==first
    with f.db.transaction() as db:
        db.execute('UPDATE youtube_videos SET last_api_check=? WHERE video_id=?',(f.clock[0]-301,second['id']))
    assert dispatch(f,monkeypatch)['state']=='heavy_worker_busy'
    assert candidate(f,second)['state']=='plan_queued'
    assert not f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(REFRESH_JOB,))
    assert f.db.get(first)['state']=='processing' and f.db.get(first)['attempts']==1


@pytest.mark.parametrize('scenario',['bad_key','hold_found','hold_absent'])
def test_refresh_cannot_run_misbound_or_undo_concurrent_hold(fifo,monkeypatch,scenario):
    f=fifo
    raw,=prepared(f)
    ident=refresh(f,raw,legacy=True)
    before=f.db.query('SELECT * FROM youtube_videos')
    if scenario=='bad_key':
        with f.db.transaction() as db:
            db.execute("UPDATE jobs SET source_id=source_id||'0' WHERE job_id=?",(ident,))
    job=f.db.claim('video',60,4,job_types=(REFRESH_JOB,))
    monkeypatch.setenv('YOUTUBE_API_KEY','offline-fixture')
    calls=[]
    def receive(*args,**kwargs):
        calls.append(kwargs['params']['id'])
        with f.db.transaction() as db:
            db.execute("UPDATE replay_fifo_v4 SET state='hold',reason='MANUAL_HOLD'")
        return {'items':[raw] if scenario=='hold_found' else []}
    with pytest.raises(HubError) as error:
        f.q.process_refresh(job,SimpleNamespace(request=receive))
    if scenario=='bad_key':
        assert not calls and error.value.code=='REPLAY_FIFO_REFRESH_BINDING_CHANGED'
    else:
        assert calls==[raw['id']] and error.value.code=='REPLAY_FIFO_REFRESH_LEASE_CHANGED'
        assert candidate(f,raw)['reason']=='MANUAL_HOLD'
    assert before==f.db.query('SELECT * FROM youtube_videos')


def test_same_observation_cannot_trigger_a_second_refresh(fifo):
    f=fifo
    raw,=prepared(f)
    ident=refresh(f,raw)
    job=f.db.claim('video',60,4,job_types=(REFRESH_JOB,))
    f.db.finish(job,'completed')
    f.q.sync_states()
    assert f.q.request_refresh(candidate(f,raw)['candidate_id'])==ident
    f.q.sync_states()
    row=candidate(f,raw)
    assert (row['state'],row['reason'])==('hold','REPLAY_FIFO_REFRESH_NOT_ADVANCED')
    assert f.db.get(ident)['attempts']==1
    assert len(f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(REFRESH_JOB,)))==1


def refresh(f,raw,*,legacy=False):
    with f.db.transaction() as db:
        db.execute('UPDATE youtube_videos SET last_api_check=? WHERE video_id=?',
                   (f.clock[0]-f.p['source_max_age_seconds']-1,raw['id']))
    ident=candidate(f,raw)['candidate_id']
    job=f.q.request_refresh(ident)
    assert candidate(f,raw)['state']=='waiting_source'
    if legacy:
        # Interrupted old synchronizer projected the completed plan over the wait.
        with f.db.transaction() as db:
            db.execute("UPDATE replay_fifo_v4 SET state='plan_queued',reason=NULL WHERE candidate_id=?",(ident,))
    return job


def dispatch(f,monkeypatch):
    # Abort the old unbounded continue path deterministically on every platform.
    # No background thread remains alive holding either lock after a red run.
    original=f.db.query
    counter=0
    def bounded(*args,**kwargs):
        nonlocal counter
        counter+=1
        if counter>80:
            pytest.fail('FIFO dispatch made no progress within 80 bounded reads')
        return original(*args,**kwargs)
    with monkeypatch.context() as scope:
        scope.setattr(f.db,'query',bounded)
        return f.q.enqueue_download_tick(f.handlers,f.whole,free_bytes=10**15)


@pytest.mark.parametrize('waiting',['pending','processing','retry_scheduled'])
def test_completed_plan_cannot_overwrite_live_refresh(fifo,monkeypatch,waiting):
    f=fifo
    raw,=prepared(f)
    ident=refresh(f,raw)
    if waiting!='pending':
        job=f.db.claim('video',120,4,job_types=(REFRESH_JOB,))
        assert job['job_id']==ident
        if waiting=='retry_scheduled':
            f.db.finish(job,waiting,delay=90,code='NETWORK_TIMEOUT')
    before=f.db.get(ident)
    for _ in range(2):
        f.q.sync_states()
        row=candidate(f,raw)
        assert row['state']=='waiting_source' and row['refresh_job_id']==ident
        assert row['reason']=='REPLAY_FIFO_FRESH_SOURCE_REQUIRED'
        assert not dispatch(f,monkeypatch)['created']
    assert f.db.get(ident)==before
    assert len(f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(REFRESH_JOB,)))==1
    assert not f.db.query('SELECT * FROM replay_fifo_dispatches_v4')


def test_legacy_plan_with_existing_refresh_terminates_without_dispatch(fifo,monkeypatch):
    f=fifo
    raw,=prepared(f)
    ident=refresh(f,raw,legacy=True)
    for _ in range(2):
        assert dispatch(f,monkeypatch)['created']==[]
        assert f.q.request_refresh(candidate(f,raw)['candidate_id'])==ident
    assert not f.db.query('SELECT * FROM replay_fifo_dispatches_v4')
    assert not f.db.query('SELECT job_id FROM jobs WHERE job_type=?',(DOWNLOAD_JOB,))
    assert f.db.query('SELECT job_id FROM jobs WHERE job_type=?',(REFRESH_JOB,))==[{'job_id':ident}]


def test_two_legacy_waits_do_not_starve_a_fresh_later_plan(fifo,monkeypatch):
    f=fifo
    first,second,later=prepared(f,3)
    waiting=[refresh(f,item,legacy=True) for item in (first,second)]
    result=dispatch(f,monkeypatch)
    assert len(result['created'])==1
    job=f.db.get(result['created'][0])
    assert job['source_id']==later['id'] and job['job_type']==DOWNLOAD_JOB
    assert not dispatch(f,monkeypatch)['created']
    assert len(f.db.query('SELECT * FROM replay_fifo_dispatches_v4'))==1
    assert {j['job_id'] for j in f.db.query('SELECT job_id FROM jobs WHERE job_type=?',(REFRESH_JOB,))}==set(waiting)
    assert all(candidate(f,item)['download_job_id'] is None for item in (first,second))


@pytest.mark.parametrize('state',['failed','awaiting_review','auth_expired'])
def test_refresh_failure_holds_only_that_source(fifo,monkeypatch,state):
    f=fifo
    old,later=prepared(f,2)
    ident=refresh(f,old)
    job=f.db.claim('video',60,4,job_types=(REFRESH_JOB,))
    assert job['job_id']==ident
    f.db.finish(job,state,code='YOUTUBE_SOURCE_UNAVAILABLE')
    f.q.sync_states()
    blocked=candidate(f,old)
    assert blocked['state']=='hold' and blocked['refresh_job_id']==ident
    assert blocked['reason']=='YOUTUBE_SOURCE_UNAVAILABLE'
    result=dispatch(f,monkeypatch)
    assert [f.db.get(i)['source_id'] for i in result['created']]==[later['id']]
    assert f.db.get(ident)['state']==state and f.db.get(ident)['attempts']==1
    assert len(f.db.query('SELECT * FROM jobs WHERE job_type=?',(REFRESH_JOB,)))==1


def test_completed_refresh_reuses_plan_and_spends_one_slot(fifo,monkeypatch):
    f=fifo
    raw,=prepared(f)
    plan=f.db.get(candidate(f,raw)['plan_job_id'])
    ident=refresh(f,raw)
    job=f.db.claim('video',60,4,job_types=(REFRESH_JOB,))
    assert job['job_id']==ident
    calls=[]
    def observe(*args,**kwargs):
        calls.append(kwargs['params']['id'])
        return {'items':[raw]}
    monkeypatch.setenv('YOUTUBE_API_KEY','offline-fixture')
    result=f.q.process_refresh(job,SimpleNamespace(request=observe))
    f.db.finish(job,'completed',result=result)
    # Simulate a restored projection still waiting on a now completed refresh.
    with f.db.transaction() as db:
        db.execute("UPDATE replay_fifo_v4 SET state='waiting_source',reason='REPLAY_FIFO_FRESH_SOURCE_REQUIRED'")
    f.q.sync_states()
    assert candidate(f,raw)['state']=='plan_queued'
    assert len(dispatch(f,monkeypatch)['created'])==1
    f.q.sync_states()
    assert not dispatch(f,monkeypatch)['created']
    assert calls==[raw['id']] and f.db.get(plan['job_id'])==plan
    assert len(f.db.query('SELECT * FROM replay_fifo_dispatches_v4'))==1
    for kind in (REFRESH_JOB,PLAN_JOB,DOWNLOAD_JOB):
        assert len(f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(kind,)))==1


def test_same_sql_head_returns_no_progress_when_refresh_does_not_change_row(fifo,monkeypatch):
    f=fifo
    raw,=prepared(f)
    with f.db.transaction() as db:
        db.execute('UPDATE youtube_videos SET last_api_check=?',(f.clock[0]-301,))
    calls=[]
    def stalled(ident):
        calls.append(ident)
        return 'existing-refresh-without-state-change'
    monkeypatch.setattr(f.q,'request_refresh',stalled)
    result=dispatch(f,monkeypatch)
    assert result['state']=='waiting_backlog' and result['reason']=='REPLAY_FIFO_NO_PROGRESS'
    assert result['created']==[] and len(result['deferred'])==1
    assert calls==[candidate(f,raw)['candidate_id']]
    assert not f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')


def test_dispatch_scan_budget_yields_and_next_tick_reaches_new_source(fifo,monkeypatch):
    f=fifo
    assert runtime_v4.MAX_DISPATCH_SCANS==32
    monkeypatch.setattr(runtime_v4,'MAX_DISPATCH_SCANS',2)
    one,two,last=prepared(f,3)
    with f.db.transaction() as db:
        db.execute('UPDATE youtube_videos SET last_api_check=? WHERE video_id<>?',(f.clock[0]-301,last['id']))
    result=dispatch(f,monkeypatch)
    assert result['state']=='waiting_backlog' and result['reason']=='REPLAY_FIFO_SCAN_LIMIT'
    assert result['created']==[] and not f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')
    assert [v['candidate_id'] for v in result['deferred']]==[candidate(f,x)['candidate_id'] for x in (one,two)]
    f.q.sync_states()
    resumed=dispatch(f,monkeypatch)
    assert [f.db.get(i)['source_id'] for i in resumed['created']]==[last['id']]
    assert len(f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(REFRESH_JOB,)))==2
    assert len(f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4'))==1


def test_fresh_metadata_cannot_skip_uncommitted_refresh_lease(fifo,monkeypatch):
    f=fifo
    raw,=prepared(f)
    ident=refresh(f,raw)
    job=f.db.claim('video',60,4,job_types=(REFRESH_JOB,))
    monkeypatch.setenv('YOUTUBE_API_KEY','offline-fixture')
    result=f.q.process_refresh(job,SimpleNamespace(request=lambda *a,**kw:{'items':[raw]}))
    assert f.db.get(ident)['state']=='processing'
    assert f.db.query('SELECT last_api_check FROM youtube_videos')[0]['last_api_check']==f.clock[0]
    assert not dispatch(f,monkeypatch)['created']
    f.q.sync_states()
    assert candidate(f,raw)['state']=='waiting_source' and not dispatch(f,monkeypatch)['created']
    assert not f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')
    f.db.finish(job,'completed',result=result)
    f.q.sync_states()
    assert len(dispatch(f,monkeypatch)['created'])==1
    assert f.db.get(ident)['attempts']==1


def test_source_crosses_300_seconds_at_dispatch_commit(fifo,monkeypatch):
    f=fifo
    raw,=prepared(f)
    observed=f.clock[0]-300
    with f.db.transaction() as db:
        db.execute('UPDATE youtube_videos SET last_api_check=?',(observed,))
    original=f.q._fresh
    checked=[]
    def boundary(*args,**kwargs):
        if len(checked)==1:
            f.clock[0]+=0.25
        checked.append(f.clock[0]-observed)
        return original(*args,**kwargs)
    monkeypatch.setattr(f.q,'_fresh',boundary)
    result=dispatch(f,monkeypatch)
    assert checked==[300,300.25]
    assert result['state']=='changed' and result['reason']=='REPLAY_FIFO_FRESH_SOURCE_REQUIRED'
    assert result['created']==[] and candidate(f,raw)['download_job_id'] is None
    assert not f.db.query('SELECT 1 FROM jobs WHERE job_type=?',(DOWNLOAD_JOB,))
    assert not f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')


@pytest.mark.parametrize('fault,reason',[
    ('missing','REPLAY_FIFO_LINKED_JOB_MISSING'),
    ('wrong_source','REPLAY_FIFO_REFRESH_BINDING_CHANGED')])
def test_broken_refresh_link_cannot_be_consumed_as_a_completed_refresh(fifo,monkeypatch,fault,reason):
    f=fifo
    raw,=prepared(f)
    ident=refresh(f,raw,legacy=True)
    with f.db.transaction() as db:
        db.execute("UPDATE jobs SET state='completed' WHERE job_id=?",(ident,))
        db.execute('UPDATE youtube_videos SET last_api_check=?',(f.clock[0],))
        if fault=='wrong_source':
            db.execute("UPDATE jobs SET payload=json_set(payload,'$.video_id','other-video') WHERE job_id=?",(ident,))
    if fault=='missing':
        # Emulate a dangling historical reference in the temporary SQLite fixture
        # only. Do not change Store connections or remove a job.
        with closing(sqlite3.connect(f.db.path)) as legacy:
            legacy.execute('PRAGMA foreign_keys=OFF')
            legacy.execute("UPDATE replay_fifo_v4 SET refresh_job_id='missing-refresh'")
            legacy.commit()
    assert not dispatch(f,monkeypatch)['created']
    f.q.sync_states()
    row=candidate(f,raw)
    assert (row['state'],row['reason'])==('hold',reason)
    assert not dispatch(f,monkeypatch)['created']
    assert f.db.get(ident)['state']=='completed' and row['download_job_id'] is None
    assert not f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')
