import sqlite3
from pathlib import Path

import pytest


def test_publication_monotonicity_audit_and_reversible_ddl(runtime):
    _, store = runtime
    jid = store.enqueue('x', '1100', 'tweet_process', 'tweet', {}, 'test')
    with store.transaction() as db:
        db.execute("INSERT INTO publications VALUES('receipt',?,'bilibili','x','1100','site','test','completed','123','https://t.bilibili.com/123',10)",(jid,))
    with pytest.raises(sqlite3.IntegrityError,match='CONFIRMED_RECEIPT_CONFLICT'):
        with store.transaction() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE job_id=?",(jid,))
            db.execute("UPDATE publications SET state='unknown' WHERE job_id=?",(jid,))
    assert store.get(jid)['state']=='pending'
    assert len(store.query('select * from delivery_history'))==1
    with store.transaction() as db:
        db.execute("UPDATE publications SET state='owner_deleted' WHERE job_id=?",(jid,))
    assert store.query('select current_state from delivery_history order by seq')==[{'current_state':'completed'},{'current_state':'owner_deleted'}]
    with sqlite3.connect(store.path) as db:
        db.executescript((Path(__file__).parents[1]/'scripts/ops/rollback_delivery_history.sql').read_text())
        assert db.execute('select count(*) from delivery_history').fetchone()==(2,)
        assert db.execute("select count(*) from sqlite_master where type='trigger' and name like 'delivery_%'").fetchone()==(0,)
    store.init()
    assert store.query('select external_id from publications')==[{'external_id':'123'}]
