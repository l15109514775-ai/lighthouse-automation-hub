"""No providers or credentials. Build synthetic data on the real BackupLedger schema."""
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts.ops.backup_headroom import assess
from services.hub.cloudbase_backup_runtime import BackupLedger, BackupLimits

SH = ZoneInfo("Asia/Shanghai")
DAY = datetime(2026, 12, 23, 12, 0, tzinfo=SH)
SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/ops/backup_headroom.py'


def config(path, *, daily=50, monthly=250, per_day=1_000_000_000, per_month=8_000_000_000):
    path.write_text(f'''[cloudbase]
enabled = true
credential_file = "unit-secret-forbidden"
[limits]
daily_requests = {daily}
monthly_requests = {monthly}
daily_network_bytes = {per_day}
monthly_network_bytes = {per_month}
''', encoding='utf-8')


def charge(db, operation, dt, count, state='done', amount=1_000_000):
    db.executemany('INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?)', [
        (f'{operation}-{i}', operation, dt.timestamp(), dt.strftime('%Y-%m-%d'),
         dt.strftime('%Y-%m'), 'GET', amount, state, None)
        for i in range(count)])


def seed(tmp_path, dt=DAY, used=190):
    cfg, db_file = tmp_path/'example.toml', tmp_path/'ledger.sqlite3'
    config(cfg)
    BackupLedger(db_file, BackupLimits())
    db = sqlite3.connect(db_file)
    try:
        with db:
            for i in range(7):
                t = (dt-timedelta(days=i)).replace(hour=3, minute=30)
                ident = f'unit-secret-forbidden-{i}'
                db.execute('INSERT INTO operations VALUES(?,?,?,?,?,?,?,?)',
                           (ident, t.timestamp(), t.timestamp()+60, 'verified', None, 'unit-secret-forbidden', None, 'stub'))
                db.execute('INSERT INTO plans VALUES(?,?,?,?)', (ident, t.timestamp(), 8_000_000, 8))
                charge(db, ident, t, 7)
            for status, n in [('unknown', 3), ('error', 2), ('reserved', 1), ('done', used-55)]:
                charge(db, status, dt-timedelta(days=10), n, state=status)
    finally:
        db.close()
    return cfg, db_file


def test_december_estimate_and_failed_unknown_reserved_count(tmp_path):
    paths = seed(tmp_path)
    before = [p.read_bytes() for p in paths]
    r = assess(*paths, now=DAY.timestamp())
    assert r['status'] == 'warning' and r['code'] == 'BACKUP_BUDGET_LOW'
    assert r['verified_today'] and r['scheduled_slot_covered'] and r['remaining_runs']==8
    assert (r['monthly_remaining'], r['daily_remaining']) == (60, 43)
    assert (r['typical_requests'],r['preflight_requests']) == (7,8)
    assert (r['typical_total'],r['conservative_total']) == (56,64)
    assert (r['projected_remaining'],r['preflight_margin'],r['extra_run_margin']) == (4,3,-5)
    assert r['first_blocked_day'] is None and r['conservative_blocked_day']=='2026-12-31'
    assert r['bytes']['monthly_remaining']==7_810_000_000
    assert 'unit-secret-forbidden' not in json.dumps(r)
    assert before == [p.read_bytes() for p in paths]


@pytest.mark.parametrize('left,status', [(56, 'critical'),(57,'warning'),(64,'warning'),(65,'ok')])
def test_last_preflight_and_extra_full_run(tmp_path,left,status):
    r = assess(*seed(tmp_path, used=250-left), now=DAY.timestamp())
    assert r['status']==status
    assert r['first_blocked_day']==('2026-12-31' if left==56 else None)


def test_before_timer_shanghai_and_daily_reset(tmp_path):
    paths = seed(tmp_path, DAY-timedelta(days=1), used=80)
    pre = DAY.replace(hour=3, minute=29)
    r = assess(*paths, now=pre.timestamp())
    assert r['remaining_runs']==9 and not r['verified_today'] and r['daily_remaining']==50
    db = sqlite3.connect(paths[1])
    with db:
        charge(db, 'incomplete', pre, 43, state='unknown')
    db.close()
    r = assess(*paths, now=pre.timestamp())
    assert r['first_blocked_day']=='2026-12-23' and r['status']=='critical'


