"""Real SQLite, local publication evidence only, no browser or accounts."""
import time

import pytest

from services.hub.db import encode
from services.hub.source_receipts import digest
from services.hub.machine_tweets import MachineTweets, VERSION, KIND


def bind(store, parent, child, *, mode='processing', attempts=4, existing=False):
    request={'parent_job_id':parent,'version':VERSION,'manifest_sha256':'a'*64}
    result={'machine_dispatch_job_id':child,
            'machine_web':{'manifest_sha256':'a'*64,'policy':VERSION,
                           'state':'completed','external_publish_id':'123','external_url':'https://t.bilibili.com/123'},
            'publication':{'transport':'website_ui','policy':VERSION,'state':'completed',
                           'external_id':'123','url':'https://t.bilibili.com/123'},
            'website_publication_evidence':{'sha256':'b'*64,'observer':'server_browser_ui',
                'file':str(store.path.parent.parent/'media'/parent/'website-attempts'/
                           '11111111-1111-4111-8111-111111111111'/'visible-result.json')}}
    pid=store.get(parent)['source_id']
    account='site_uid:1000000000000000'
    key=digest(['bilibili','x',pid,account,KIND])
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='completed',stage='machine_publication_visible',external_publish_id='123',result=? WHERE job_id=?",
                   (encode(result),parent))
        db.execute("UPDATE jobs SET state=?,attempts=?,lease_owner=?,lease_until=?,payload=? WHERE job_id=?",
                   (mode,attempts,'interrupted' if mode=='processing' else None,1 if mode=='processing' else None,encode(request),child))
        if existing:
            db.execute("UPDATE publications SET state='completed',external_id='123',external_url='https://t.bilibili.com/123',idempotency_key=? WHERE job_id=?",(key,parent))
        else:
            db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (key,parent,'bilibili','x',pid,account,KIND,'completed','123','https://t.bilibili.com/123',time.time()))


@pytest.fixture
def pair(runtime):
    settings,store=runtime
    p=store.enqueue('x','1234567','tweet_process','tweet',{},VERSION+':source-2')
    c=store.enqueue('machine_web',p,'tweet_machine_publish','tweet',{},VERSION)
    bind(store,p,c)
    return settings,store,p,c


def recover(store):
    return store.recover('tweet',4,job_types=('tweet_machine_publish',))


@pytest.mark.parametrize('attempts',[1,4])
def test_parent_commit_survives_loss_of_child_ack(pair,attempts):
    _,store,p,c=pair
    with store.transaction() as db:
        db.execute("UPDATE jobs SET attempts=? WHERE job_id=?",(attempts,c))
    before=store.query("SELECT * FROM publications")
    assert store.recover('tweet',4,job_types=('another',))==0
    assert recover(store)==1 and recover(store)==0
    child=store.get(c)
    assert child['state']=='completed' and child['external_publish_id']=='123'
    assert child['attempts']==attempts and child['lease_owner'] is None
    assert child['result']['previous_dispatch_state']=='processing'
    assert child['result']['reconciled_result']['sent'] is False
    assert store.query("SELECT * FROM publications")==before
    assert len(store.query("SELECT * FROM audit WHERE action='machine_receipt_reconciled' AND target=?",(c,)))==1


@pytest.mark.parametrize('damage', ['manifest','evidence','external_id','wrong_child','wrong_version','source','bad_json','deleted'])
def test_conflicting_proof_never_retries_or_completes(pair,damage):
    _,store,p,c=pair
    with store.transaction() as db:
        if damage=='deleted':
            db.execute("UPDATE publications SET state='owner_deleted'")
        elif damage=='bad_json':
            db.execute("UPDATE jobs SET payload='[]' WHERE job_id=?",(c,))
        elif damage=='wrong_version':
            db.execute("UPDATE jobs SET policy_version='machine-tweet-v2' WHERE job_id=?",(c,))
        elif damage=='source':
            db.execute("UPDATE jobs SET source_id='different' WHERE job_id=?",(p,))
        elif damage=='external_id':
            db.execute("UPDATE jobs SET external_publish_id='456' WHERE job_id=?",(c,))
        else:
            path={'manifest':'$.machine_web.manifest_sha256','evidence':'$.website_publication_evidence.sha256',
                  'wrong_child':'$.machine_dispatch_job_id'}[damage]
            db.execute("UPDATE jobs SET result=json_set(result,?,'bad') WHERE job_id=?",(path,p))
    assert recover(store)==1
    assert store.get(c)['state']=='awaiting_review'
    assert store.get(c)['error_code']=='MACHINE_RECEIPT_CONFLICT'
    assert store.get(p)['state']=='completed'


def test_unconfirmed_reservation_after_restart_is_lookup_only(runtime):
    _,store=runtime
    p=store.enqueue('x','source','tweet_process','tweet',{},VERSION)
    child=store.enqueue('machine_web',p,'tweet_machine_publish','tweet',{},VERSION)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='publish_unknown' WHERE job_id=?",(p,))
        db.execute("UPDATE jobs SET state='processing',lease_owner='lost',lease_until=1,attempts=4 WHERE job_id=?",(child,))
        db.execute("INSERT INTO publications VALUES('reservation',?,'bilibili','x','source','site',?,'dispatching',NULL,NULL,0)",(p,KIND))
    assert recover(store)==1 and store.get(child)['state']=='publish_unknown'
    assert store.get(child)['attempts']==4 and store.get(child)['lease_owner'] is None


def test_return_value_alone_cannot_close_children(runtime,monkeypatch):
    s,store=runtime
    p=store.enqueue('x','source','tweet_process','tweet',{},VERSION)
    child=store.enqueue('machine_web',p,'tweet_machine_publish','tweet',{},VERSION)
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='publish_unknown'")
        db.execute("INSERT INTO publications VALUES('reservation',?,'bilibili','x','source','site',?,'dispatching',NULL,NULL,0)",(p,KIND))
    monkeypatch.setattr('services.hub.web_publish.run_machine_tweet',lambda *a:{'state':'completed','external_id':'123','url':'https://t.bilibili.com/123'})
    MachineTweets(s,store).reconcile({})
    assert store.get(child)['state']=='publish_unknown'
    assert not store.get(child)['external_publish_id']
    assert store.get(p)['state']=='publish_unknown'
