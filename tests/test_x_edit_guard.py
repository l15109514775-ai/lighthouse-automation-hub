"""Isolated SQLite reservation tests. No browser, real HTTP, account or signed review."""
from concurrent.futures import ThreadPoolExecutor
import hashlib,json,time,uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.hub.db import Store,encode
from services.hub.errors import HubError
from services.hub.machine_tweets import MachineTweets
from services.hub.supervised_web import SupervisedWeb, KIND
from services.hub.x_edit_guard import require_unreserved_edit

ACCOUNT='site_uid:12345'
POLICY='machine-tweet-v4-api-relations'
MISSING=object()


@pytest.fixture
def db(tmp_path):
    store=Store(tmp_path/'data/hub.sqlite3')
    store.init()
    return store


def new(db,ident='100',edits=MISSING,*,official=False,role='post',policy=POLICY):
    post={'id':ident,'text':'owned synthetic text'}
    if edits is not MISSING:
        post['edit_history_tweet_ids']=edits
    payload={'post':post}
    if official:payload['source_api']='x-v2-official'
    if role!='post':
        linked={'post':{'id':'200','edit_history_tweet_ids':['100','200']}}
        post['referenced_tweets']=[{'type':role,'id':'200'}]
        payload['reference_context']={'relations':[{'source':linked}]}
        payload['references']=[linked]
    jid=db.enqueue('x',ident,'tweet_process','tweet',payload,policy)
    return db.get(jid)


def add(conn,job,state='completed',account=ACCOUNT,key=None,kind='other-policy'):
    ident='991122334455' if state in ('completed','owner_deleted') else None
    conn.execute('INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        (key or str(uuid.uuid4()),job['job_id'],'bilibili','x',job['source_id'],account,
         kind,state,ident,None,time.time()))


def check(db,job):
    with db.transaction() as conn:
        require_unreserved_edit(conn,job,ACCOUNT)


@pytest.mark.parametrize('state',['dispatching','unknown','completed','owner_deleted','awaiting_moderation','failed','rejected'])
@pytest.mark.parametrize('reverse',[False,True])
def test_cross_version_blocks_either_order(db,state,reverse):
    old=new(db)
    edited=new(db,'200',['100','200'],official=True)
    prior,current=(edited,old) if reverse else (old,edited)
    with db.transaction() as conn:
        add(conn,prior,state)
    with pytest.raises(HubError,match='X_EDIT_CHAIN_RECONCILE_REQUIRED') as exc:
        check(db,current)
    assert exc.value.review and not exc.value.retryable
    assert len(db.query('SELECT * FROM publications'))==1


@pytest.mark.parametrize('role',['quoted','replied_to'])
def test_reference_context_is_not_an_edit(db,role):
    other=new(db,'200',['100','200'])
    with db.transaction() as conn:add(conn,other)
    check(db,new(db,'300',['300'],official=True,role=role))


def test_other_account_is_independent(db):
    other=new(db,'200',['100','200'])
    with db.transaction() as conn:add(conn,other,account='site_uid:994455')
    check(db,new(db))


def test_indirect_chain_is_covered_even_with_legacy_base(db):
    old=new(db)
    new(db,'200',['100','200'])
    current=new(db,'300',['200','300'])
    with db.transaction() as conn:add(conn,old,state='unknown')
    with pytest.raises(HubError,match='X_EDIT_CHAIN_RECONCILE_REQUIRED'):
        check(db,current)


@pytest.mark.parametrize('edits',[None,[],['100',4],['100','100'],['200'],['other','100'],'100'])
def test_invalid_chains_fail_closed(db,edits):
    with pytest.raises(HubError,match='X_EDIT_HISTORY_NOT_VERIFIED'):
        check(db,new(db,edits=edits))


def test_legacy_singletons_and_current_official_history(db):
    check(db,new(db))
    check(db,new(db,'200',['200'],official=True))
    with pytest.raises(HubError,match='X_EDIT_HISTORY_NOT_VERIFIED'):
        check(db,new(db,'300',official=True))


def test_current_older_revision_not_eligible(db):
    old=new(db)
    current=new(db,'200',['100','200'])
    with pytest.raises(HubError,match='X_EDIT_LATEST_REVIEW_REQUIRED'):
        check(db,old)
    check(db,current)


def test_current_explicitly_stale_history(db):
    with pytest.raises(HubError,match='X_EDIT_LATEST_REVIEW_REQUIRED'):
        check(db,new(db,'200',['200','300']))


def test_orphaned_unknown_cannot_be_republished(db):
    old=new(db)
    with db.transaction() as conn:
        conn.execute("UPDATE jobs SET state='publish_unknown' WHERE job_id=?",(old['job_id'],))
    with pytest.raises(HubError,match='X_EDIT_CHAIN_RECONCILE_REQUIRED'):
        check(db,new(db,'200',['100','200']))


def test_owner_tombstone_does_not_grant_related_edits(db):
    active=new(db)
    with db.transaction() as conn:
        conn.execute("INSERT INTO source_tombstones VALUES('x','100','OWNER_BACKLOG_CLEARED',1,?,'owner_clear_all')",(active['job_id'],))
    with pytest.raises(HubError,match='X_EDIT_CHAIN_OWNER_HOLD'):
        check(db,new(db,'200',['100','200']))


def test_requires_transaction_and_rechecks_source(db):
    current=new(db)
    with db.connect() as conn:
        with pytest.raises(HubError,match='X_EDIT_RESERVATION_TRANSACTION_REQUIRED'):
            require_unreserved_edit(conn,current,ACCOUNT)
    with db.transaction() as conn:
        conn.execute("UPDATE jobs SET payload='{}' WHERE job_id=?",(current['job_id'],))
    with pytest.raises(HubError,match='X_EDIT_SOURCE_CHANGED'):
        check(db,current)


