"""Actual SQLite checkpoints and synthetic browser evidence, no platform calls."""
from pathlib import Path
import time

import pytest

from services.hub.db import encode
from services.hub.locks import exclusive
from services.hub.replay_fifo_v4 import PLAN_JOB, VERSION as FIFO
from services.hub.replay_parts_v5 import POLICY, STATE, ReplayPartGroupsV5, part_kind, part_type
from services.hub.replay_parts_worker_runtime_v5 import QueueView, INVALID_RECEIPT
from services.hub.replay_video_web import WORKER_PRINCIPAL
from test_replay_delivery_v5 import delivery
from test_replay_fifo_v4 import fifo
from test_replay_parts_v5 import publisher, reserved, public_evidence
from test_ytdlp_highest_v2 import tracks


def checkpoint(f,monkeypatch,*,before_group=False):
    # Simulate the active worker's read-only lookup of its previous reservation.
    with f.db.transaction() as db:
        db.execute("""UPDATE jobs SET state='processing',lease_owner='original',lease_until=?,
                   attempts=4 WHERE job_id=?""",(time.time()+180,f.child))
    observation=public_evidence(f)
    with f.publish.worker_context(f.db.get(f.child)),monkeypatch.context() as patch:
        if before_group:
            def crash(*_):
                raise SystemExit(70)
            patch.setattr(ReplayPartGroupsV5,'aggregate',crash)
            with pytest.raises(SystemExit):
                f.publish.record_result(WORKER_PRINCIPAL,f.child,observation,lookup=True)
        else:
            f.publish.record_result(WORKER_PRINCIPAL,f.child,observation,lookup=True)
    assert f.db.get(f.child)['state']=='processing'
    return QueueView(f.db,publish_enabled=True,acquisition_enabled=True,publication_only=True,settings=f.s)


@pytest.mark.parametrize('before_group',[True,False])
def test_verified_result_survives_interruption_on_either_side_of_aggregation(reserved,monkeypatch,before_group):
    f=reserved
    q=checkpoint(f,monkeypatch,before_group=before_group)
    before=f.db.get(f.child)
    pubs=f.db.query('SELECT * FROM publications')
    assert len(pubs)==1 and pubs[0]['state']=='completed'
    assert not q.recover('video',4)  # live lease
    with pytest.raises(RuntimeError,match='QUEUE_LOCK_REQUIRED'):
        q.recover('video',4,all_processing=True)
    now=time.time()
    monkeypatch.setattr(time,'time',lambda:now+600)  # evidence replayed at its audit time
    assert not q.recover('video',4,job_types=(part_type(1),))
    assert not q.recover('video',4,job_types=())
    assert q.recover('video',4,job_types=(part_type(0),))==1
    assert q.recover('video',4)==0 and q.claim('video',60,4) is None
    after=f.db.get(f.child)
    assert after['state']=='completed' and after['stage']=='done'
    assert after['error_code'] is after['lease_owner'] is after['lease_until'] is None
    assert after['attempts']==4 and after['external_publish_id']==pubs[0]['external_id']
    assert before['result']==after['result'] and f.db.query('SELECT * FROM publications')==pubs
    assert len(f.db.query("SELECT 1 FROM audit WHERE action='replay_part_checkpoint_recovered_v5'"))==1
    f.groups.sync_completed_groups()
    assert f.db.get(f.parent)['state']=='completed'


@pytest.mark.parametrize('damage',['native_file','audit','registry','coverage','site','missing_checkpoint'])
def test_incomplete_or_conflicting_evidence_requires_review(reserved,monkeypatch,damage):
    f=reserved
    q=checkpoint(f,monkeypatch,before_group=True)
    result=f.db.get(f.child)['result']
    with f.db.transaction() as db:
        if damage=='native_file':
            Path(result[STATE]['result_observation']['native_result_evidence']['file']).write_bytes(b'{}')
        elif damage=='audit':
            db.execute("UPDATE audit SET at=at-1 WHERE target=? AND action='replay_part_later_public_result_v5'",(f.child,))
        elif damage=='registry':
            db.execute("UPDATE replay_part_children_v5 SET external_id='BV0000000002' WHERE child_job_id=?",(f.child,))
        elif damage=='coverage':
            result[STATE]['public_coverage']['complete_part_playability_verified']=False
            db.execute('UPDATE jobs SET result=? WHERE job_id=?',(encode(result),f.child))
        elif damage=='site':
            f.s.config['target_bilibili_site_uid']='another'
        elif damage=='missing_checkpoint':
            db.execute("UPDATE jobs SET result='{}',stage='interrupted' WHERE job_id=?",(f.child,))
    pubs=f.db.query('SELECT * FROM publications')
    with exclusive(f.s.root/'data/locks/video'):
        assert q.recover('video',4,all_processing=True)==1
    job=f.db.get(f.child)
    assert (job['state'],job['error_code'],job['attempts'])==('awaiting_review',INVALID_RECEIPT,4)
    assert f.db.query('SELECT * FROM publications')==pubs
    assert not q.claim('video',60,4)
    assert f.db.query("SELECT 1 FROM events WHERE name='review.required' AND json_extract(data,'$.code')=?",(INVALID_RECEIPT,))


