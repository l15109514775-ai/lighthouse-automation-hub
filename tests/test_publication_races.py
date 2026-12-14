"""Offline recovery regressions. Only use synthetic databases and fake platform responses."""
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.hub.bilibili_service import BilibiliService
from services.hub.db import Store, encode
from services.hub.errors import HubError, PublishUnknown
from services.hub.machine_tweets import MachineTweets, VERSION
from services.hub.publishing import Publishing


@pytest.fixture
def fixture(tmp_path):
    store = Store(tmp_path / 'data/hub.sqlite3')
    store.init()
    settings = SimpleNamespace(root=tmp_path, config={'policy_version': VERSION, 'max_attempts': 4})
    (tmp_path / 'config').mkdir(exist_ok=True)
    return settings, store


def stale_tweet(fixture):
    settings, store = fixture
    service = MachineTweets(settings, store)
    service.policy = lambda: {'max_post_age_seconds': 7200, 'activation_at': 0}
    posted = datetime.fromtimestamp(time.time() - 9000, timezone.utc).isoformat()
    parent = store.enqueue('x', '10002', 'tweet_process', 'tweet', {'post': {'created_at': posted}}, VERSION)
    child = store.enqueue('machine_web', parent, 'tweet_machine_publish', 'tweet', {'parent_job_id': parent}, VERSION)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='upload_pending' WHERE job_id=?", (parent,))
    return service, store, parent, child


def grant(service, parent, **override):
    now = time.time()
    row = {'source_id': '10002', 'job_id': parent, 'authorized_at': now-10, 'not_after': now+600,
           'reference': 'offline-fixture', **override}
    path = service.settings.root / 'config/owner-backfill-authorizations.json'
    path.write_text(json.dumps({'version':'owner-backfill-authorizations-v1','authorizations':[row]}), encoding='utf-8')


def test_active_scoped_backfill_survives_normal_expiration_but_explicit_clear_wins(fixture):
    service, store, parent, child = stale_tweet(fixture)
    grant(service, parent)
    assert service.fresh(store.get(parent))
    result = service.clear_backlog()
    assert result['cleared'] == 0
    assert store.get(parent)['state'] == 'upload_pending'
    assert store.get(child)['state'] == 'pending'
    assert not store.query("SELECT * FROM source_tombstones")
    assert service.clear_backlog(all_existing=True)['job_ids'] == [parent]
    assert store.get(parent)['state'] == store.get(child)['state'] == 'failed'


@pytest.mark.parametrize('change', ['wrong_job','in_future','expired','no_deadline','nonfinite'])
def test_invalid_grant_cannot_extend_access(fixture, change):
    service, store, parent, _ = stale_tweet(fixture)
    invalid = {'wrong_job': {'job_id':'different'},'in_future':{'authorized_at':time.time()+200},
               'expired':{'not_after':time.time()-1},'no_deadline':{'not_after':None},
               'nonfinite':{'not_after':float('inf')}}
    grant(service, parent, **invalid[change])
    with pytest.raises(HubError, match='OWNER_TWO_HOUR_WINDOW_EXPIRED'):
        service.fresh(store.get(parent))
    assert service.clear_backlog()['job_ids'] == [parent]


def video(fixture, lookup):
    settings, store = fixture
    jid = store.enqueue('youtube','synthetic01','video_process','video',{},'policy')
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='awaiting_moderation',external_publish_id='BV0000000001' WHERE job_id=?", (jid,))
        db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ('key',jid,'bilibili','youtube','synthetic01','test','video','awaiting_moderation',
                    'BV0000000001','https://www.bilibili.com/video/BV0000000001',time.time()))
    publisher = Publishing(settings, store, SimpleNamespace(lookup=lookup))
    return store, jid, publisher


def test_cross_bound_bv_is_never_relinked(fixture):
    store, _, publisher = video(fixture, lambda *_: {'state':'completed','external_id':'BV0000000002'})
    before = store.query('SELECT * FROM publications')
    with pytest.raises(PublishUnknown):
        publisher.reconcile('key')
    assert store.query('SELECT * FROM publications') == before