def test_two_connections_can_never_reserve_the_same_chain_twice(db):
    first=new(db,'200',['100','200'])
    other=new(db,'300',['100','300'])
    def attempt(job):
        try:
            with db.transaction() as conn:
                require_unreserved_edit(conn,job,ACCOUNT)
                add(conn,job,state='dispatching')
                return True
        except HubError as exc:
            assert exc.code=='X_EDIT_CHAIN_RECONCILE_REQUIRED'
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(attempt,(first,other)))==1
    assert len(db.query("SELECT * FROM publications WHERE state='dispatching'"))==1


def service_for(db,job,mode):
    settings=SimpleNamespace(root=db.path.parent.parent,config={'policy_version':POLICY,'max_attempts':4})
    args=dict(site_uid='12345',artifact_sha256='abc',caption_sha256='def')
    if mode=='machine-policy':
        svc=MachineTweets(settings,db)
        svc.version=POLICY
        svc.fresh=lambda job:None
        svc.source_check=lambda job:None
        state,stage='upload_pending','verified'
    else:
        svc=SupervisedWeb(settings,db)
        state,stage='awaiting_review','human_reviewed_render_ready'
    manifest={'target_site_uid':'12345','render':{'sha256':'abc'},'caption_sha256':'def'}
    svc._snapshot=lambda jid:(db.get(jid),manifest)
    with db.transaction() as conn:
        conn.execute('UPDATE jobs SET state=?,stage=? WHERE job_id=?',(state,stage,job['job_id']))
    return lambda:svc.reserve(mode,job['job_id'],**args)


@pytest.mark.parametrize('mode',['machine-policy','maintenance'])
def test_both_actual_reservation_paths_are_guarded(db,mode):
    old=new(db)
    with db.transaction() as conn:add(conn,old,'completed')
    edited=new(db,'200',['100','200'],official=True)
    reserve=service_for(db,edited,mode)
    with pytest.raises(HubError,match='X_EDIT_CHAIN_RECONCILE_REQUIRED'):
        reserve()
    assert not db.query("SELECT * FROM publications WHERE source_id='200'")
    assert not db.query("SELECT * FROM audit WHERE target=?",(edited['job_id'],))


@pytest.mark.parametrize('mode',['machine-policy','maintenance'])
def test_accepted_singleton_still_reserves_once(db,mode):
    current=new(db)
    reserve=service_for(db,current,mode)
    assert reserve()['can_click_publish']
    assert not reserve()['can_click_publish']
    assert db.get(current['job_id'])['state']=='publish_unknown'
    assert len(db.query('SELECT * FROM publications'))==1


def test_supervised_exact_nonacceptance_only(db,monkeypatch,tmp_path):
    current=new(db)
    reserve=service_for(db,current,'maintenance')
    f=tmp_path/'owned-synthetic-evidence'
    f.write_bytes(b'owned nonacceptance test only')
    proof=dict(confirmed=True,consumed=False,file=str(f),sha256=hashlib.sha256(f.read_bytes()).hexdigest())
    monkeypatch.setattr('services.hub.supervised_web.TweetReviews._file',lambda *args:f)
    key=hashlib.sha256(encode(['bilibili','x','100',ACCOUNT,KIND]).encode()).hexdigest()
    with db.transaction() as conn:
        add(conn,current,'rejected',key=key,kind=KIND)
        conn.execute('UPDATE jobs SET result=? WHERE job_id=?',
                     (encode({'web_nonacceptance':proof}),current['job_id']))
    assert reserve()['can_click_publish']
    assert db.get(current['job_id'])['result']['web_nonacceptance']['consumed']
    assert not reserve()['can_click_publish']
    assert len(db.query('SELECT * FROM publications'))==1


def test_time_override_is_not_replacement_authority(db,monkeypatch):
    old=new(db)
    active=new(db,'200',['100','200'])
    with db.transaction() as conn:add(conn,old,'owner_deleted')
    monkeypatch.setattr('services.hub.machine_tweets.active_backfill',
                        lambda *_:{'job_id':active['job_id'],'source_id':'200'})
    reserve=service_for(db,active,'machine-policy')
    with pytest.raises(HubError,match='X_EDIT_CHAIN_RECONCILE_REQUIRED'):
        reserve()
    assert len(db.query('SELECT * FROM publications'))==1


def test_explicit_owner_exception_for_cleared_exact_sid_remains(db,monkeypatch):
    active=new(db)
    with db.transaction() as conn:
        conn.execute("INSERT INTO source_tombstones VALUES('x','100','OWNER_BACKLOG_CLEARED',1,?,'owner_clear_all')",(active['job_id'],))
    reserve=service_for(db,active,'machine-policy')
    with pytest.raises(HubError,match='OWNER_BACKLOG_CLEARED'):
        reserve()
    monkeypatch.setattr('services.hub.machine_tweets.active_backfill',
                        lambda *_:{'job_id':active['job_id'],'source_id':'100'})
    assert reserve()['can_click_publish']
    assert not reserve()['can_click_publish']


def test_malformed_unrelated_post_does_not_block_new_post(db):
    new(db,'111',[12,34])
    check(db,new(db,'222',['222']))


def test_sibling_held_after_rejected_supervised_click(db):
    old=new(db)
    current=new(db,'200',['100','200'])
    with db.transaction() as conn:
        add(conn,old,'rejected',key='legacy')
        with pytest.raises(HubError,match='X_EDIT_CHAIN_RECONCILE_REQUIRED'):
            require_unreserved_edit(conn,current,ACCOUNT,confirmed_retry_key='legacy')