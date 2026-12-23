"""Standalone offline X calibration for the existing 017 ledger.

The production cost gate pins four source files. Do not import this tool from
them. A plan commits to receipt bytes and the X-only snapshot, not access keys
or original HTTP bodies. The default command opens the existing DB read-only.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import uuid
from zoneinfo import ZoneInfo

if __package__ in (None, ''):
    scripts = Path(__file__).resolve().parent.parent
    if scripts.name == 'scripts' and (scripts.parent / 'services/hub/x_cost_ledger.py').is_file():
        sys.path.insert(0, str(scripts.parent))

from services.hub import x_cost_ledger as ledger
from services.hub.db import Store, encode
from services.hub.errors import HubError


FORMAT = 'x-calibration-paged-v2'
PAGE = 256
# Project all original history columns. Keep the names used by observation().
ROWS = """
SELECT a.*, r.discovery_job_id,r.method,r.host,r.path,r.params,r.raw_sha256,
       r.canonical_sha256,r.transport_mode,r.captured_at,
       u.endpoint_kind,u.max_posts,u.max_users,u.returned_posts,u.returned_users,
       u.post_unit_usd,u.user_unit_usd,u.reserved_upper_bound_usd,u.settled_upper_bound_usd,
       u.state AS resource_state,u.pricing_version,u.pricing_source,u.created_at,u.settled_at