@pytest.mark.parametrize('answer', ['late_result', 'late_error'])
def test_outdated_reconcile_cannot_regress_verified_pair(fixture, answer):
    def lookup(*args):
        # A second connection commits a verified result while the older HTTP call waits.
        with Store(store.path).transaction() as db:
            db.execute("UPDATE publications SET state='completed',updated_at=updated_at+1 WHERE idempotency_key='key'")
            db.execute("UPDATE jobs SET state='completed',result=?,updated_at=updated_at+1 WHERE job_id=?",
                       (encode({'receipt':'new'}),jid))
        if answer == 'late_error':
            raise HubError('AUTH_EXPIRED')
        return {'state':'awaiting_moderation','external_id':'BV0000000001'}
    store, jid, publisher = video(fixture, lookup)
    service = SimpleNamespace(store=store, publisher=publisher)
    BilibiliService.reconcile(service,{})
    assert store.query("SELECT state FROM publications")[0]['state']=='completed'
    assert store.get(jid)['state']=='completed'
    assert store.get(jid)['result']=={'receipt':'new'}
    assert not store.query("SELECT * FROM events")


def test_completed_parent_protected_from_late_machine_failure(fixture,monkeypatch):
    service, store, jid, _ = stale_tweet(fixture)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='publish_unknown' WHERE job_id=?",(jid,))
        db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ('saved',jid,'bilibili','x','10002','site_uid:1000',service.kind,'dispatching',None,None,time.time()))
    def late_failure(*args):
        with Store(store.path).transaction() as db:
            db.execute("UPDATE publications SET state='completed',external_id='409',updated_at=updated_at+1 WHERE job_id=?",(jid,))
            db.execute("UPDATE jobs SET state='completed',result=?,external_publish_id='409',updated_at=updated_at+1 WHERE job_id=?",
                       (encode({'receipt':'new'}),jid))
        raise PublishUnknown()
    monkeypatch.setattr('services.hub.web_publish.run_machine_tweet',late_failure)
    service.reconcile({})
    assert store.get(jid)['result']=={'receipt':'new'}
    assert not store.query("SELECT * FROM events")


@pytest.mark.parametrize('change',['cancelled','other_result'])
def test_machine_receipt_cannot_overwrite_a_changed_parent(fixture,tmp_path,monkeypatch,change):
    from hashlib import sha256
    service, store, jid, _ = stale_tweet(fixture)
    uid='1000'
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='publish_unknown',result=? WHERE job_id=?",
                   (encode({'machine_web':{'manifest_sha256':'abc'}}),jid))
        db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ('pending',jid,'bilibili','x','10002','site_uid:'+uid,service.kind,'dispatching',None,None,time.time()))
    stale=store.get(jid)
    manifest={'target_site_uid':uid,'caption':'synthetic caption','render':{'sha256':'image'}}
    service._snapshot=lambda _: (stale,manifest)
    service.files._file=lambda j,p: tmp_path / p
    screenshot=tmp_path/'evidence.fixture';screenshot.write_bytes(b'owned fixture')
    observation={'version':'operator-browser-publication-observation-v1','url':'https://t.bilibili.com/123',
                 'site_uid':uid,'caption':manifest['caption'],'artifact_sha256':'image','screenshot_file':str(screenshot),
                 'screenshot_sha256':sha256(screenshot.read_bytes()).hexdigest(),'visible_in_owner_browser':True}
    evidence=tmp_path/'visible-evidence.json';evidence.write_text(encode(observation),encoding='utf-8')
    monkeypatch.setattr('services.hub.tweet_repost_check_v1.enqueue_check',lambda *a,**kw:'test-followup')
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state=?,result=?,updated_at=updated_at+1 WHERE job_id=?",
                   ('failed' if change=='cancelled' else 'publish_unknown',encode({'newer':True}),jid))
    before=store.get(jid)
    with pytest.raises(HubError):
        service.record_visible('machine-policy',jid,evidence)
    assert store.get(jid)==before
    assert store.query('SELECT state FROM publications')[0]['state']=='dispatching'
