import json
import sqlite3
from pathlib import Path

import pytest

from services.hub import sqlite_writes
from services.hub.db import encode
from services.hub.errors import HubError
from services.hub.locks import exclusive
from services.hub.replay_multipart_worker_runtime_v4 import QueueView, DOWNLOAD_JOB, PLAN_JOB
from services.hub.verified_replay_resume import ARM_ACTION, CLAIM_ACTION, KEY, arm
from services.hub.verified_track_release_v4 import VerifiedTrackReleaseV4
from test_replay_fifo_v4 import fifo
from test_ytdlp_highest_v2 import tracks
from test_verified_track_release_v4 import releasing, OwnedPause


def test_busy_retries_only_before_body_and_preserves_nonbusy(monkeypatch, tmp_path):
    file=tmp_path/'case.sqlite3'
    first=sqlite3.connect(file, isolation_level=None)
    second=sqlite3.connect(file, isolation_level=None, timeout=0)
    try:
        first.execute('CREATE TABLE proof(n INTEGER)')
        first.execute('BEGIN IMMEDIATE')
        sleeps=[]
        def unlock(delay):
            sleeps.append(delay)
            first.commit()
        monkeypatch.setattr(sqlite_writes.time,'sleep',unlock)
        sqlite_writes.begin_write(second)
        second.execute('INSERT INTO proof VALUES(1)')
        second.commit()
        assert len(sleeps)==1 and first.execute('SELECT count(*) FROM proof').fetchone()==(1,)
        second.execute('BEGIN')
        with pytest.raises(sqlite3.OperationalError):
            sqlite_writes.begin_write(second)
        assert len(sleeps)==1
    finally:
        first.close();second.close()


def test_idle_cycles_take_no_write_lock_and_heartbeats_only_follow_live_names(runtime,monkeypatch):
    _,store=runtime
    calls=[];old=store.connect
    def connect():
        db=old();db.set_trace_callback(calls.append);return db
    monkeypatch.setattr(store,'connect',connect)
    store.beat_many('worker:main','worker:producer')
    store.beat('worker:main')
    assert store.recover('video',4)==0
    assert store.claim('video',60,4,job_types=(DOWNLOAD_JOB,)) is None
    assert sum(s=='BEGIN IMMEDIATE' for s in calls)==1
    assert {r['name'] for r in store.query('SELECT name FROM heartbeats')}=={'worker:main','worker:producer'}


def test_shared_path_filter_recognizes_unicode_escaped_uuid(runtime):
    settings,store=runtime
    job=store.enqueue('youtube','owned-local',DOWNLOAD_JOB,'video',{},'replay-fifo-v4')
    path=str(settings.root/'media'/job/'youtube-whole-v4'/'stream-299.mp4')
    other=store.enqueue('youtube','other','other','video',{},'fixture')
    # Escaping one UUID character prevents a naive literal substring match.
    encoded=encode({'file':path}).replace(job,r'\u'+format(ord(job[0]),'04x')+job[1:])
    with store.transaction() as db:
        db.execute('UPDATE jobs SET payload=? WHERE job_id=?',(encoded,other))
        with pytest.raises(HubError,match='SHARED_SOURCE'):
            VerifiedTrackReleaseV4(settings,store)._unshared(db,{'job_id':job},{path})


@pytest.fixture
def stopped(releasing,monkeypatch):
    f=releasing
    original=VerifiedTrackReleaseV4._persist
    def stop_after_first(service,*args,**kwargs):
        original(service,*args,**kwargs)
        raise OwnedPause()
    with monkeypatch.context() as mp:
        mp.setattr(VerifiedTrackReleaseV4,'_persist',stop_after_first)
        with pytest.raises(OwnedPause):
            f.service.process(f.job)
    row=f.db.get(f.job['job_id'])
    raw=json.loads(f.db.query('SELECT record FROM youtube_track_custody_v4')[0]['record'])
    candidate=f.db.query('SELECT * FROM replay_fifo_v4 WHERE download_job_id=?',(row['job_id'],))[0]
    with f.db.transaction() as db:
        db.execute("UPDATE jobs SET state='failed',error_code='RETRY_EXHAUSTED_AFTER_RESTART',attempts=4,lease_owner=NULL,lease_until=NULL WHERE job_id=?",(row['job_id'],))
        db.execute("UPDATE replay_fifo_v4 SET state='hold',reason='RETRY_EXHAUSTED_AFTER_RESTART' WHERE candidate_id=?",(candidate['candidate_id'],))
    args=dict(job_id=row['job_id'],source_id=row['source_id'],candidate_id=candidate['candidate_id'],
              target_uid=candidate['target_uid'],expected_attempts=4,source_sha256=raw['merged']['sha256'],
              verified_sha256=raw['verified_receipt']['sha256'],reference='owned-resume')
    return f,args


def test_owner_once_preserves_attempt_history_and_uses_files_without_network(stopped,monkeypatch):
    f,args=stopped;jid=args['job_id'];view=QueueView(f.db,acquisition_enabled=True)
    assert arm(f.db,f.s.root,**args)['status']=='ready'
    assert f.db.get(jid)['state']=='failed'
    assert arm(f.db,f.s.root,**args,apply=True)['status']=='armed'
    assert arm(f.db,f.s.root,**args,apply=True)['status']=='already_recorded'
    assert view.claim('video',180,4,job_types=(PLAN_JOB,)) is None
    with pytest.raises(RuntimeError,match='QUEUE_LOCK_REQUIRED'):
        view.claim('video',180,4,job_types=(DOWNLOAD_JOB,))
    with exclusive(f.s.root/'data/locks/video'):
        claimed=view.claim('video',180,4,job_types=(DOWNLOAD_JOB,))
    assert claimed['job_id']==jid and claimed['attempts']==5 and claimed['result'][KEY]['state']=='consumed'
    assert not view.claim('video',180,4,job_types=(DOWNLOAD_JOB,))
    monkeypatch.setattr(f.service,'fresh_observation',lambda *a,**k:pytest.fail('new provider request'))
    complete=f.service.process(claimed)
    assert complete['youtube_download_v4']['state']=='parts_verified' and len(f.calls)==1
    assert [r['action'] for r in f.db.query('SELECT action FROM audit WHERE target=? AND action IN (?,?) ORDER BY seq',(jid,ARM_ACTION,CLAIM_ACTION))]==[ARM_ACTION,CLAIM_ACTION]
    assert not f.db.query('SELECT 1 FROM publications')


def test_mismatched_binding_or_new_publication_stops_before_reclaim(stopped):
    f,args=stopped;jid=args['job_id']
    with pytest.raises(HubError):
        arm(f.db,f.s.root,**{**args,'source_sha256':'f'*64},apply=True)
    arm(f.db,f.s.root,**args,apply=True)
    with f.db.transaction() as db:
        db.execute("INSERT INTO publications(idempotency_key,job_id,platform,source_platform,source_id,account_id,kind,state,updated_at) VALUES(?,?, 'bilibili','youtube',?,'owned','fixture','dispatching',0)",('owned',jid,args['source_id']))
    with exclusive(f.s.root/'data/locks/video'):
        assert not QueueView(f.db,acquisition_enabled=True).claim('video',180,4,job_types=(DOWNLOAD_JOB,))
    held=f.db.get(jid)
    assert held['attempts']==4 and held['state']=='awaiting_review'
    assert held['error_code']=='YOUTUBE_VERIFIED_LOCAL_RESUME_EVIDENCE_CHANGED'
