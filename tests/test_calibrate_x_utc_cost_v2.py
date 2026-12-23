"""Offline X calibration, using X's production validator but synthetic source bytes."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import subprocess
import sys
import time

import pytest

from scripts.ops import calibrate_x_utc_cost_v2 as tool
from services.hub import x_cost_ledger as cost
from services.hub.db import encode
from services.hub.errors import HubError
from test_x_cost_ledger import ledger, receipt


def synthetic_calls(store, count, at):
    with store.transaction() as db:
        db.executemany(
            "INSERT INTO api_calls(call_id,provider,started_at,cost_usd,state,units)"
            " VALUES(?,'x',?,0.005,'unknown',1)",
            ((f'synthetic-{n}', at) for n in range(count)))


@pytest.mark.parametrize('count', [19999,20000,20001])
def test_no_historical_cap_or_unknown_discount(ledger,count):
    settings,store,_,_ = ledger
    stamp=datetime(2025,12,15,0,0,1,tzinfo=timezone.utc).timestamp()
    synthetic_calls(store,count,stamp)
    # Use an explicit time so a test at Shanghai midnight is also deterministic.
    plan = tool.read_plan(settings.root,at=stamp+1)
    assert plan['snapshot']['history']['rows'] == count
    assert len(encode(plan).encode()) < 65536
    assert plan['periods']['budget_monthly_shanghai']['unverified_gross_retained_usd'] == round(count*.005,9)
    if count==20001:
        with pytest.raises(HubError,match='X_COST_CALIBRATION_SCOPE_TOO_LARGE'):
            cost.calibration_plan(settings.root,store)
        plan = tool.read_plan(settings.root)
        result = tool.apply(settings.root,plan,cost.digest(plan))
        assert result['history_before'] == result['history_after']
        with store.connect() as db:
            cost.assert_ready(db)
            assert cost.period_cost(db,0) == 100.005
    else:
        assert not store.query('SELECT * FROM x_cost_control')


def test_cross_page_dedup_and_month_boundary(ledger):
    settings,store,_,_ = ledger
    start = datetime(2025,12,31,15,59,tzinfo=timezone.utc).timestamp()
    receipt(ledger,at=start)
    synthetic_calls(store,tool.PAGE,start+2)
    receipt(ledger,at=start+180)  # Jan in Shanghai, still Dec in UTC
    receipt(ledger,at=start+28862) # a second UTC day
    at = start+30000
    p = tool.read_plan(settings.root,at=at)
    assert p['periods'] == cost.calibration_plan(settings.root,store,at=at)['periods']
    assert p['periods']['budget_monthly_shanghai']['unique_resources_estimate_usd']==.005
    assert p['periods']['utc_day']['http_attempts']==1


def test_cumulative_bytes_over_256_mib_revalidate_stream(ledger,monkeypatch):
    settings,store,_,_ = ledger
    inputs = [receipt(ledger) for _ in range(52)]
    # Reuse identical valid, padded JSON in memory. Every call still hashes
    # and parses the full 5 MiB through the unmodified production validator.
    raw = inputs[0][1].read_bytes().ljust(5*1024*1024)
    sha = hashlib.sha256(raw).hexdigest()
    with store.transaction() as db:
        db.execute('UPDATE source_http_receipts SET raw_sha256=?',(sha,))
        db.execute('DELETE FROM x_cost_observations')
    monkeypatch.setattr(cost,'saved_raw',lambda root,row:(None,raw))
    plan = tool.read_plan(settings.root)
    assert plan['checked_bytes']==260*1024*1024
    assert plan['new_observations']==52
    assert not store.query('SELECT * FROM x_cost_control')


def test_binding_and_cost_equivalence_without_history_or_budget_change(ledger):
    settings,store,b,_ = ledger
    receipt(ledger,user='901')
    receipt(ledger,user='901')
    receipt(ledger,save=False)
    unknown = b.reserve('x',reserved_cost_usd=.05,
                        x_resource_bounds={'endpoint_kind':'timeline','posts':10,'users':0})
    b.finish(unknown,'unknown','NETWORK_ERROR')
    at = time.time()
    original = cost.calibration_plan(settings.root,store,at=at)
    budget = deepcopy(b.limits)
    with store.connect() as db:
        before = cost.history_fingerprints(db)
    plan = tool.read_plan(settings.root,at=at)
    assert plan['periods']==original['periods'] and plan['unavailable_files']==1
    assert not store.query('SELECT * FROM x_cost_calibrations')
    result = tool.apply(settings.root,plan,cost.digest(plan))
    assert result['state']=='applied' and result['history_before']==result['history_after']
    assert tool.apply(settings.root,plan,cost.digest(plan))['state']=='already_applied'
    assert len(store.query("SELECT * FROM x_cost_events WHERE kind='calibration_history_guard'"))==1
    with store.connect() as db:
        assert cost.history_fingerprints(db)==before
        assert cost.period_cost(db,0)==pytest.approx(.07)
    assert b.limits==budget
    assert len(store.query("SELECT * FROM events WHERE name='budget.x_utc_calibrated'"))==1


def test_archived_verified_receipt_and_event_corruption(ledger):
    settings,store,_,_ = ledger
    cid,path = receipt(ledger)
    cost.confirm_saved_receipt(settings.root,store,cid)
    path.unlink()
    p=tool.read_plan(settings.root)
    assert p['new_observations']==0 and p['retained_verified']==1
    with store.transaction() as db:
        db.execute("UPDATE x_cost_events SET record='{}' WHERE kind='verified'")
    with pytest.raises(HubError,match='X_COST_LEDGER_BINDING_CHANGED'):
        tool.read_plan(settings.root)


@pytest.mark.parametrize('change', ['source','sha','control','file','new_call','expired'])
def test_rejects_drift_or_tampering(ledger,change):
    settings,store,_,_=ledger
    _,file=receipt(ledger)
    plan=tool.read_plan(settings.root)
    pin=cost.digest(plan)
    if change=='sha':
        pin='0'*64
    if change=='source':
        plan['source_files']['services/hub/budget.py']='0'*64
        pin=cost.digest(plan)
    if change=='control':
        with store.transaction() as db:
            db.execute("INSERT INTO x_cost_calibrations VALUES('next','test','{}',1)")
            db.execute("INSERT INTO x_cost_control VALUES(1,'test','next','{}')")
    if change=='file':
        file.write_bytes(b'{}')
    if change=='new_call':
        synthetic_calls(store,1,time.time())
    if change=='expired':
        plan['created_at']-=4000
        pin=cost.digest(plan)
    with pytest.raises(HubError):
        tool.apply(settings.root,plan,pin)
    assert not store.query("SELECT * FROM events WHERE name='budget.x_utc_calibrated'")


def test_write_between_scan_and_commit_rolls_back(ledger,monkeypatch):
    settings,store,_,_=ledger
    receipt(ledger)
    plan=tool.read_plan(settings.root)
    actual=tool.read_plan
    def interleave(*args,**kwargs):
        scanned=actual(*args,**kwargs)
        synthetic_calls(store,1,time.time())
        return scanned
    monkeypatch.setattr(tool,'read_plan',interleave)
    with pytest.raises(HubError,match='X_COST_CALIBRATION_PLAN_CHANGED'):
        tool.apply(settings.root,plan,cost.digest(plan))
    assert not store.query('SELECT * FROM x_cost_control')


def test_unexpected_history_write_fails_closed(ledger,monkeypatch):
    settings,store,_,_=ledger
    receipt(ledger)
    plan=tool.read_plan(settings.root)
    def bad_write(db, value):
        db.execute('UPDATE api_calls SET cost_usd=0')
    monkeypatch.setattr(cost,'_put',bad_write)
    with pytest.raises(sqlite3.DatabaseError):
        tool.apply(settings.root,plan,cost.digest(plan))
    assert not store.query('SELECT * FROM x_cost_control')
    assert store.query("SELECT cost_usd FROM api_calls")[0]['cost_usd']==.005


def test_cli_outputs_only_compact_plan_and_no_db_mutation(ledger):
    settings,store,_,_=ledger
    receipt(ledger)
    file=settings.root/'plan.json'
    args=[sys.executable,'-B',tool.__file__,'--root',str(settings.root),'--output',str(file)]
    proc=subprocess.run(args,capture_output=True,check=True,text=True,timeout=20)
    value=json.loads(proc.stdout)
    assert value['state']=='plan_only' and value['plan_sha256']==cost.digest(json.loads(file.read_bytes()))
    assert 'receipt_files' not in value['plan'] and 'api.x.com' not in proc.stdout
    assert not store.query('SELECT * FROM x_cost_control')
    assert subprocess.run(args,capture_output=True,timeout=20).returncode != 0


def test_preflight_metadata_only_and_active_guard(ledger,monkeypatch):
    settings,store,_,_=ledger
    receipt(ledger)
    plan=tool.read_plan(settings.root)
    tool.apply(settings.root,plan,cost.digest(plan))
    monkeypatch.setattr(cost,'saved_raw',lambda *_:pytest.fail('preflight read media'))
    result=tool.preflight(settings.root)
    assert result['state']=='preflight_only' and result['calibration_ready']
    assert result['legacy_rows_remaining']==19999 and result['last_seven_days']==1
    monkeypatch.setattr(cost,'source_hashes',lambda:{'dummy':'0'*64})
    assert not tool.preflight(settings.root)['calibration_ready']


def test_unreadable_existing_file_is_not_archive_absence(ledger):
    settings,store,_,_=ledger
    _,file=receipt(ledger)
    file.write_bytes(b'')
    with pytest.raises(HubError,match='X_COST_SAVED_RECEIPT_REQUIRED'):
        tool.read_plan(settings.root)
    assert not store.query('SELECT * FROM x_cost_control')
