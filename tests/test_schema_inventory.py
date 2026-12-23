"""Synthetic files only. No access to a production ledger or service."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from scripts.ops import schema_inventory as inv
from services.hub.db import Store

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / 'scheduler/migrations'
MIGRATIONS = sorted(path for path in SQL.glob('*.sql') if int(path.name[:3]) <= 20)
UP = MIGRATIONS[-1]
DOWN = ROOT / 'scripts/ops/rollback_receipt_identity.sql'


def apply(db, through):
    for path in MIGRATIONS[:through]:
        db.executescript(path.read_text('utf-8'))


def build_reference():
    """Regenerate only from reviewed local migration sources, never a live database."""
    definitions = {}
    script_hashes = {}
    with closing(sqlite3.connect(':memory:')) as db:
        for step, path in enumerate(MIGRATIONS, 1):
            assert int(path.name[:3]) == step
            script_hashes[path.name] = inv._script_digest(path)
            db.executescript(path.read_text('utf-8'))
            for key, (_, digest) in inv._catalog(db).items():
                if key not in definitions or definitions[key][1] != digest:
                    definitions[key] = (step, digest)
    return definitions, script_hashes


def test_reference_reproduces_pinned_objects_and_source_files():
    assert build_reference() == (inv.OBJECTS, inv.SCRIPTS)
    assert len(inv.SCRIPTS) == 20
    assert len([k for k in inv.OBJECTS if k.startswith('trigger:')]) == 13


def test_absent_corrupt_and_empty_database(tmp_path):
    path = tmp_path / 'sensitive-absent.db'
    assert inv.inventory(path)['status'] == 'unknown'
    assert not path.exists()
    path.write_bytes(b'not sqlite')
    assert inv.inventory(path)['status'] == 'unknown'
    path.write_bytes(b'')
    result = inv.inventory(path)
    assert result['status'] == 'drift'
    assert result['versions']['020'] == {'structure':'absent', 'ledger':'missing'}
    assert 'table:delivery_history' in result['missing']
    assert path.read_bytes() == b''


@pytest.mark.parametrize('number', [17, 18, 19, 20])
def test_legacy_versions_checked_by_structure_not_only_markers(tmp_path, number):
    path = tmp_path / 'fixture.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        apply(db, number)
    before = path.read_bytes()
    result = inv.inventory(path, SQL)
    assert path.read_bytes() == before
    assert result['status'] == ('ok' if number == 20 else 'drift')
    assert result['files']['status'] == 'ok'
    for v in (18,19):
        assert result['versions'][str(v).zfill(3)] == {
            'structure': 'present' if number >= v else 'absent',
            'ledger': 'not_recorded_by_design'}
    assert result['matching_triggers'] == (13 if number == 20 else 4 if number == 19 else 0)
    assert result['missing_required_markers'] == ([] if number == 20 else [20])


def test_mixed_image_missing_018_and_019_despite_marker_020(tmp_path):
    path = tmp_path / 'fixture.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        apply(db,17)
        db.execute("INSERT INTO schema_migrations VALUES(20,datetime('now'))")
        db.commit()
    result = inv.inventory(path)
    assert result['versions']['020'] == {'structure':'absent', 'ledger':'recorded'}
    assert result['versions']['019']['structure']=='absent'
    assert result['versions']['018']['structure']=='absent'
    assert result['status']=='drift'


def test_migration_from_old_fixture_keeps_business_evidence_and_seed(tmp_path):
    path = tmp_path / 'fixture.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        apply(db,18)
        db.execute("UPDATE youtube_acquisition_access SET paused=1,revision=3,updated_at=1")
        db.execute("""INSERT INTO jobs (job_id,source_platform,source_id,job_type,queue,state,
                    created_at,updated_at,attempts,policy_version,payload,external_publish_id)
                    VALUES ('synthetic','x','source','tweet_process','tweet','completed',1,2,3,
                            'fixture','{}','42')""")
        db.execute("""INSERT INTO publications VALUES
                    ('key','synthetic','bilibili','x','source','site','dynamic','completed','42',NULL,1)""")
        db.commit()
        saved = db.execute('SELECT * FROM publications').fetchall()
    store = Store(path)
    store.init()
    first = inv.inventory(path, SQL)
    assert first['status']=='ok' and first['journal_mode']=='wal'
    store.init()
    assert first == inv.inventory(path, SQL)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT paused,revision FROM youtube_acquisition_access").fetchone()==(1,3)
        assert db.execute('SELECT * FROM publications').fetchall()==saved
        assert db.execute("SELECT attempts FROM jobs").fetchone()==(3,)
        assert db.execute("SELECT COUNT(*) FROM delivery_history").fetchone()==(0,)
        with pytest.raises(sqlite3.IntegrityError,match='CONFIRMED_RECEIPT_CONFLICT'):
            db.execute("DELETE FROM publications WHERE idempotency_key='key'")
        db.rollback()
        db.executescript(DOWN.read_text('utf-8'))
        assert inv.inventory(path)['status']=='drift'
        db.executescript(UP.read_text('utf-8'))
        assert inv.inventory(path,SQL)==first
        assert db.execute('SELECT * FROM publications').fetchall()==saved


@pytest.mark.parametrize('ddl,key', [
    ("DROP INDEX jobs_kind_state_updated; CREATE INDEX jobs_kind_state_updated ON jobs(state,job_type,updated_at)",
     'index:jobs_kind_state_updated'),
    ("DROP TRIGGER receipt_v20_protect_delete; CREATE TRIGGER receipt_v20_protect_delete BEFORE DELETE ON publications BEGIN SELECT 1; END",
     'trigger:receipt_v20_protect_delete'),
    ("DROP TABLE youtube_acquisition_access; CREATE TABLE youtube_acquisition_access(singleton INTEGER PRIMARY KEY)",
     'table:youtube_acquisition_access'),
])
def test_same_name_different_sql_is_drift(tmp_path, ddl, key):
    path = tmp_path/'fixture.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        apply(db,20)
        db.executescript(ddl+';')
    result = inv.inventory(path)
    assert result['status']=='drift' and key in result['changed']
    if key.startswith('trigger:'):
        Store(path).init()
        assert key in inv.inventory(path)['changed']  # IF NOT EXISTS cannot replace drift


def test_live_wal_snapshot_detects_committed_only_and_does_not_lock_writes(tmp_path):
    path = tmp_path / 'fixture.sqlite3'
    Store(path).init()
    with closing(sqlite3.connect(path)) as db:
        db.execute("DELETE FROM youtube_acquisition_access")
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TRIGGER receipt_v20_history_delete")
        report = inv.inventory(path)
        assert report['status']=='drift'
        assert report['versions']['018']['structure']=='missing_seed'
        assert report['versions']['020']['structure']=='present'
        db.rollback()
        assert db.execute('SELECT COUNT(*) FROM youtube_acquisition_access').fetchone()==(0,)


def test_future_marker_and_protected_trigger_fail_without_disclosing_source(tmp_path):
    path = tmp_path/'fixture.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        apply(db,20)
        db.executescript("""CREATE TABLE private_extension(v TEXT);
            CREATE TRIGGER extra_secret BEFORE UPDATE ON publications BEGIN SELECT 'fixture-secret'; END;
            INSERT INTO schema_migrations VALUES(1001,datetime('now'));""")
    report = inv.inventory(path)
    assert report['status']=='drift' and report['unexpected_versions']==[1001]
    assert report['additional_protected_triggers']==1
    assert report['additional_objects']=={'table':1,'trigger':1}
    assert 'secret' not in json.dumps(report) and 'private_extension' not in json.dumps(report)


def test_simulated_short_role_image_and_altered_sql_are_not_executed(tmp_path):
    path = tmp_path/'fixture.sqlite3'
    Store(path).init()
    role = tmp_path/'partial'
    role.mkdir()
    for p in MIGRATIONS[:17]:
        (role/p.name).write_bytes(p.read_bytes())
    (role/MIGRATIONS[2].name).write_text("DROP TABLE jobs;",encoding='utf8')
    (role/'999_untrusted.sql').write_text("DROP TABLE publications;",encoding='utf8')
    report = inv.inventory(path,role)
    assert report['status']=='drift' and report['database_status']=='ok'
    assert report['files']['missing']==sorted(p.name for p in MIGRATIONS[17:])
    assert report['files']['changed']==[MIGRATIONS[2].name]
    assert report['files']['unlisted_count']==1
    assert inv.inventory(path)['status']=='ok'


def test_cli_is_standalone_and_redacted(tmp_path):
    path = tmp_path / 'confidential-path.sqlite3'
    Store(path).init()
    result = subprocess.run([sys.executable,'-I','-B',str(Path(inv.__file__)),'--db',str(path)],
                            capture_output=True,timeout=10,text=True)
    assert result.returncode==0 and json.loads(result.stdout)['status']=='ok'
    assert 'confidential-path' not in result.stdout+result.stderr