def test_concurrent_change_during_offline_verification_wins(reserved,monkeypatch):
    f=reserved
    q=checkpoint(f,monkeypatch)
    verify=q._accepted_result
    def concurrent(row):
        proof=verify(row)
        assert proof
        with f.db.transaction() as db:
            db.execute("UPDATE jobs SET state='awaiting_review',error_code='MANUAL_HOLD' WHERE job_id=?",(f.child,))
        return proof
    monkeypatch.setattr(q,'_accepted_result',concurrent)
    with exclusive(f.s.root/'data/locks/video'):
        assert q.recover('video',4,all_processing=True)==0
    assert f.db.get(f.child)['error_code']=='MANUAL_HOLD'
    assert not f.db.query("SELECT 1 FROM audit WHERE action='replay_part_checkpoint_recovered_v5'")


def test_current_lock_can_recover_unexpired_lease_with_only_the_existing_proof(reserved,monkeypatch):
    f=reserved
    checkpoint(f,monkeypatch)
    q=QueueView(f.db,publish_enabled=True,acquisition_enabled=True,publication_only=True)
    with exclusive(f.s.root/'data/locks/video'):
        assert q.recover('video',4,all_processing=True,job_types=(part_type(0),))==1
        assert q.recover('video',4,all_processing=True)==0
    assert f.db.get(f.child)['state']=='completed'


def test_audit_revoked_after_validation_prevents_completion(reserved,monkeypatch):
    f=reserved
    q=checkpoint(f,monkeypatch)
    verify=q._accepted_result
    def revoked(row):
        proof=verify(row)
        assert proof
        with f.db.transaction() as db:
            db.execute("UPDATE audit SET outcome='{}' WHERE action='replay_part_later_public_result_v5' AND target=?",(f.child,))
        return proof
    monkeypatch.setattr(q,'_accepted_result',revoked)
    with exclusive(f.s.root/'data/locks/video'):
        assert q.recover('video',4,all_processing=True)==1
    assert f.db.get(f.child)['error_code']==INVALID_RECEIPT


@pytest.mark.parametrize('state',['submitting','submit_unknown','awaiting_moderation','completed'])
def test_missing_ledger_after_submit_is_not_retryable(runtime,state):
    _,store=runtime
    child=store.enqueue('youtube','old',part_type(0),'video',{},POLICY)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='processing',attempts=1,lease_until=1,result=? WHERE job_id=?",
                   (encode({STATE:{'state':state}}),child))
    q=QueueView(store,publish_enabled=True,acquisition_enabled=True,publication_only=True)
    assert q.recover('video',4)==1
    assert store.get(child)['state']=='awaiting_review'
    assert not store.query('SELECT * FROM publications')


def test_partial_legacy_record_is_never_enough_or_sent_again(runtime):
    settings,store=runtime
    child=store.enqueue('youtube','old',part_type(0),'video',{'part_index':0,'site_uid':'site'},POLICY)
    plan=store.enqueue('youtube','other',PLAN_JOB,'video',{},FIFO)
    bv='BV0000000001'
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='processing',attempts=1,lease_until=1")
        db.execute("""UPDATE jobs SET stage='replay_part_later_public_result_recorded',
                   external_publish_id=?,result=? WHERE job_id=?""",
                   (bv,encode({STATE:{'state':'completed','result_observation':{'external_id':bv}}}),child))
        db.execute("INSERT INTO publications VALUES('v5',?,'bilibili','youtube','old','site_uid:site',?,'completed',?,?,?)",
                   (child,part_kind(0),bv,'https://www.bilibili.com/video/'+bv,time.time()))
    q=QueueView(store,publish_enabled=True,acquisition_enabled=True,publication_only=True)
    assert q.recover('video',4)==1 and store.get(child)['state']=='awaiting_review'
    assert store.get(plan)['state']=='processing'
    mixed=QueueView(store,publish_enabled=True,acquisition_enabled=True)
    assert mixed.recover('video',4)==1 and store.get(plan)['state']=='retry_scheduled'
    assert store.get(child)['state']=='awaiting_review'