def test_nonscheduled_success_cannot_consume_future_slot(tmp_path):
    paths = seed(tmp_path, DAY-timedelta(days=1), used=80)
    pre = DAY.replace(hour=3, minute=29)
    db = sqlite3.connect(paths[1])
    with db:
        ident='other'
        db.execute('INSERT INTO operations VALUES(?,?,?,?,?,?,?,?)',
                   (ident,pre.timestamp()-60,pre.timestamp(),'verified',None,None,None,'stub'))
        db.execute('INSERT INTO plans VALUES(?,?,?,?)',(ident,pre.timestamp()-60,8_000_000,8))
        charge(db,ident, pre,7)
    db.close()
    r = assess(*paths,now=pre.timestamp())
    assert r['verified_today'] and not r['scheduled_slot_covered'] and r['remaining_runs']==9


@pytest.mark.parametrize('day', [datetime(2026,12,31,12,tzinfo=SH), datetime(2028,2,29,12,tzinfo=SH)])
def test_end_of_month_and_new_month(tmp_path,day):
    paths = seed(tmp_path,day,used=250)
    result = assess(*paths,now=day.timestamp())
    assert result['remaining_runs']==0 and result['status']=='ok'
    new = (day+timedelta(days=1)).replace(hour=0)
    r = assess(*paths, now=new.timestamp())
    assert r['month']==new.strftime('%Y-%m') and r['monthly_remaining']==250
    assert r['remaining_runs']==31 and r['daily_remaining']==50 and r['status']=='ok'


def test_transfer_budget_is_independent(tmp_path):
    paths = seed(tmp_path,used=80)
    config(paths[0], per_day=100_000_000,per_month=135_000_000)
    r=assess(*paths, now=DAY.timestamp())
    assert r['status']=='critical' and r['first_blocked_day'] is None
    assert r['bytes']['first_blocked_day']=='2026-12-31'


@pytest.mark.parametrize('active',['preparing','uploading','upload_unknown'])
def test_no_safe_or_double_charge_during_open_operation(tmp_path,active):
    paths=seed(tmp_path,DAY-timedelta(days=1),used=220)
    db=sqlite3.connect(paths[1])
    with db:
        db.execute('INSERT INTO operations VALUES(?,?,?,?,?,?,?,?)',
                   ('active',DAY.timestamp(),DAY.timestamp(),active,None,None,None,'x'))
    db.close()
    r=assess(*paths,now=DAY.timestamp())
    assert r['status']=='unknown' and r['code']=='BACKUP_BUDGET_OPERATION_OPEN'


def test_read_committed_wal_but_never_expose_uncommitted_request(tmp_path):
    paths=seed(tmp_path,used=180)
    db=sqlite3.connect(paths[1])
    try:
        with db:
            charge(db,'committed',DAY,5)
        db.execute('BEGIN IMMEDIATE')
        charge(db,'uncommitted',DAY,10)
        r=assess(*paths,now=DAY.timestamp())
        assert r['monthly_remaining']==65 and r['status']=='ok'
        db.rollback()
    finally:
        db.close()


def test_missing_plan_stale_history_and_corrupt_config_never_ok(tmp_path):
    paths=seed(tmp_path,used=100)
    assert assess(*paths,now=(DAY+timedelta(days=2)).timestamp())['status']=='unknown'
    db=sqlite3.connect(paths[1])
    with db:
        db.execute('DELETE FROM plans')
    db.close()
    assert assess(*paths,now=DAY.timestamp())['status']=='unknown'
    paths[0].write_text('missing = "unit-secret-forbidden"', encoding='utf-8')
    assert assess(*paths,now=DAY.timestamp())['status']=='unknown'


