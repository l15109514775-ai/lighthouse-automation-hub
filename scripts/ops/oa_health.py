#!/usr/bin/env python3
"""Read-only Shanghai poller and retention health. No SDKs, network or business state."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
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

    def add(self, clock, at, failed):
        if at > clock + 60:
            raise ValueError()
        self.sampled = max(self.sampled, clock)
        (self.failed if failed else self.succeeded).add(at)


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
        if event['event'] in ('cleanup_succeeded', 'cleanup_failed'):
            cleanup.add(clock, at, event['event'] == 'cleanup_failed')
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
    elif evidence.uncertain >= latest and evidence.uncertain:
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
    return {
        'state': state, 'sampled_at': evidence.sampled or None,
        'sample_age_seconds': age, 'period_seconds': period,
        'last_observed_at': good or None, 'last_failure_at': bad or None,
        'last_outcome': latest_outcome, 'next_expected_at': next_at,
        'failed_slots': streak, 'current_failure': state in ('failed', 'repeated_failure', 'inactive', 'overdue'),
    }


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


def documents(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError()
    lines = raw.splitlines()
    if len(lines) > MAX_EVENTS:
        raise ValueError()
    return [json.loads(line) for line in lines if line.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--journal', action='store_true', help='Read only the local subtitle poller journal')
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
        if not samples:
            raise ValueError()
        report = summarize(samples)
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
