#!/usr/bin/env python3
"""Read-only Shanghai poller and retention health. No SDKs, network or business state."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

VERSION = 'oa-health-v1'
LOCAL = timezone(timedelta(hours=8))
MAX_AGE = 900
GRACE = 900
MAX_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 2048
POLL_UNIT = 'subtitle-poller.service'
CLEANUP_ERROR = 'subtitle_cleanup_last_error.json'
CLEANUP_WARNING = 'Subtitle retention cleanup incomplete'
CLEANUP_RESULT = Path('/opt/subtitlebot/data/subtitle_cleanup_last_result.json')
CLEANUP_MAX_BYTES = 4096
CLEANUP_PHASES = {
    'cleanup_succeeded': {('ok', 'verified')},
    'cleanup_failed': {('not_started', 'not_started'), ('failed', 'not_started'), ('ok', 'failed')},
    'cleanup_incomplete': {('ok', reason) for reason in
                           ('deadline', 'batch_limit', 'unconfirmed', 'blocked', 'deferred')},
}
# The host schedules polling at xx:00:10, cleanup at 00:01 and 12:01 Beijing.
SLOTS = {'subtitle': (14400, 10), 'cleanup': (43200, 60)}


def epoch(value, zone=LOCAL):
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=zone)
        value = dt.timestamp()
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value < 1e11:
        raise ValueError()
    return int(value)


def slot(at, channel):
    period, offset = SLOTS[channel]
    shift = 8 * 3600 - offset
    return (at + shift) // period * period - shift


@dataclass
class Evidence:
    sampled: int = 0
    succeeded: set[int] = field(default_factory=set)
    failed: set[int] = field(default_factory=set)
    uncertain: int = 0
    service: tuple[int, bool] | None = None
    phases: dict[tuple[int, str], tuple[str, str]] = field(default_factory=dict)

    def add(self, clock, at, failed):
        if at > clock + 60:
            raise ValueError()
        self.sampled = max(self.sampled, clock)
        if failed is None:
            self.uncertain = max(self.uncertain, at)
        else:
            (self.failed if failed else self.succeeded).add(at)


def cleanup_phases(event):
    pair = (event['retention'], event['objects'])
    if pair not in CLEANUP_PHASES[event['event']]:
        raise ValueError()
    return pair


def observe(sample, lanes, now):
    """Accept explicit snapshots only. A log export has no implicit fresh timestamp."""
    clock = epoch(sample['clock'])
    if clock > now + 60:
        raise ValueError()
    poll, cleanup = lanes['subtitle'], lanes['cleanup']
    if 'cycles' in sample:
        poll.sampled = max(clock, poll.sampled)
        for at in sample['cycles']:
            poll.add(clock, epoch(at), False)
        if any(sample.get('events', {}).get(k, 0) for k in ('cycle_failed','fetch_failed')):
            # A count alone cannot establish order or a consecutive failure streak.
            poll.uncertain = max(poll.uncertain, clock)
    if 'service' in sample:
        if 'cycles' not in sample:
            raise ValueError()
        states = [s for s in sample['service'].splitlines() if s.startswith('ActiveState=')]
        if len(states) != 1:
            raise ValueError()
        active = states[0] == 'ActiveState=active'
        if not poll.service or clock >= poll.service[0]:
            poll.service = (clock, active)
    if 'matches' in sample:
        cleanup.sampled = max(cleanup.sampled, clock)
        # sh_service's Docker timestamps were truncated to UTC without a trailing Z.
        for at in sample['matches'].get(CLEANUP_WARNING, []):
            cleanup.add(clock, epoch(at, timezone.utc), True)
    if CLEANUP_ERROR in sample:
        stamp, _ = sample[CLEANUP_ERROR]
        cleanup.add(clock, epoch(stamp), True)
    if 'journal' in sample:
        poll.sampled = max(poll.sampled, clock)
        for item in sample['journal']:
            if item.get('_SYSTEMD_UNIT', POLL_UNIT) != POLL_UNIT:
                continue
            raw = item['MESSAGE']
            if not isinstance(raw, str) or not raw.startswith('{'):
                continue
            event = json.loads(raw)
            # The system clock is authoritative. Never echo arbitrary journal text.
            timestamp = int(item['__REALTIME_TIMESTAMP']) / 1_000_000
            observed_event(event, epoch(timestamp), clock, poll, journal=True)
    for event in sample.get('records', []):
        at = epoch(event['at'])
        tag = event['event']
        if tag in CLEANUP_PHASES:
            if 'retention' in event or 'objects' in event:
                cleanup.phases[at, tag] = cleanup_phases(event)
            cleanup.add(clock, at, None if tag == 'cleanup_incomplete' else tag == 'cleanup_failed')
        else:
            observed_event(event, at, clock, poll, journal=False)


def observed_event(event, at, clock, poll, *, journal):
    tag = event['event']
    if tag == 'cycle':
        # A successfully executed check says nothing about delivered subtitles.
        if event.get('state', 'ok') not in ('ok', 'disabled', 'daily_jobs_exhausted',
                                             'daily_seconds_exhausted', 'worker_jobs_exhausted'):
            poll.uncertain = max(poll.uncertain, at)
        poll.add(clock, at, False)
    elif tag == 'cycle_failed':
        poll.add(clock, at, True)
    elif tag == 'fetch_done':
        if type(event.get('code')) is not int:
            raise ValueError()
        if event['code'] != 0:
            poll.add(clock, at, True)
    elif not journal and tag != 'fetch_start':
        raise ValueError()


def classify(name, evidence, now):
    period, _ = SLOTS[name]
    good = max(evidence.succeeded, default=0)
    bad = max(evidence.failed, default=0)
    latest = max(good, bad)
    next_at = slot(latest, name) + period if latest else None
    # A failure after "cycle" belongs to that same period. Two log messages
    # (or two jobs) in one slot must not become two failed polling cycles.
    # A later observed recovery in a prior slot breaks the streak.
    by_slot = {}
    for failed, records in ((False, evidence.succeeded), (True, evidence.failed)):
        for at in records:
            key = slot(at, name)
            by_slot[key] = max((at, failed), by_slot.get(key, (0, False)))
    if latest:
        last_slot = slot(latest, name)
        latest_outcome = 'failed' if bad >= good else 'observed'
    else:
        latest_outcome = 'unknown'
    # In a tie a failure outranks an incomplete pass, which outranks success.
    incomplete = name == 'cleanup' and evidence.uncertain >= good and evidence.uncertain > bad
    if incomplete:
        latest_outcome = 'incomplete'
    streak = 0
    if bad and bad >= good:
        while by_slot.get(last_slot - period * streak, (0, False))[1]:
            streak += 1

    age = max(0, now - evidence.sampled) if evidence.sampled else None
    if age is None:
        state = 'no_sample'
    elif age > MAX_AGE:
        state = 'sample_stale'
    elif evidence.service and now-evidence.service[0] <= MAX_AGE and not evidence.service[1]:
        state = 'inactive'
    elif incomplete or (name == 'subtitle' and evidence.uncertain >= latest and evidence.uncertain):
        state = 'unverified'
    elif not latest:
        state = 'no_evidence'
    elif now > next_at + GRACE:
        # An old cleanup error file is not evidence of a new failure. A poller,
        # in contrast, is expected to emit a record on every scheduled cycle.
        state = 'overdue' if name == 'subtitle' else 'unverified'
    elif streak:
        state = 'repeated_failure' if streak >= 2 else 'failed'
    else:
        state = 'sleeping' if now < next_at else 'due'
    result = {
        'state': state, 'sampled_at': evidence.sampled or None,
        'sample_age_seconds': age, 'period_seconds': period,
        'last_observed_at': good or None, 'last_failure_at': bad or None,
        'last_outcome': latest_outcome, 'next_expected_at': next_at,
        'failed_slots': streak, 'current_failure': state in ('failed', 'repeated_failure', 'inactive', 'overdue'),
    }
    if name == 'cleanup' and evidence.phases:
        at = max(latest, evidence.uncertain)
        tag = 'cleanup_succeeded' if latest_outcome == 'observed' else 'cleanup_' + latest_outcome
        phases = evidence.phases.get((at, tag))
        if phases:
            result['last_pass'] = {'at': at, 'retention': phases[0], 'objects': phases[1]}
    return result


def summarize(samples, *, now=None):
    now = epoch(time.time() if now is None else now)
    lanes = {name: Evidence() for name in SLOTS}
    for sample in samples:
        observe(sample, lanes, now)
    checks = {k: classify(k, v, now) for k,v in lanes.items()}
    problems = [k for k,v in checks.items() if v['current_failure']]
    missing = [k for k,v in checks.items() if not v['current_failure'] and v['state'] not in ('sleeping','due')]
    return {
        'version': VERSION, 'as_of': now, 'read_only': True,
        'status': 'attention' if problems else 'unknown' if missing else 'ok',
        'failures': problems, 'incomplete': missing, 'checks': checks,
    }


def journal():
    args = ['/usr/bin/journalctl', '--no-pager', '-u', POLL_UNIT, '--since', '48 hours ago',
            '-o', 'json', '--output-fields=MESSAGE,_SYSTEMD_UNIT', '-n', '300',
            '--grep', r'^\{.*"event":\s*"(cycle|cycle_failed|fetch_done)"']
    result = subprocess.run(args, cwd='/', check=True, timeout=8, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={'PATH':'/usr/bin:/bin','LC_ALL':'C'})
    return {'clock': time.time(), 'journal': documents(result.stdout)}


def read_cleanup_result(path):
    """Only the live plugin's small, atomically replaced, root-owned marker."""
    if os.name != 'posix' or not path.is_absolute() or '..' in path.parts:
        raise ValueError()
    try:
        for directory in reversed(path.parents):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError()
        initial = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(initial.st_mode) or initial.st_uid != 0 or initial.st_nlink != 1
            or stat.S_IMODE(initial.st_mode) not in (0o400, 0o600)
            or not 0 < initial.st_size <= CLEANUP_MAX_BYTES):
        raise ValueError()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
        before = os.fstat(src.fileno())
        if not os.path.samestat(initial, before) or initial.st_ctime_ns != before.st_ctime_ns:
            raise ValueError()
        raw = src.read(CLEANUP_MAX_BYTES + 1)
        after = os.fstat(src.fileno())
    if (len(raw) != initial.st_size or before.st_ctime_ns != after.st_ctime_ns
            or not os.path.samestat(after, path.lstat())):
        raise ValueError()
    return raw, int(initial.st_mtime)