def test_missing_ledger_is_not_created_and_cli_is_redacted(tmp_path):
    cfg=tmp_path/'example.toml'
    config(cfg)
    missing=tmp_path/'unit-secret-forbidden'
    proc=subprocess.run([sys.executable,'-I','-B',str(SCRIPT),'--config',str(cfg),'--ledger',str(missing)],
                        capture_output=True,text=True,timeout=10)
    assert proc.returncode==2 and json.loads(proc.stdout)['status']=='unknown'
    assert 'unit-secret-forbidden' not in proc.stdout+proc.stderr and not missing.exists()
    cfg.write_text('[cloudbase]\nenabled=false', encoding='utf8')
    assert assess(cfg,missing)['status']=='disabled'


def test_atomic_projection_transition_and_redaction(tmp_path):
    state = tmp_path/'state'
    state.mkdir(mode=0o700)
    cfg, ledger = seed(tmp_path)
    target = state/'headroom.json'
    def generate():
        result = subprocess.run([sys.executable,'-I','-B',str(SCRIPT),'--config',str(cfg),'--ledger',str(ledger),
                                 '--state-dir',str(state)],capture_output=True,text=True,timeout=10)
        assert 'unit-secret-forbidden' not in result.stdout+result.stderr
        snapshot = json.loads(target.read_bytes())
        assert snapshot == json.loads(result.stdout)
        assert not list(state.glob('.headroom-*'))
        return result, snapshot
    cfg.write_text('[cloudbase]\nenabled=false',encoding='utf8')
    result, first = generate()
    assert first['status']=='disabled' and 'disabled' in result.stderr
    result, _ = generate()
    assert not result.stderr
    cfg.write_text('broken = x',encoding='utf8')
    result, current = generate()
    assert current['status']=='unknown' and current['as_of']>=first['as_of']
    assert result.returncode==2 and 'unknown' in result.stderr
    result, _ = generate()
    assert not result.stderr


def test_failed_replace_preserves_last_complete_sample(tmp_path,monkeypatch):
    import os
    from scripts.ops.backup_headroom import _atomic_state
    state=tmp_path/'state'
    state.mkdir(mode=0o700)
    result=assess(*seed(tmp_path),now=DAY.timestamp())
    assert _atomic_state(state, result)
    target=state/'headroom.json'
    if os.name=='posix':
        assert target.stat().st_mode&0o777==0o600
    def abort(*args,**kwargs):
        raise OSError()
    monkeypatch.setattr(os,'replace',abort)
    with pytest.raises(OSError):
        _atomic_state(state,{'status':'unknown','code':'UNAVAILABLE'})
    assert json.loads(target.read_bytes())==result
    assert not list(state.glob('.headroom-*'))


def test_no_target_creation_or_input_overwrite(tmp_path):
    state=tmp_path/'state'
    state.mkdir(mode=0o700)
    cfg=state/'headroom.json'
    config(cfg)
    before=cfg.read_bytes()
    result=subprocess.run([sys.executable,'-I','-B',str(SCRIPT),'--config',str(cfg),
                           '--ledger',str(tmp_path/'missing'),'--state-dir',str(state)],
                          capture_output=True,text=True,timeout=10)
    assert result.returncode==2
    assert json.loads(result.stdout)['code']=='BACKUP_BUDGET_STATE_UNAVAILABLE'
    assert cfg.read_bytes()==before


@pytest.mark.skipif(sys.platform=='win32',reason='POSIX state directory ownership and modes')
def test_insecure_state_dir_rejected(tmp_path):
    from scripts.ops.backup_headroom import _atomic_state
    state=tmp_path/'state'
    state.mkdir()
    state.chmod(0o777)
    with pytest.raises(ValueError):
        _atomic_state(state,{'status':'unknown','code':'TEST'})
    assert not (state/'headroom.json').exists()
    state.chmod(0o700)
    victim=tmp_path/'victim'
    victim.write_text('unchanged',encoding='utf-8')
    (state/'headroom.json').symlink_to(victim)
    with pytest.raises(ValueError):
        _atomic_state(state,{'status':'unknown','code':'TEST'})
    assert victim.read_text(encoding='utf-8')=='unchanged'
