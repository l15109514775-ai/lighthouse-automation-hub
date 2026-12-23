"""Read-only CloudBase budget projection for the daily 03:30 Shanghai backup.

This is advisory. The runner still owns all admission, reservation and recovery.
No credential, object name, task identifier or provider response is projected.
"""
from __future__ import annotations

import argparse
import calendar
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from statistics import median_high
import time
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SAMPLE_SIZE = 7
ZONE = 'Asia/Shanghai'
LIMIT_KEYS = ('daily_requests', 'monthly_requests', 'daily_network_bytes', 'monthly_network_bytes')


def _file(name):
    path = Path(name).absolute()
    if not path.is_file() or path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise ValueError()
    return path


def _window(today, covered, daily, monthly, used_day, used_month, typical, preflight):
    # Even if the run will only spend seven calls, eight must still be available
    # at the last preflight. Today's charges do not reduce tomorrow's daily cap.
    count = calendar.monthrange(today.year, today.month)[1] - today.day + int(not covered)
    day_left, month_left = daily - used_day, monthly - used_month
    first = today + timedelta(days=int(covered))

    def blocked(spend):
        for offset in range(count):
            day = first + timedelta(days=offset)
            if min(day_left if day == today else daily, month_left - offset * spend) < preflight:
                return day.isoformat()
        return None

    minimum = (count - 1) * typical + preflight if count else 0
    return {
        'daily_remaining': day_left,
        'monthly_remaining': month_left,
        'typical_total': count * typical,
        'conservative_total': count * preflight,
        'projected_remaining': month_left - count * typical,
        'preflight_margin': month_left - minimum,
        'extra_run_margin': month_left - minimum - preflight,
        'first_blocked_day': blocked(typical),
        'conservative_blocked_day': blocked(preflight),
    }


def _snapshot(path, today, start):
    # A single consistent read transaction. immutable=1 would ignore live WAL.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        # Match BackupLedger.reserve: all requests count regardless of outcome.
        used = db.execute("""
            SELECT COUNT(*), COALESCE(SUM(reserved_bytes),0),
                   COUNT(CASE WHEN day=? THEN 1 END),
                   COALESCE(SUM(CASE WHEN day=? THEN reserved_bytes END),0),
                   COUNT(CASE WHEN typeof(reserved_bytes)!='integer' OR reserved_bytes<0
                                     OR substr(day,1,7)!=month THEN 1 END)
              FROM requests WHERE month=? OR day=?
        """, (today, today, today[:7], today)).fetchone()
        active = db.execute("""
            SELECT COUNT(*) FROM operations
             WHERE state IN ('uploading','preparing','upload_unknown')
        """).fetchone()[0]
        samples = db.execute("""
            WITH recent AS (
                SELECT operation_id,created_at,updated_at FROM operations
                 WHERE state='verified' ORDER BY created_at DESC LIMIT ?
            )
            SELECT s.created_at,s.updated_at,p.maximum_requests,p.maximum_network_bytes,
                   COUNT(r.operation_id),SUM(r.reserved_bytes)
              FROM recent s LEFT JOIN plans p ON p.operation_id=s.operation_id
              LEFT JOIN requests r ON r.operation_id=s.operation_id
             GROUP BY s.operation_id ORDER BY s.created_at DESC
        """, (SAMPLE_SIZE,)).fetchall()
        latest_plan = db.execute("""
            SELECT maximum_requests,maximum_network_bytes
              FROM plans ORDER BY created_at DESC LIMIT 1
        """).fetchone()
        slots = db.execute("""
            SELECT COUNT(*) FROM operations WHERE state='verified' AND created_at>=?
        """, (start,)).fetchone()[0]
    return used, active, samples, latest_plan, bool(slots)