FROM api_calls a
LEFT JOIN source_http_receipts r ON r.call_id=a.call_id
LEFT JOIN api_resource_usage u ON u.call_id=a.call_id
WHERE a.provider='x' ORDER BY a.started_at,a.call_id
"""


def pages(cursor):
    while page := cursor.fetchmany(PAGE):
        yield page


def fingerprint(db, query):
    h = hashlib.sha256()
    count = 0
    for page in pages(db.execute(query)):
        h.update(encode([tuple(row) for row in page]).encode() + b'\n')
        count += len(page)
    return {'rows': count, 'sha256': h.hexdigest()}


def bindings(db):
    # Unrelated heartbeats, model and video calls cannot invalidate a plan.
    return {
        'history': fingerprint(db, ROWS),
        'control': fingerprint(db, 'SELECT * FROM x_cost_control ORDER BY id'),
        'observations': fingerprint(db, 'SELECT * FROM x_cost_observations ORDER BY call_id'),
        'events': fingerprint(db, 'SELECT * FROM x_cost_events ORDER BY event_id'),
    }


def periods(at):
    local = datetime.fromtimestamp(at, ZoneInfo('Asia/Shanghai'))
    utc = datetime.fromtimestamp(at, timezone.utc)
    midnight = dict(hour=0, minute=0, second=0, microsecond=0)
    return {'budget_daily_shanghai': local.replace(**midnight).timestamp(),
            'budget_monthly_shanghai': local.replace(day=1, **midnight).timestamp(),
            'utc_day': utc.replace(**midnight).timestamp()}


def prior_observation(db, row):
    stored = db.execute('SELECT * FROM x_cost_observations WHERE call_id=?',
                        (row['call_id'],)).fetchone()
    if not stored:
        return None
    value = dict(stored)
    value.pop('recorded_at')
    value['resources'] = json.loads(value['resources'])
    if (value['version'] != ledger.VERSION or row['state'] != 'done' or
            value['utc_day'] != ledger.day(row['started_at']) or
            any(value[k] != row[k] for k in ('raw_sha256','canonical_sha256','started_at','finished_at')) or
            not db.execute('SELECT 1 FROM x_cost_events WHERE call_id=? AND version=? AND kind=? AND record=?',
                           (row['call_id'],ledger.VERSION,value['state'],encode(value))).fetchone()):
        ledger.fail('X_COST_LEDGER_BINDING_CHANGED')
    return value


def require_absent(root, row):
    """saved_raw also rejects changed, unreadable, linked and oversized files.

    Only true absence can stand for an archived file. Never turn a failed
    safety check into evidence for granting a discount.
    """
    owner, ident = row['discovery_job_id'], row['call_id']
    if str(uuid.UUID(owner)) != owner or str(uuid.UUID(ident)) != ident:
        ledger.fail('X_COST_RECEIPT_NOT_VERIFIED')
    path = safe(Path(root) / 'media' / owner / 'source-receipts' / (ident + '.json'))
    try:
        path.lstat()
    except FileNotFoundError:
        return
    ledger.fail('X_COST_SAVED_RECEIPT_REQUIRED')


def scan(db, root, at, ident, spool=None):
    if not ledger.installed(db):
        ledger.fail('X_COST_MIGRATION_REQUIRED')
    snap = bindings(db)
    starts = periods(at)
    totals = ledger.estimates([], [], starts)
    bucket, observations = [], []

    def flush():
        # A UTC day is the unit of resource deduplication. Never split a day at
        # a page boundary or at Shanghai midnight. Reuse the production rules.
        for label, values in ledger.estimates(bucket, observations, starts).items():
            for key, amount in values.items():
                totals[label][key] = round(totals[label][key] + amount, 9)
        bucket.clear()
        observations.clear()

    files = hashlib.sha256()
    size = checked = missing = reused = updates = seen = 0
    current_day = None
    for page in pages(db.execute(ROWS)):
        for row in page:
            day = ledger.day(row['started_at'])
            if current_day != day and current_day is not None:
                flush()
            current_day = day
            # No reply bodies retained, and no new credit for unknown calls.
            before = prior_observation(db, row)
            seen += int(before is not None)
            value = before
            if row['state'] == 'done' and row['transport_mode'] == 'default_tls' and row['raw_sha256']:
                try:
                    _, raw = ledger.saved_raw(root, row)
                except HubError as exc:
                    if exc.code != 'X_COST_SAVED_RECEIPT_REQUIRED':
                        raise
                    require_absent(root, row)
                    missing += 1
                    # Retain only an existing, event-bound observation. Never
                    # grant a new discount if local evidence was archived.
                    reused += int(before is not None and before['state'] == 'verified')
                else:
                    value = ledger.observation(row, raw)
                    files.update(encode([row['call_id'], len(raw), row['raw_sha256']]).encode() + b'\n')
                    checked += 1
                    size += len(raw)
                    del raw
                    if before is None or before['state'] == 'pending':
                        updates += 1
                        if spool is not None:
                            spool.write(encode(value).encode() + b'\n')
                    elif value != before:
                        ledger.fail('X_COST_OBSERVATION_CHANGED')
            if value is not None:
                observations.append(value)
            bucket.append({k:row[k] for k in ('call_id','state','resource_state','started_at',
                                               'finished_at','raw_sha256','canonical_sha256','cost_usd')})
    flush()
    if snap['observations']['rows'] != seen:
        ledger.fail('X_COST_LEDGER_BINDING_CHANGED')
    return dict(format=FORMAT, version=ledger.VERSION, plan_id=ident, created_at=at,
                source_files=ledger.source_hashes(), snapshot=snap, snapshot_sha256=ledger.digest(snap),
                checked_files=checked, checked_bytes=size, files_sha256=files.hexdigest(),
                unavailable_files=missing, retained_verified=reused, new_observations=updates,
                periods=totals, invoice_charge_verified=False, deduplication_soft_guarantee=True,
                history_reset=False, limits_changed=False)


def safe(path):
    if not path.is_absolute() or path.resolve() != path or any(p.is_symlink() for p in (path,*path.parents)):
        ledger.fail('X_COST_UNSAFE_PATH')
    return path


def preflight(root):
    """Read-only, no media traversal. This is not proof of a successful calibration."""
    path = safe(safe(Path(root)) / 'data/hub.sqlite3')
    now = time.time()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        count, recent = db.execute(
            "SELECT COUNT(*),COUNT(CASE WHEN started_at>=? THEN 1 END) "
            "FROM api_calls WHERE provider='x'", (now-604800,)).fetchone()
        ready = True
        try:
            ledger.assert_ready(db)
        except HubError as exc:
            if exc.code != 'X_COST_CALIBRATION_REQUIRED':
                raise
            ready = False
        return dict(state='preflight_only', calibration_ready=ready, total_x_calls=count,
                    last_seven_days=recent, legacy_rows_remaining=max(0,20000-count),
                    legacy_row_limit_exceeded=count>20000, receipt_bytes_checked=False)


def read_plan(root, *, at=None, ident=None, spool=None):
    path = safe(safe(Path(root)) / 'data/hub.sqlite3')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return scan(db, root, time.time() if at is None else at, ident or str(uuid.uuid4()), spool)


def check_time(at):
    now = time.time()
    if (type(at) not in (int,float) or not math.isfinite(at) or not 0 <= now-at <= 3600 or
            periods(now) != periods(at)):
        ledger.fail('X_COST_CALIBRATION_PLAN_EXPIRED')


def existing(db, plan):
    row = db.execute('SELECT version,record FROM x_cost_calibrations WHERE calibration_id=?',
                     (plan['plan_id'],)).fetchone()
    if not row:
        return None
    current = db.execute('SELECT calibration_id FROM x_cost_control WHERE id=1').fetchone()
    if (row['version'] != ledger.VERSION or row['record'] != encode(plan) or
            not current or current[0] != plan['plan_id']):
        ledger.fail('X_COST_CALIBRATION_PLAN_CHANGED')
    ledger.assert_ready(db)
    return {'state':'already_applied', 'calibration_id':plan['plan_id']}


def restrict_writes(code, table, column, database, trigger):
    if code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
        if trigger or table not in {'x_cost_calibrations', 'x_cost_observations', 'x_cost_control',
                                    'x_cost_events', 'events'}:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def apply(root, plan, expected):
    if ledger.digest(plan) != expected or plan.get('format') != FORMAT:
        ledger.fail('X_COST_EXACT_PLAN_SHA256_REQUIRED')
    ident = plan['plan_id']
    if str(uuid.UUID(ident)) != ident:
        ledger.fail('X_COST_PLAN_INVALID')
    check_time(plan['created_at'])
    path = safe(safe(Path(root)) / 'data/hub.sqlite3')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        if result := existing(db, plan):
            return result
    # Outside the write transaction, regenerate all evidence into a private
    # temporary stream. An operator cannot inject observations via the plan.
    with tempfile.TemporaryFile() as spool:
        fresh = read_plan(root, at=plan['created_at'], ident=ident, spool=spool)
        if ledger.digest(fresh) != expected:
            ledger.fail('X_COST_CALIBRATION_PLAN_CHANGED')
        spool.seek(0)
        store = Store(path)
        with store.transaction() as db:
            db.set_authorizer(restrict_writes)
            if bindings(db) != fresh['snapshot'] or ledger.source_hashes() != fresh['source_files']:
                ledger.fail('X_COST_CALIBRATION_PLAN_CHANGED')
            before = fresh['snapshot']['history']
            changes = sum(ledger._put(db, json.loads(line)) for line in spool)
            if changes != fresh['new_observations']:
                ledger.fail('X_COST_OBSERVATION_CHANGED')
            db.execute('INSERT INTO x_cost_calibrations VALUES(?,?,?,?)',
                       (ident,ledger.VERSION,encode(fresh),time.time()))
            db.execute('INSERT OR REPLACE INTO x_cost_control VALUES(1,?,?,?)',
                       (ledger.VERSION,ident,encode(fresh['source_files'])))
            after = fingerprint(db, ROWS)
            if after != before:
                ledger.fail('X_COST_ORIGINAL_HISTORY_CHANGED')
            guard = {'calibration_id':ident,'history_scope':'x_joined_calls_usage_receipts',
                     'history_before':before,'history_after':after}
            db.execute('INSERT INTO x_cost_events VALUES(?,NULL,?,?,?,?)',
                       (str(uuid.uuid4()),ledger.VERSION,'calibration_history_guard',encode(guard),time.time()))
            store._event(db,'budget.x_utc_calibrated',{'calibration_id':ident,'version':ledger.VERSION,
                         'snapshot_sha256':fresh['snapshot_sha256'],'invoice_charge_verified':False})
            check_time(plan['created_at'])
            ledger.assert_ready(db)
            return dict(guard, state='applied', api_history_changed=False, limits_changed=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path('/opt/lighthouse-hub'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--plan-sha256')
    args = parser.parse_args()
    if args.preflight:
        if args.apply or args.plan or args.plan_sha256 or args.output:
            parser.error('preflight takes only --root')
        print(encode(preflight(args.root)))
        return
    if args.apply:
        if os.name != 'posix' or os.getuid() != 10001:
            ledger.fail('APP_UID_REQUIRED_FOR_SQLITE_APPLY')
        if not args.plan or not args.plan_sha256 or args.output:
            parser.error('apply requires --plan and --plan-sha256 only')
        file = safe(args.plan)
        if not file.is_file() or file.stat().st_size > 65536:
            ledger.fail('X_COST_PLAN_INVALID')
        result = apply(args.root,ledger._json(file.read_bytes()),args.plan_sha256)
    else:
        if args.plan or args.plan_sha256:
            parser.error('use --plan and --plan-sha256 only with --apply')
        plan = read_plan(args.root)
        if args.output:
            out = safe(args.output)
            fd = os.open(out,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
            with os.fdopen(fd,'wb') as stream:
                stream.write(encode(plan).encode()+b'\n')
                stream.flush()
                os.fsync(stream.fileno())
        result = dict(state='plan_only',plan_sha256=ledger.digest(plan),plan=plan)
    print(encode(result))


if __name__ == '__main__':
    try:
        main()
    except HubError as exc:
        sys.exit(exc.code)
    except (OSError,sqlite3.Error,KeyError,TypeError,ValueError,AttributeError,OverflowError,RuntimeError):
        sys.exit('X_COST_CALIBRATION_INPUT_OR_STORAGE_INVALID')
