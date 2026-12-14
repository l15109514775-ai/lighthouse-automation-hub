"""No external requests. Exercise the actual dispatch, restart and lookup code."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scheduler.service import DurableScheduler
from services.hub.bilibili_service import BilibiliService
from services.hub.errors import HubError, PublishRejected, PublishUnknown
from services.hub.publishing import Publishing


BV = 'BV0000000001'
URL = 'https://www.bilibili.com/video/' + BV


@pytest.fixture
def dispatch(runtime):
    settings,store=runtime
    store.enqueue('youtube','ownedclip01','video_process','video',{},'owned')
    job=store.claim('video',180,4)
    adapter=Mock(spec=['prepare','send','lookup'])
    publisher=Publishing(settings,store,adapter)
    return SimpleNamespace(settings=settings,store=store,job=job,adapter=adapter,publisher=publisher,
                           run=lambda:publisher._dispatch(job,{},'site','video'))


@pytest.mark.parametrize('answer',[None,[],{},'fake',{'state':'completed','external_id':True},
                                   {'state':'completed','external_id':' '},
                                   {'state':'completed','external_id':'not-a-video'},
                                   {'state':'completed','external_id':BV,'url':URL[:-1]+'2'},
                                   {'state':'completed','external_id':BV,'error_code':'AUTH_EXPIRED'},
                                   {'state':'completed','external_id':BV,'url':{'wrong':True}}])
def test_malformed_reply_is_unknown_and_never_resends(dispatch,answer):
    f=dispatch
    f.adapter.send.return_value=answer
    f.adapter.lookup.return_value={'state':'not_found'}
    with pytest.raises(PublishUnknown):f.run()
    assert f.store.query('SELECT state FROM publications')==[{'state':'unknown'}]
    with pytest.raises(PublishUnknown):f.run()
    assert f.adapter.send.call_count==f.adapter.prepare.call_count==1
    f.adapter.lookup.assert_called_once()


@pytest.mark.parametrize('answer',['late','timeout','rejection','malformed'])
def test_late_sender_keeps_newer_remote_identity(dispatch,answer):
    f=dispatch
    def send(key,_):
        with f.store.transaction() as db:
            db.execute("UPDATE publications SET state='awaiting_moderation',external_id=?,external_url=?,updated_at=updated_at+1 "
                       "WHERE idempotency_key=?",(BV,URL,key))
        if answer=='timeout':raise TimeoutError()
        if answer=='rejection':raise PublishRejected('AUTH_EXPIRED')
        if answer=='malformed':return []
        return {'state':'completed','external_id':'BV0000000002'}
    f.adapter.send.side_effect=send
    with pytest.raises(PublishUnknown):f.run()
    assert f.store.query('SELECT state,external_id,external_url FROM publications')==[
        {'state':'awaiting_moderation','external_id':BV,'external_url':URL}]


def test_lease_expiring_during_prepare_does_not_reserve(dispatch):
    f=dispatch
    def expire(*_):
        with f.store.transaction() as db:
            db.execute("UPDATE jobs SET lease_until=1 WHERE job_id=?",(f.job['job_id'],))
    f.adapter.prepare.side_effect=expire
    with pytest.raises(HubError,match='PUBLICATION_LEASE_LOST'):f.run()
    assert not f.store.query('SELECT * FROM publications')
    f.adapter.send.assert_not_called()


def test_final_callback_rechecks_real_lease_and_dispatch_intent(dispatch):
    f=dispatch
    clicks=[]
    def send_reviewed(key,artifact,before_submit):
        with f.store.transaction() as db:
            db.execute("UPDATE jobs SET lease_until=1 WHERE job_id=?",(f.job['job_id'],))
        try:
            before_submit()
        except HubError as exc:
            raise PublishRejected(exc.code) from None
        clicks.append(key)
    f.adapter.send_reviewed=send_reviewed
    with pytest.raises(PublishRejected,match='PUBLICATION_LEASE_LOST'):
        f.publisher._dispatch(f.job,{},'site','video',revalidate=lambda:None)
    assert not clicks and f.store.query('SELECT state FROM publications')==[{'state':'rejected'}]


def test_parallel_preparation_only_one_sender(dispatch):
    f=dispatch
    entered=threading.Event()
    release=threading.Event()
    def prepare(*_):
        entered.set()
        assert release.wait(5)
    f.adapter.prepare.side_effect=prepare
    f.adapter.send.return_value={'state':'completed','external_id':BV,'url':URL}
    reports=[]
    thread=threading.Thread(target=lambda:reports.append(f.run()))
    thread.start()
    try:
        assert entered.wait(4)
        with pytest.raises(HubError,match='HEAVY_RESOURCE_BUSY'):f.run()
    finally:
        release.set()
        thread.join(6)
    assert not thread.is_alive() and reports==[f.adapter.send.return_value]
    f.adapter.prepare.assert_called_once()
    f.adapter.send.assert_called_once()


def test_wrong_job_and_owner_deleted_are_never_remote_operations(dispatch):
    f=dispatch
    f.adapter.send.return_value={'state':'completed','external_id':BV,'url':URL}
    f.run()
    other=f.store.enqueue('youtube','ownedclip01','video_process','video',{},'new-policy')
    with pytest.raises(HubError,match='PUBLICATION_BINDING_CHANGED'):
        f.publisher._dispatch(f.store.get(other),{},'site','video')
    with f.store.transaction() as db:
        db.execute("UPDATE publications SET state='owner_deleted',kind=kind||':owner_deleted:'||external_id")
    with pytest.raises(HubError):f.run()
    f.adapter.prepare.assert_called_once()
    f.adapter.send.assert_called_once()
    f.adapter.lookup.assert_not_called()


def test_rejected_attempts_are_bounded_and_preserve_repeated_failure(dispatch):
    f=dispatch
    f.settings.config['max_attempts']=2
    f.adapter.send.side_effect=PublishRejected('AUTH_EXPIRED')
    for _ in range(2):
        with pytest.raises(PublishRejected):f.run()
    with pytest.raises(HubError,match='PUBLICATION_REJECTION_LIMIT'):f.run()
    assert f.adapter.send.call_count==f.adapter.prepare.call_count==2
    assert f.store.query('SELECT state FROM publications')==[{'state':'rejected'}]


def test_legacy_rejection_has_one_attempt_already_and_does_not_reset_on_restart(dispatch):
    f=dispatch
    import hashlib
    from services.hub.db import encode
    key=hashlib.sha256(encode(['bilibili','youtube','ownedclip01','site','video']).encode()).hexdigest()
    with f.store.transaction() as db:
        db.execute("INSERT INTO publications VALUES(?,?,'bilibili','youtube','ownedclip01','site','video',"
                   "'rejected',NULL,NULL,?)",(key,f.job['job_id'],time.time()))
    f.settings.config['max_attempts']=2
    f.adapter.send.side_effect=PublishRejected('AUTH_EXPIRED')
    with pytest.raises(PublishRejected):f.run()
    with pytest.raises(HubError,match='PUBLICATION_REJECTION_LIMIT'):
        Publishing(f.settings,f.store,f.adapter)._dispatch(f.job,{},'site','video')
    assert f.adapter.send.call_count==f.adapter.prepare.call_count==1


def test_rejected_row_with_platform_evidence_forbids_resend(dispatch):
    f=dispatch
    f.adapter.send.side_effect=PublishRejected('AUTH_EXPIRED')
    with pytest.raises(PublishRejected):f.run()
    with f.store.transaction() as db:
        db.execute('UPDATE publications SET external_url=?',(URL,))
    with pytest.raises(PublishUnknown):f.run()
    assert f.adapter.send.call_count==f.adapter.prepare.call_count==1


@pytest.mark.parametrize('prior',['awaiting_moderation','upload_pending','publish_unknown'])
def test_official_completed_commit_survives_crash_before_parent_update(dispatch,prior):
    f=dispatch
    with f.store.transaction() as db:
        db.execute("UPDATE jobs SET state=?,lease_owner=NULL,lease_until=NULL WHERE job_id=?",(prior,f.job['job_id']))
        db.execute("INSERT INTO publications VALUES('committed',?,'bilibili','youtube','ownedclip01','site','video',"
                   "'completed',?,?,?)",(f.job['job_id'],BV,URL,time.time()))
    DurableScheduler(f.settings,f.store).tick()
    assert len(f.store.query("SELECT 1 FROM jobs WHERE job_type='bilibili_reconcile'"))==1
    service=SimpleNamespace(store=f.store,publisher=f.publisher)
    assert BilibiliService.reconcile(service,{})['states']=={'completed':1}
    assert BilibiliService.reconcile(service,{})['publications_checked']==0
    assert f.store.get(f.job['job_id'])['external_publish_id']==BV
    f.adapter.send.assert_not_called()
    f.adapter.lookup.assert_not_called()


def test_failed_moderation_split_write_only_checks_platform_without_dispatch(dispatch):
    f=dispatch
    with f.store.transaction() as db:
        db.execute("UPDATE jobs SET state='awaiting_moderation',lease_owner=NULL,lease_until=NULL WHERE job_id=?",
                   (f.job['job_id'],))
        db.execute("INSERT INTO publications VALUES('moderated',?,'bilibili','youtube','ownedclip01','site','video',"
                   "'failed',?,?,?)",(f.job['job_id'],BV,URL,time.time()))
    f.adapter.lookup.return_value={'state':'failed','external_id':BV,'url':URL,
                                   'error_code':'BILIBILI_MODERATION_REJECTED'}
    service=SimpleNamespace(store=f.store,publisher=f.publisher)
    assert BilibiliService.reconcile(service,{})['states']=={'failed':1}
    assert BilibiliService.reconcile(service,{})['publications_checked']==0
    assert f.store.get(f.job['job_id'])['error_code']=='BILIBILI_MODERATION_REJECTED'
    f.adapter.send.assert_not_called()
    f.adapter.lookup.assert_called_once()


def test_stale_auth_error_does_not_regress_a_newer_moderation_observation(dispatch):
    f=dispatch
    with f.store.transaction() as db:
        db.execute("UPDATE jobs SET state='awaiting_moderation',lease_owner=NULL,lease_until=NULL WHERE job_id=?",
                   (f.job['job_id'],))
        db.execute("INSERT INTO publications VALUES('moderating',?,'bilibili','youtube','ownedclip01','site','video',"
                   "'awaiting_moderation',?,?,?)",(f.job['job_id'],BV,URL,time.time()))
    def late_error(*_):
        with f.store.transaction() as db:
            db.execute("UPDATE publications SET updated_at=updated_at+1")
        raise HubError('AUTH_EXPIRED')
    f.adapter.lookup.side_effect=late_error
    service=SimpleNamespace(store=f.store,publisher=f.publisher)
    assert BilibiliService.reconcile(service,{})['publications_checked']==0
    assert f.store.get(f.job['job_id'])['state']=='awaiting_moderation'
    assert not f.store.query('SELECT * FROM events')