def cleanup_sample(path):
    value = read_cleanup_result(path)
    if value is None:
        return None
    raw, mtime = value

    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError()
        return obj

    doc = json.loads(raw, object_pairs_hook=unique)
    if (not isinstance(doc, dict) or set(doc) != {'clock', 'records'}
            or not isinstance(doc['records'], list) or len(doc['records']) != 1):
        raise ValueError()
    event = doc['records'][0]
    if not isinstance(event, dict) or set(event) != {'at', 'event', 'objects', 'retention'}:
        raise ValueError()
    cleanup_phases(event)
    now = int(time.time())
    if (type(event['at']) is not int or type(doc['clock']) is not int
            or doc['clock'] != event['at'] or not 0 < event['at'] <= now
            or abs(mtime - event['at']) > 60):
        raise ValueError()
    # Reading this live marker samples the lane now. The event itself never moves.
    return {'clock': now, 'records': [event]}


def documents(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError()
    lines = raw.splitlines()
    if len(lines) > MAX_EVENTS:
        raise ValueError()
    return [json.loads(line) for line in lines if line.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--journal', action='store_true', help='Read the local poller journal and cleanup result')
    parser.add_argument('--cleanup-result', type=Path, help='Read an absolute path to a protected live cleanup result')
    parser.add_argument('--stdin', action='store_true', help='Read timestamped JSON snapshots, one per line')
    args = parser.parse_args(argv)
    try:
        samples = documents(sys.stdin.buffer.read(MAX_BYTES+1)) if args.stdin else []
        journal_failed = False
        if args.journal:
            try:
                samples.append(journal())
            except (OSError, ValueError, subprocess.SubprocessError):
                journal_failed = True
        cleanup_unavailable = False
        if args.journal or args.cleanup_result is not None:
            try:
                sample = cleanup_sample(args.cleanup_result or CLEANUP_RESULT)
                if sample is not None:
                    samples.append(sample)
            except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
                cleanup_unavailable = True
        if not samples:
            raise ValueError()
        report = summarize(samples)
        if cleanup_unavailable and 'cleanup' not in report['failures']:
            report['checks']['cleanup']['state'] = 'unverified'
            if 'cleanup' not in report['incomplete']:
                report['incomplete'].append('cleanup')
            if report['status'] == 'ok':
                report['status'] = 'unknown'
        if journal_failed:
            report['code'] = 'OA_JOURNAL_UNAVAILABLE'
            if report['status'] == 'ok':
                report['status'] = 'unknown'
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, OSError, subprocess.SubprocessError):
        # No exception messages, file names, provider responses or upstream keys.
        report = {'version':VERSION, 'status':'unknown','code':'OA_SAMPLE_UNAVAILABLE',
                  'read_only':True,'as_of':int(time.time())}
    print(json.dumps(report, separators=(',', ':'), allow_nan=False))
    return {'ok':0, 'attention':1, 'unknown':2}[report['status']]


if __name__ == '__main__':
    sys.exit(main())
