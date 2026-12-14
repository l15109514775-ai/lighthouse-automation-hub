"""SQLite-only publication identity and migration regression tests."""
from pathlib import Path
import sqlite3

import pytest


ROOT = Path(__file__).parents[1]
UP = ROOT / 'scheduler/migrations/020_receipt_identity.sql'
DOWN = ROOT / 'scripts/ops/rollback_receipt_identity.sql'


@pytest.fixture
def ledger(runtime):
    _, store = runtime
    job = store.enqueue('x', 'source', 'tweet_process', 'tweet', {}, 'fixture')
    with store.transaction() as db:
        db.execute("INSERT INTO publications VALUES('key',?,'bilibili','x','source','site','dynamic','completed','42',NULL,1)", (job,))
    return store


@pytest.mark.parametrize('field', ['source_id','source_platform','job_id','account_id','platform',
                                   'idempotency_key','kind','external_id','state'])
def test_completed_receipt_cannot_change_identity(ledger, field):
    before = ledger.query('SELECT * FROM publications')
    with pytest.raises(sqlite3.IntegrityError, match='CONFIRMED_RECEIPT_CONFLICT'):
        with ledger.transaction() as db:
            db.execute(f"UPDATE publications SET {field}='other'")
    assert ledger.query('SELECT * FROM publications') == before


@pytest.mark.parametrize('expression', ['NULL',"''","' '","char(10)","x'41'"])
def test_completion_needs_id_at_insert_and_reconciliation(ledger, expression):
    with ledger.transaction() as db:
        job = db.execute("SELECT job_id FROM publications").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match='PUBLICATION_RECEIPT_REQUIRED'):
            db.execute(f"INSERT INTO publications VALUES('new',?,'bilibili','x','new','site','dynamic','completed',{expression},NULL,2)", (job,))
        db.execute("INSERT INTO publications VALUES('new',?,'bilibili','x','new','site','dynamic','unknown',NULL,NULL,2)", (job,))
        with pytest.raises(sqlite3.IntegrityError, match='PUBLICATION_RECEIPT_REQUIRED'):
            db.execute(f"UPDATE publications SET state='completed',external_id={expression} WHERE idempotency_key='new'")
        db.execute("DELETE FROM publications WHERE idempotency_key='new' AND state='unknown'")
        assert db.execute("SELECT count(*) FROM publications").fetchone()[0] == 1


@pytest.mark.parametrize('recursive', [0,1])
def test_implicit_replacement_conflicts_and_immutable_history(ledger, recursive):
    with ledger.transaction() as db:
        db.execute(f"PRAGMA recursive_triggers={recursive}")
        original = db.execute('SELECT rowid,* FROM publications').fetchone()
        key, job = original['idempotency_key'], original['job_id']
        db.execute("INSERT INTO publications VALUES('b',?,'bilibili','x','second','site','dynamic','unknown',NULL,NULL,2)", (job,))
        for sql, args in [
            ("DELETE FROM publications WHERE idempotency_key=?", (key,)),
            ("INSERT OR REPLACE INTO publications VALUES('key',?,'bilibili','x','alt','site','dynamic','unknown',NULL,NULL,3)", (job,)),
            ("INSERT OR REPLACE INTO publications VALUES('other',?,'bilibili','x','source','site','dynamic','unknown',NULL,NULL,3)", (job,)),
            ("INSERT OR REPLACE INTO publications(rowid,idempotency_key,job_id,platform,source_platform,"
             "source_id,account_id,kind,state,external_id,external_url,updated_at) "
             "VALUES(?,'other',?,'bilibili','x','alt','site','dynamic','unknown',NULL,NULL,3)", (original['rowid'], job)),
            ("UPDATE OR REPLACE publications SET source_id='source' WHERE idempotency_key='b'", ()),
            ("UPDATE OR REPLACE publications SET rowid=? WHERE idempotency_key='b'", (original['rowid'],)),
            ("INSERT INTO publications VALUES('key',?,'bilibili','x','source','site','dynamic','completed','42',NULL,4) "
             "ON CONFLICT(idempotency_key) DO UPDATE SET source_id='another'", (job,)),
        ]:
            with pytest.raises(sqlite3.IntegrityError, match='CONFIRMED_RECEIPT_CONFLICT'):
                db.execute(sql, args)
        for sql in ("DELETE FROM delivery_history", "UPDATE delivery_history SET error_code='fake'",
                    "INSERT OR REPLACE INTO delivery_history SELECT * FROM delivery_history LIMIT 1"):
            with pytest.raises(sqlite3.IntegrityError, match='DELIVERY_HISTORY_IMMUTABLE'):
                db.execute(sql)
        assert tuple(db.execute("SELECT rowid,* FROM publications WHERE idempotency_key='key'").fetchone()) == tuple(original)


def test_replacement_keeps_original_receipt_and_new_identity(ledger):
    with ledger.transaction() as db:
        db.execute("UPDATE publications SET external_url='https://t.bilibili.com/42'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE publications SET external_url='https://t.bilibili.com/43'")
        db.execute("UPDATE publications SET kind='dynamic:owner_deleted:42',state='owner_deleted'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE publications SET state='unknown',external_id=NULL")
        job = db.execute("SELECT job_id FROM publications").fetchone()[0]
        db.execute("INSERT INTO publications VALUES('replacement',?,'bilibili','x','source','site','dynamic','dispatching',NULL,NULL,2)", (job,))
        db.execute("UPDATE publications SET state='completed',external_id='43' WHERE idempotency_key='replacement'")
    assert ledger.query('SELECT state,external_id FROM publications ORDER BY updated_at') == [
        {'state':'owner_deleted','external_id':'42'}, {'state':'completed','external_id':'43'}]


def test_migration_rehearsal_preserves_records_and_v19_guards(ledger):
    before = ledger.query('SELECT * FROM delivery_history')
    with sqlite3.connect(ledger.path) as db:
        for path in (DOWN, DOWN):
            db.executescript(path.read_text('utf8'))
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'receipt_v20_%'").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'delivery_%'").fetchone() == (4,)
        assert not db.execute("SELECT 1 FROM schema_migrations WHERE version=20").fetchone()
        for path in (UP, UP):
            db.executescript(path.read_text('utf8'))
        assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    assert ledger.query('SELECT * FROM delivery_history') == before