def _evaluate(limits, path, now):
    for key in LIMIT_KEYS:
        if type(limits[key]) is not int or limits[key] < 1:
            raise ValueError()
    if (limits['daily_requests'] > limits['monthly_requests'] or
            limits['daily_network_bytes'] > limits['monthly_network_bytes']):
        raise ValueError()

    local = datetime.fromtimestamp(now, ZoneInfo(ZONE))
    day = local.date()
    scheduled = local.replace(hour=3, minute=30, second=0, microsecond=0)
    used, active, samples, latest, covered = _snapshot(path, day.isoformat(), scheduled.timestamp())
    if not samples or not latest or used[4]:
        raise ValueError()
    if any(type(v) is not int or v <= 0 for v in latest):
        raise ValueError()
    for start, end, max_calls, max_bytes, calls, size in samples:
        if (not 0 < start <= end <= now or
                any(type(v) is not int or v <= 0 for v in (max_calls, max_bytes, calls, size))
                or calls > max_calls or size > max_bytes):
            raise ValueError()

    runs = calendar.monthrange(day.year, day.month)[1] - day.day + int(not covered)
    window = {}
    for name, index, period, today in [('requests', 2, used[0], used[2]),
                                       ('network_bytes', 3, used[1], used[3])]:
        peak = max(latest[index - 2], *(row[index] for row in samples))
        usual = median_high(row[index + 2] for row in samples)
        result = _window(day, covered, limits['daily_'+name], limits['monthly_'+name],
                         today, period, usual, peak)
        unit = 'requests' if name == 'requests' else 'bytes'
        result['typical_' + unit] = usual
        result['preflight_' + unit] = peak
        window[name] = result

    status, code = 'ok', 'BACKUP_BUDGET_OK'
    # A running job may already have reserved part of its budget. Do not
    # raise a fresh shortfall for a second, hypothetical run in that slot.
    if active:
        status, code = 'unknown', 'BACKUP_BUDGET_OPERATION_OPEN'
    elif any(w['first_blocked_day'] or min(w['daily_remaining'], w['monthly_remaining']) < 0
             for w in window.values()):
        status, code = 'critical', 'BACKUP_BUDGET_SHORTFALL'
    elif runs and any(w['conservative_blocked_day'] or w['extra_run_margin'] < 0
                      for w in window.values()):
        status, code = 'warning', 'BACKUP_BUDGET_LOW'
    elif (len(samples) < 3 or samples[0][0] < (scheduled - timedelta(days=1)).timestamp() or
          (not covered and local >= scheduled + timedelta(minutes=75))):
        status, code = 'unknown', 'BACKUP_BUDGET_HISTORY_INSUFFICIENT'

    return {
        'status': status, 'code': code, 'as_of': int(now), 'month': day.strftime('%Y-%m'),
        'samples': len(samples), 'operation_open': bool(active),
        'verified_today': samples[0][0] >= local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
        'scheduled_slot_covered': covered, 'remaining_runs': runs,
        **window['requests'], 'bytes': window['network_bytes'],
    }


def assess(config_path, ledger_path, *, now=None):
    """Return a non-sensitive advisory projection, or an explicit unknown state."""
    try:
        path = _file(config_path)
        if path.stat().st_size > 1_048_576:
            raise ValueError()
        with path.open('rb') as f:
            config = tomllib.load(f)
        enabled = config['cloudbase']['enabled']
        if enabled is False:
            return {'status': 'disabled', 'code': 'BACKUP_BUDGET_DISABLED'}
        if enabled is not True:
            raise ValueError()
        return _evaluate(config['limits'], _file(ledger_path), time.time() if now is None else now)
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError,
            ZoneInfoNotFoundError):
        return {'status': 'unknown', 'code': 'BACKUP_BUDGET_INPUT_UNAVAILABLE'}


def _atomic_state(directory, report):
    """Publish a complete sample only to a private, pre-provisioned state dir."""
    import os
    import stat
    import tempfile

    directory = directory.absolute()
    meta = directory.lstat()
    if not stat.S_ISDIR(meta.st_mode) or any(p.is_symlink() for p in directory.parents):
        raise ValueError()
    if os.name == 'posix' and (meta.st_uid != os.geteuid() or stat.S_IMODE(meta.st_mode) not in (0o700, 0o750)):
        raise ValueError()
    target = directory / 'headroom.json'
    old = {}
    if target.is_symlink():
        raise ValueError()
    if target.exists():
        meta = target.lstat()
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or
                (os.name == 'posix' and meta.st_uid != os.geteuid())):
            raise ValueError()
        if meta.st_size <= 16_384:
            try:
                prior = json.loads(target.read_bytes())
                if isinstance(prior, dict):
                    old = prior
            except (ValueError, RecursionError):
                pass  # Replace a corrupt sample and log the new status.
    fd, temp = tempfile.mkstemp(prefix='.headroom-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(report, stream, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
        if os.name == 'posix':
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        Path(temp).unlink(missing_ok=True)
    return (old.get('status'),old.get('code')) != (report['status'],report['code'])


def main():
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--ledger', type=Path, required=True)
    parser.add_argument('--state-dir', type=Path)
    args = parser.parse_args()
    result = assess(args.config, args.ledger)
    if args.state_dir is not None:
        result.setdefault('as_of', int(time.time()))
        try:
            if any((args.state_dir / 'headroom.json').absolute() == p.absolute()
                   for p in (args.ledger, args.config)):
                raise ValueError()
            changed = _atomic_state(args.state_dir, result)
        except (OSError, ValueError):
            result = {'status': 'unknown', 'code': 'BACKUP_BUDGET_STATE_UNAVAILABLE',
                      'as_of': int(time.time())}
            changed = True
        if changed:
            print('backup_headroom', result['status'], result['code'], file=sys.stderr)
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(',', ':')))
    return 2 if result['status'] == 'unknown' else 0


if __name__ == '__main__':
    raise SystemExit(main())
