from copy import deepcopy
from pathlib import Path
import sqlite3
import tomllib
import pytest
from services.hub.config import Settings
from services.hub.db import Store


@pytest.fixture
def runtime(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cfg = tomllib.loads((root / 'config/hub.toml').read_text('utf-8'))
    settings = Settings(tmp_path, deepcopy(cfg))
    settings.prepare()
    store = Store(settings.db_path)
    store.init()
    return settings, store


def enqueue(store, kind='test', queue='tweet', source_id='123'):
    return store.enqueue('x', source_id, kind, queue, {'synthetic': True}, 'human-review-v1')


def inject_legacy_receipt(db, sql, args=(), *, error='CONFIRMED_RECEIPT_CONFLICT'):
    """Prove rejection first, then reproduce a pre-guard corruption in this fixture only."""
    with pytest.raises(sqlite3.IntegrityError,match=error):
        db.execute(sql,args)
    assert db.in_transaction
    guards=db.execute("""SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='publications'
                       AND name IN ('delivery_confirmed_receipt_guard','receipt_v20_protect_identity',
                                    'receipt_v20_update_identity','receipt_v20_insert_identity',
                                    'receipt_v20_insert_collision')
                       ORDER BY name""").fetchall()
    assert len(guards)==5
    for name,_ in guards:
        db.execute('DROP TRIGGER '+name)
    assert db.execute(sql,args).rowcount==1
    for _,definition in guards:
        db.execute(definition)
