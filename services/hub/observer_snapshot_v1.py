"""Credential-free, read-only operational projection for a separate MCP observer.

Uses the live SQLite WAL snapshot, never app initialization or provider clients.
Only the explicitly named output is written; no original job/file is modified.
"""
import argparse
from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import time
import uuid

VERSION = 'lighthouse-observer-snapshot-v1'
MAX_JOBS, MAX_REPLAYS, MAX_JSON = 250, 50, 2_097_152
FIELDS = ('job_id,source_platform,source_id,job_type,queue,state,stage,attempts,'
          'error_code,created_at,updated_at,external_publish_id,policy_version')
BAD_STATES = {'failed', 'awaiting_review', 'auth_expired', 'publish_unknown'}
# Source identity reconciliation is a normal wait for a paused/late-finalized
# replay: YouTube rewrites duration/definition after the plan snapshot. It must
# not be projected as a failure; it is surfaced separately as waiting.
NORMAL_WAIT_ERRORS = {'REPLAY_FIFO_SOURCE_IDENTITY_CHANGED'}


def is_normal_wait(row):
    return (row.get('state') == 'awaiting_review' and
            row.get('error_code') in NORMAL_WAIT_ERRORS and
            (row.get('queue') == 'video' or str(row.get('job_type', '')).startswith('youtube_replay_')))
BEATS = ('scheduler', 'worker:tweet', 'worker:video', 'worker:system')
WAIT_COLUMNS = {
    'replay_fifo_capacity_v4': {'candidate_id','state','required_free_bytes','next_check','deadline','polls'},
    'replay_fifo_resource_holds_v4': {'job_id','candidate_id','state','required_free_bytes','next_check','deadline','polls'},
    'youtube_readiness_waits_v4': {'parent_job_id','state','next_check','deadline','observations','active_child_id','record'},
    'youtube_acquisition_access': {'singleton','paused','error_code','not_before'},
}
PERIODIC = {'x_discovery', 'youtube_discovery', 'youtube_feed', 'youtube_live_monitor',
            'maintenance', 'backup', 'cleanup', 'bilibili_token_check', 'tweet_machine_reconcile',
            'tweet_web_reconcile', 'bilibili_reconcile'}
TRANSLATION_SOURCE = re.compile(
    r'^(?P<parent>[a-f0-9-]{36}):(?P<role>[A-Za-z0-9_.-]{1,64})(?P<edition>:v(?:[89]|1[01](?=:revision-1$)))?(?::revision-(?P<index>[1-9][0-9]{0,3}))?$')
CN = timezone(timedelta(hours=8), 'Asia/Shanghai')


def number(value, minimum=0):
    return type(value) in (int, float) and math.isfinite(value) and value >= minimum


def token(value, maximum=160):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,' + str(maximum) + '}', value) else None


def safe_path(path):
    path = Path(path).absolute()
    if path.resolve() != path or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('OBSERVER_UNSAFE_PATH')
    return path


def read_json(path, maximum=MAX_JSON, *, root_owned=False):
    path = safe_path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= maximum or
                root_owned and os.name == 'posix' and (info.st_uid != 0 or info.st_mode & 0o022)):
            raise ValueError('OBSERVER_INVALID_DOCUMENT')
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError('OBSERVER_DOCUMENT_TOO_LARGE')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('OBSERVER_DOCUMENT_NOT_OBJECT')
    return value


@contextmanager
def readonly_database(path):
    path = safe_path(path)
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db
    finally:
        db.close()


def source_url(platform, ident):
    if platform == 'youtube' and re.fullmatch(r'[A-Za-z0-9_-]{11}', ident or ''):
        return 'https://www.youtube.com/watch?v=' + ident
    if platform in ('x', 'machine_web') and re.fullmatch(r'[0-9]{5,25}', ident or ''):
        return 'https://x.com/i/status/' + ident
    return None


def public_url(row):
    if row['platform'] != 'bilibili' or row['state'] != 'completed':
        return None
    ident = row['external_id'] or ''
    expected = (['https://www.bilibili.com/video/' + ident, 'https://www.bilibili.com/video/' + ident + '/']
                if re.fullmatch(r'BV[A-Za-z0-9]{10}', ident) else
                ['https://t.bilibili.com/' + ident, 'https://www.bilibili.com/opus/' + ident]
                if re.fullmatch(r'[0-9]{5,25}', ident) else [])
    return row['external_url'] if row['external_url'] in expected else None


def translation_resolution(db, row, parent_publications):
    """Bind a failed base translation node to its single revision and parent publication.

    The V5 machine policy admits at most one revision-1 retranslation. Only an
    exact source-id pattern qualifies; a revision completed together with a
    completed parent and a completed publication makes the base node history.
    Nothing here changes database rows or claims anything not recorded.
    """
    if row['job_type'] != 'machine_translation_node' or row['queue'] != 'tweet':
        return None
    match = TRANSLATION_SOURCE.fullmatch(row['source_id'] or '')
    if not match or match.group('index') is not None:
        return None
    parent, role = match.group('parent'), match.group('role')
    revisions = db.execute(
        """SELECT job_id,state,stage,attempts,error_code,updated_at FROM jobs
           WHERE source_platform='machine_model' AND source_id=? AND job_type='machine_translation_node'
           AND queue='tweet' LIMIT 2""",
        (parent + ':' + role + (match.group('edition') or '') + ':revision-1',)).fetchall()
    if len(revisions) != 1:
        return None
    revision = revisions[0]
    if (str(uuid.UUID(revision['job_id'])) != revision['job_id'] or
            str(uuid.UUID(parent)) != parent or not number(revision['updated_at'])):
        return None
    superseded = revision['state'] == 'completed'
    parent_row = db.execute('SELECT state,stage FROM jobs WHERE job_id=?', (parent,)).fetchone()
    parent_state = parent_row['state'] if parent_row else None
    published = parent_publications.get(parent)
    complete = bool(superseded and parent_state == 'completed' and published)
    return {'kind': 'superseded_by_revision',
            'revision_job_id': revision['job_id'],
            'revision_state': revision['state'],
            'revision_stage': revision['stage'],
            'revision_error_code': revision['error_code'],
            'revision_updated_at': revision['updated_at'],
            'parent_job_id': parent,
            'parent_state': parent_state,
            'published_url': published if complete else None,
            'supersession_complete': complete}


def progress(root, db, job, now):
    value = {'phase': token(job['stage']) or 'unknown', 'downloaded_bytes': None,
             'total_bytes': None, 'percent': None, 'observed_at': None, 'fresh': False,
             'format_id': None, 'percent_scope': None, 'reason': 'no_measured_progress'}
    if not job['is_current'] or job['is_historical']:
        value['reason'] = 'historical_job'; return value
    if job['job_type'] != 'youtube_replay_download_v4' or job['state'] != 'processing':
        return value  # Upload stages have no measured native percentage.
    try:
        ident = str(uuid.UUID(job['job_id']))
        if ident != job['job_id']: raise ValueError()
        row = db.execute('SELECT substr(result,1,?) result FROM jobs WHERE job_id=?', (MAX_JSON + 1, ident)).fetchone()
        if len(row['result'].encode()) > MAX_JSON: raise ValueError()
        state = json.loads(row['result'])['youtube_download_v4']
        binding = state['binding']
        if (state['state'] != 'acquiring' or binding['job_id'] != ident or
                binding['video_id'] != job['source_id']): raise ValueError()
        data = read_json(root / 'media' / ident / 'youtube-whole-v4/progress.json')
        if data.get('version') != 'youtube-whole-replay-download-v4' or data.get('source_plan') != binding['source_plan']:
            raise ValueError()
        at = data.get('checked_at')
        # The file can advance after the SQLite snapshot opened. Use its
        # read time without advancing the age of the database observation.
        if now is None:
            now = time.time()
        if not number(at) or not 0 <= now - at <= 120:
            value['reason'] = 'stale_progress'; return value
        selected = [f for f in binding['source_plan']['selected_formats'] if f['format_id'] == data.get('format_id')]
        done, total = data.get('downloaded_bytes'), data.get('total_bytes')
        if (len(selected) != 1 or type(done) is not int or type(total) is not int or not 0 <= done <= total or
                not 0 < total <= 2**53 or total != selected[0]['filesize'] or data.get('status') not in ('downloading', 'finished')):
            raise ValueError()
        if not token(data['format_id'], 24): raise ValueError()
        value.update(phase='download', format_id=data['format_id'], percent_scope='current_track',
                     downloaded_bytes=done, total_bytes=total,
                     percent=round(done * 100 / total, 2), observed_at=at, fresh=True, reason=None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        value['reason'] = 'progress_unavailable_or_mismatched'
    return value


HISTORY_RESOLUTION = Path(__file__).with_name('history-resolution-v1.json')
HISTORY_ABSENT = 'CLOUDBASE_BACKUP_INTERRUPTED_PUT_CONFIRMED_ABSENT'


def _history_replaced(path, body, now):
    """Narrow exception for a locally attested, reconciled historical PUT.

    The status feed is bounded. Also check a consistent read-only ledger view
    so another failure or a pending write cannot disappear behind this one.
    No path or operation identifier is included in the public projection.
    """
    try:
        proof=read_json(HISTORY_RESOLUTION,4096,root_owned=True)
        failed=proof['interrupted']; replacement=proof['replacement']
        old=failed['operation_id']; new=replacement['operation_id']
        good=body['latest_verified']; bad=body['last_error']
        daily=good['operation_id']; at=good['updated_at']
        binding=failed['binding']
        if (proof['version']!='observer-history-resolution-v1' or proof['daily_operation_id']!=daily
                or bad['operation_id']!=old or bad['error_code']!=HISTORY_ABSENT
                or len({old,new,daily})!=3 or failed['signed_head_status']!=404
                or any(str(uuid.UUID(v))!=v for v in (old,new,daily,binding['source_operation_id'],failed['head_request_id']))
                or not re.fullmatch('[0-9a-f]{64}',binding['archive_sha256'])
                or type(binding['archive_bytes']) is not int or binding['archive_bytes']<=0
                or binding!=replacement['binding'] or replacement['restored'] is not True
                or not re.fullmatch('[0-9a-f]{64}',proof['policy_sha256'])):
            return False

        def clear(rows):
            return (len({r['operation_id'] for r in rows})==len(rows) and
                    all(r['state'] not in ('upload_unknown','unknown','preparing','uploading')
                        and number(r['updated_at']) and r['updated_at']<=now
                        and (r['operation_id'] in (old,new,daily) or r['updated_at']<at
                             or (r['state']=='history_verified' and r['error_code'] is None)) for r in rows))

        visible=body['operations']
        if not isinstance(visible,list) or not 2<=len(visible)<=20 or not clear(visible):
            return False
        observed={r['operation_id']:r for r in visible}
        with readonly_database(Path(path).parent/'ledger.sqlite3') as db:
            rows=db.execute("""SELECT operation_id,created_at,updated_at,state,error_code,policy_sha256,receipt
                FROM operations WHERE updated_at>=? OR state IN ('upload_unknown','unknown','preparing','uploading')
                LIMIT 129""",(at,)).fetchall()
            if len(rows)>128 or not clear(rows):
                return False
            index={r['operation_id']:r for r in rows}
            a,b,d=index[old],index[new],index[daily]
            if (d['state']!='verified' or d['updated_at']!=at or d['error_code'] is not None
                    or a['state']!='resolved_remote_absent' or a['error_code']!=HISTORY_ABSENT
                    or a['updated_at']!=bad['updated_at'] or a['updated_at']!=failed['updated_at']
                    or b['state']!='history_verified' or b['error_code'] is not None
                    or b['updated_at']!=replacement['updated_at']
                    or not at<a['created_at']<=a['updated_at']<b['created_at']<=b['updated_at']<=now
                    or any(r['policy_sha256']!=proof['policy_sha256']
                           or any(observed[r['operation_id']][k]!=r[k] for k in r.keys()) for r in (a,b))):
                return False

            def calls(op):
                return db.execute("""SELECT request_id,method,state,error_code,reserved_bytes FROM requests
                    WHERE operation_id=? ORDER BY created_at,rowid LIMIT 9""",(op,)).fetchall()

            first,second=calls(old),calls(new)
            budget=binding['archive_bytes']+300000
            if ([(r['method'],r['state']) for r in first]!=[('GET','done')]*3+[('PUT','unknown'),('HEAD','done')]
                    or first[3]['reserved_bytes']!=budget or first[3]['error_code']!='CLOUDBASE_BACKUP_UPLOAD_UNKNOWN'
                    or first[4]['request_id']!=failed['head_request_id']
                    or first[4]['error_code']!='CLOUDBASE_BACKUP_REMOTE_NOT_FOUND'
                    or [r['method'] for r in second]!=['GET','GET','GET','PUT','GET','PUT','GET']
                    or any(r['state']!='done' or r['error_code'] is not None for r in second)
                    or second[3]['reserved_bytes']!=budget or second[4]['reserved_bytes']!=budget):
                return False

        receipt=Path(b['receipt'])
        if receipt.parent!=Path(path).parent.parent.parent/'backups/cloudbase-receipts':
            return False
        saved=read_json(receipt,65536)
        return (saved['remote_verified'] is True and saved['sha256']==binding['archive_sha256']
                and saved['bytes']==binding['archive_bytes']
                and saved['archive_readback']=={'method':'full_remote_get','sha256':saved['sha256'],'bytes':saved['bytes']}
                and saved['manifest_readback']['method']=='full_remote_get'
                and saved['manifest_readback']['sha256']==saved['manifest_sha256']==replacement['manifest_sha256']
                and re.fullmatch('[0-9a-f]{64}',saved['manifest_sha256']) is not None)
    except (OSError,ValueError,TypeError,AttributeError,KeyError,IndexError,OverflowError,RecursionError,sqlite3.Error):
        return False


def backup_headroom(path, now):
    # The summary is advisory. Never project arbitrary data from the worker.
    unknown = {'status': 'unknown', 'code': 'BACKUP_BUDGET_INPUT_UNAVAILABLE'}
    try:
        doc = read_json(path, 16384)
        at = doc['as_of']
        if type(at) is not int or not 0 <= now - at <= 900:
            return {'status': 'unknown', 'code': 'BACKUP_BUDGET_STALE'}
        flags = {'ok':'BACKUP_BUDGET_OK', 'warning':'BACKUP_BUDGET_LOW',
                 'critical':'BACKUP_BUDGET_SHORTFALL', 'disabled':'BACKUP_BUDGET_DISABLED'}
        if doc.get('operation_open') is True:
            return {'status':'unknown', 'code':'BACKUP_BUDGET_OPERATION_OPEN', 'as_of':at}
        if doc['status'] not in flags or doc['code'] != flags[doc['status']]:
            return unknown
        result = {'status': doc['status'], 'code': doc['code'], 'as_of': at}
        if result['status']=='disabled':
            return result
        if doc['month'] != datetime.fromtimestamp(now, CN).strftime('%Y-%m'):
            return unknown
        for key in ('remaining_runs','daily_remaining','monthly_remaining','typical_requests',
                    'preflight_requests','projected_remaining','preflight_margin','extra_run_margin'):
            val=doc[key]
            if type(val) is not int or abs(val)>10**12:
                return unknown
            result[key]=val
        if not 0 <= result['remaining_runs'] <= 31:
            return unknown
        for key in ('monthly_remaining','projected_remaining','preflight_margin','extra_run_margin'):
            val=doc['bytes'][key]
            if type(val) is not int or abs(val)>10**16:
                return unknown
            result['bytes_'+key]=val
        for key in ('first_blocked_day','conservative_blocked_day'):
            dates = [v for v in (doc[key],doc['bytes'][key]) if v is not None]
            if any(datetime.strptime(v,'%Y-%m-%d').date().isoformat()!=v or v[:7]!=doc['month'] for v in dates):
                return unknown
            result[key]=min(dates,default=None)
        return result
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return unknown


OA_HEALTH_PATH = Path('/var/lib/lighthouse-oa-health/shanghai.json')
OA_STATES = ('sleeping','due','failed','repeated_failure','overdue','inactive',
             'no_sample','no_evidence','sample_stale','unverified')


def _oa_unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError()
    return result


def _oa_document(path):
    # Only a protected local handoff is supported. No capability to choose a
    # location through MCP, to read a journal, or to query the Shanghai host.
    try:
        initial = path.lstat()
    except FileNotFoundError:
        return None
    if os.name != 'posix' or not path.is_absolute():
        raise ValueError()
    for directory in path.parents:
        d = directory.lstat()
        if not stat.S_ISDIR(d.st_mode) or d.st_uid != 0 or d.st_mode & 0o022:
            raise ValueError()
    if (not stat.S_ISREG(initial.st_mode) or initial.st_uid != 0 or initial.st_nlink != 1
            or stat.S_IMODE(initial.st_mode) not in (0o400, 0o440, 0o600, 0o640)
            or not 0 < initial.st_size <= 16384):
        raise ValueError()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as src:
        before = os.fstat(src.fileno())
        if not os.path.samestat(initial, before) or initial.st_ctime_ns != before.st_ctime_ns:
            raise ValueError()
        raw = src.read(16385)
        after = os.fstat(src.fileno())
    if (len(raw) != initial.st_size or before.st_ctime_ns != after.st_ctime_ns or
            not os.path.samestat(after, path.lstat())):
        raise ValueError()

    return json.loads(raw, object_pairs_hook=_oa_unique)


def _oa_event_history(doc, at):
    """A last event can outlive the live sample. It is never a new observation."""
    if doc.get('transport') != 'oa-event-v1' or not isinstance(doc.get('checks'), dict):
        return {}
    history = {}
    for name, period, offset in (('subtitle', 14400, 10), ('cleanup', 43200, 60)):
        item = doc['checks'].get(name)
        if (not isinstance(item, dict) or type(item.get('period_seconds')) is not int
                or item.get('state') not in OA_STATES or type(item.get('failed_slots')) is not int
                or not 0 <= item['failed_slots'] <= 2048
                or item['period_seconds'] != period or 'last_observed_at' not in item
                or 'last_failure_at' not in item):
            continue
        sampled = item.get('sampled_at')
        positive, negative = item['last_observed_at'], item['last_failure_at']
        if (type(sampled) is not int or not 0 < sampled <= at
                or any(type(t) is not int or not 0 < t <= sampled for t in (positive, negative) if t is not None)):
            continue
        good, bad = positive or 0, negative or 0
        latest = max(good, bad)
        lane = {'sampled_at':sampled, 'last_observed_at':positive, 'last_failure_at':negative}
        if name == 'cleanup' and 'last_pass' in item:
            result = item['last_pass']
            if not isinstance(result, dict) or result.keys() != {'at','retention','objects'}:
                continue
            stamp, pair = result['at'], (result['retention'], result['objects'])
            if type(stamp) is not int or not 0 < stamp <= sampled:
                continue
            if not (pair == ('ok','verified') and stamp == good > bad
                    or pair in (('failed','not_started'), ('not_started','not_started'), ('ok','failed'))
                    and stamp == bad >= good
                    or pair[0] == 'ok' and pair[1] in ('deadline','batch_limit','unconfirmed','blocked','deferred')
                    and stamp >= good and stamp > bad):
                continue
            lane['last_pass'] = {'at':stamp, 'retention':pair[0], 'objects':pair[1]}
            latest = stamp
        if latest:
            shift = 8*3600 - offset
            lane.update(period_seconds=period, next_expected_at=((latest+shift)//period + 1)*period - shift)
            history[name] = lane
    return {'history':{'transport':'oa-event-v1', 'clock':at, **history}} if history else {}


def oa_health(now):
    """Optional summary, separate from the local database and worker health."""
    try:
        doc = _oa_document(OA_HEALTH_PATH)
        if doc is None:
            return None
        at = doc['as_of']
        if (doc['version'] != 'oa-health-v1' or doc['read_only'] is not True
                or doc.get('code') not in (None, 'OA_JOURNAL_UNAVAILABLE')
                or type(at) is not int or not 0 < at <= now):
            raise ValueError()
        history = _oa_event_history(doc, at)
        if now - at > 900:
            return {'availability':'stale','as_of':at, **history}
        checks = {}
        for name, period in (('subtitle', 14400), ('cleanup', 43200)):
            item = doc['checks'][name]
            if (type(item['period_seconds']) is not int or item['period_seconds'] != period or item['state'] not in OA_STATES
                    or type(item['failed_slots']) is not int or not 0 <= item['failed_slots'] <= 2048):
                raise ValueError()
            lane = {'state':item['state'], 'failed_slots':item['failed_slots']}
            if name == 'subtitle' and doc.get('code') == 'OA_JOURNAL_UNAVAILABLE':
                lane['state'] = 'unverified'
            for field in ('sampled_at','last_observed_at','last_failure_at'):
                timestamp = item[field]
                if timestamp is not None and (type(timestamp) is not int or not 0 < timestamp <= at):
                    raise ValueError()
                lane[field] = timestamp
            checks[name] = lane
        return {'availability':'current', 'as_of':at, 'checks':checks, **history}
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError, RuntimeError):
        return {'availability':'unavailable'}


def _tokyo_document(path):
    """Pin every directory while opening the fixed worker-owned handoff."""
    if os.name != 'posix' or not path.is_absolute() or '..' in path.parts:
        raise ValueError()
    with ExitStack() as stack:
        parent = None
        for part in path.parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
            directory = os.fstat(parent)
            if directory.st_uid not in (0, 10001) or directory.st_mode & 0o022:
                raise ValueError()
        initial = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(initial.st_mode) or initial.st_uid not in (0, 10001)
                or initial.st_nlink != 1 or stat.S_IMODE(initial.st_mode) not in (0o400, 0o600)
                or not 0 < initial.st_size <= 2048):
            raise ValueError()
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if not os.path.samestat(initial, before) or initial.st_ctime_ns != before.st_ctime_ns:
            raise ValueError()
        raw = os.read(fd, 2049)
        after = os.fstat(fd)
        if (len(raw) != initial.st_size or before.st_ctime_ns != after.st_ctime_ns
                or not os.path.samestat(after, os.stat(path.name, dir_fd=parent, follow_symlinks=False))):
            raise ValueError()
    return json.loads(raw, object_pairs_hook=_oa_unique)


def oa_tokyo(root, now):
    """Keep only bounded, independent signals. Never enumerate draft folders."""
    result = {}
    fields = {'version', 'lane', 'state', 'code', 'started_at', 'finished_at', 'last_success_at'}
    for lane in ('draft', 'dynamic', 'review'):
        try:
            item = _tokyo_document(root / 'data/oa-drafts' / f'health-{lane}.json')
            if (not isinstance(item, dict) or item.keys() != fields or type(item['version']) is not int
                    or item['version'] != 1 or item['lane'] != lane
                    or item['state'] not in ('running', 'succeeded', 'failed', 'auth_failed', 'unresolved')
                    or item['code'] not in ('NONE', 'AUTH', 'INTENT', 'TRANSPORT', 'INTERNAL', 'RECEIPT', 'LOCK')):
                continue
            if any(type(at) is not int or not 0 < at <= now
                   for at in (item['started_at'], item['finished_at'], item['last_success_at']) if at is not None):
                continue
            if item['started_at'] is not None:
                result[lane] = item
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            continue
    return result


def backup_status(path, now):
    value = {'configured': None, 'status': 'unknown', 'last_verified_at': None,
             'last_verified_age_seconds': None, 'last_error_at': None, 'error_code': None, 'reason': 'not_integrated'}
    if path is None: return value
    if Path('/usr/local/lib/lighthouse-backup-headroom/backup_headroom.py').is_file():
        value['headroom'] = backup_headroom(Path('/var/lib/lighthouse-backup-headroom/headroom.json'),
                                             time.time() if now is None else now)
    try:
        body = read_json(path)
        if now is None:
            now = time.time()
        good = (body.get('latest_verified') or {}).get('updated_at')
        bad = body.get('last_error') or {}; at = bad.get('updated_at')
        if good is not None and (not number(good) or good > now): raise ValueError()
        if at is not None and (not number(at) or at > now): raise ValueError()
        code = bad.get('error_code')
        if code is not None and (not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', code)): raise ValueError()
        value.update(configured=True, last_verified_at=good, last_verified_age_seconds=now-good if good is not None else None,
                     last_error_at=at, error_code=code, reason=None,
                     status='last_run_failed' if at is not None and (good is None or at > good) else 'verified' if good is not None else 'no_verified_backup')
        if (value['status']=='last_run_failed' and good is not None and code==HISTORY_ABSENT
                and _history_replaced(path,body,now)):
            value.update(status='verified',reason='history_replacement_verified')
    except (OSError, ValueError, TypeError, AttributeError): value['reason'] = 'backup_status_unavailable'
    return value


def container_status(path, now):
    empty = {'available': False, 'checked_at': None, 'items': [], 'reason': 'snapshot_unavailable'}
    try:
        data = read_json(path, 100_000, root_owned=True); at = data.get('checked_at')
        if now is None:
            now = time.time()
        if not number(at) or not 0 <= now-at <= 180: return {**empty, 'reason': 'stale_snapshot'}
        rows = data['containers']
        if not isinstance(rows, list) or len(rows) > 20: raise ValueError()
        items = []
        for row in rows:
            if (not token(row.get('name'), 80) or row.get('state') not in ('running','exited','created','paused','restarting','dead','removing') or
                    row.get('health') not in (None,'healthy','unhealthy','starting','none','not_configured') or
                    type(row.get('exit_code')) is not int or type(row.get('restart_count')) is not int or row['restart_count'] < 0): raise ValueError()
            items.append({k: row[k] for k in ('name','state','health','exit_code','restart_count')})
        return {'available': True, 'checked_at': at, 'items': items, 'reason': None}
    except (OSError, ValueError, TypeError, KeyError): return empty


def system_usage(root):
    disk = shutil.disk_usage(root); mem = {}
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            name, value = line.split(':', 1)
            if name in ('MemTotal','MemAvailable'): mem[name] = int(value.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError): pass
    try: load = os.getloadavg()[0]
    except (AttributeError, OSError): load = None
    return {'disk_free_bytes': disk.free, 'disk_total_bytes': disk.total, 'memory_total_bytes': mem.get('MemTotal'),
            'memory_available_bytes': mem.get('MemAvailable'), 'load_1m': load}


def current_repost_checks(db):
    """Follow recorded submission/publication bindings, never infer from a task name alone."""
    base, replacement = 'tweet-native-repost-check-v1', 'tweet-native-repost-reinspection-v2'
    query = ('SELECT job_id,source_id,policy_version,substr(payload,1,?) request FROM jobs '
             "WHERE job_type='tweet_repost_check_v1' AND source_platform='bilibili' AND queue='tweet' ")

    def binding(row):
        if row is None or row['policy_version'] not in (base,replacement): return None
        try:
            if len(row['request'].encode()) > MAX_JSON: return None
            body = json.loads(row['request']); external = body['external_id']; parent = body['submission_job_id']
            if (body['version'] != base or external != row['source_id'] or not re.fullmatch(r'[0-9]{5,25}',external) or
                    str(uuid.UUID(parent)) != parent or body['target_site_uid'] != '1000000000000000' or
                    not re.fullmatch(r'[0-9]{5,25}',body['source_id']) or not token(body['publication_kind']) or
                    not isinstance(body['publication_key'],str) or not 0<len(body['publication_key'])<=256 or
                    row['policy_version'] == base and 'reinspection' in body): return None
            found = db.execute("""SELECT 1 FROM jobs j JOIN publications p ON p.job_id=j.job_id
                WHERE j.job_id=? AND j.source_platform='x' AND j.job_type='tweet_process' AND j.queue='tweet'
                AND j.state='completed' AND j.source_id=? AND j.external_publish_id=?
                AND p.idempotency_key=? AND p.platform='bilibili' AND p.state='completed'
                AND p.source_platform='x' AND p.source_id=? AND p.external_id=? AND p.kind=?
                AND p.account_id='site_uid:1000000000000000'""",
                (parent,body['source_id'],external,body['publication_key'],body['source_id'],external,body['publication_kind'])).fetchone()
            return (parent,body['publication_key'],external,body) if found else None
        except (ValueError,TypeError,KeyError,AttributeError): return None

    rows = list(db.execute(query+'ORDER BY created_at DESC LIMIT 100',(MAX_JSON+1,)))
    current, superseded = set(), set()
    for row in rows:
        info = binding(row)
        if info is None: continue
        if row['policy_version'] == replacement:
            recheck = info[3].get('reinspection')
            if not isinstance(recheck,dict): continue
            previous_id = recheck.get('previous_check_job_id')
            if not isinstance(previous_id,str) or not re.fullmatch(r'[a-f0-9-]{36}',previous_id): continue
            previous = db.execute(query+"AND job_id=? AND policy_version=?",(MAX_JSON+1,previous_id,base)).fetchone()
            old = binding(previous)
            if (old is None or info[:3] != old[:3] or recheck.get('version') != replacement or
                    {k:v for k,v in info[3].items() if k!='reinspection'} != old[3]): continue
            superseded.add(previous_id)
        current.add(row['job_id'])
    return current-superseded


def public_code(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', value) else None


def access_evidence(root, job):
    """Only an explicit, source-bound rejection may identify a human challenge."""
    areas = {'youtube_replay_plan_v4': 'youtube-whole-v4-plan', 'youtube_replay_download_v4': 'youtube-whole-v4'}
    area = areas.get(job['job_type'])
    if not area or not job['is_current'] or job['error_code'] != 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED':
        return None
    try:
        ident = str(uuid.UUID(job['job_id']))
        if ident != job['job_id']:
            return None
        path = root/'media'/ident/area/'download-result.json'
        body = read_json(path, 262144)
        diag = body['access_diagnostic']
        if (body.get('error_code') != job['error_code'] or diag['version'] != 'youtube-access-diagnostic-v1'
                or diag['target_video_id'] != job['source_id'] or diag.get('returned_video_id') not in (None, job['source_id'])
                or not job['created_at']-5 <= path.stat().st_mtime <= job['updated_at']+5):
            return None
        categories = diag['restriction_categories']
        if not isinstance(categories, list):
            return None
        for category in ('challenge', 'region', 'age', 'drm', 'login'):
            if category in categories:
                return category
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        pass
    return None


def replay_wait(db, tables, row):
    state = row['state']
    if state not in ('waiting_resource', 'waiting_readiness', 'hold'):
        return None
    cid = row['candidate_id']
    for table, where, args in (
        ('replay_fifo_capacity_v4', 'candidate_id=?', (cid,)),
        ('replay_fifo_resource_holds_v4', 'candidate_id=? AND job_id IN (?,?)',
         (cid,row['plan_job_id'],row['download_job_id'])),
    ):
        if (state == 'waiting_readiness' or table not in tables or
                state == 'hold' and row['reason'] != {
                    'replay_fifo_capacity_v4':'CAPACITY_WAIT_TIMEOUT',
                    'replay_fifo_resource_holds_v4':'RESOURCE_WAIT_TIMEOUT'}[table]):
            continue
        found = db.execute('SELECT required_free_bytes,next_check,deadline,polls FROM '+table+
                           ' WHERE '+where+' AND state=? ORDER BY next_check DESC LIMIT 1', (*args,state)).fetchone()
        if found and type(found['required_free_bytes']) is int and found['required_free_bytes']>0:
            return {'kind':'disk', 'required_free_bytes':found['required_free_bytes'],
                    'next_check_at':found['next_check'] if state!='hold' and number(found['next_check']) else None,
                    'deadline_at':found['deadline'] if number(found['deadline']) else None,
                    'checks':found['polls'] if type(found['polls']) is int and found['polls']>=0 else None}
    if state in ('waiting_readiness','hold') and 'youtube_readiness_waits_v4' in tables:
        found = db.execute("""SELECT next_check,deadline,observations,active_child_id,
            CASE WHEN length(record)<=? AND json_valid(record) THEN json_extract(record,'$.reason') END AS reason,
            CASE WHEN length(record)<=? AND json_valid(record) THEN json_extract(record,'$.error_code') END AS hold_code
            FROM youtube_readiness_waits_v4 WHERE parent_job_id=? AND state=?""",
            (MAX_JSON,MAX_JSON,row['plan_job_id'],state)).fetchone()
        if found and (state!='hold' or (row['reason'] and found['hold_code']==row['reason'])):
            return {'kind':'readiness', 'code':public_code(found['reason']),
                    'next_check_at':found['next_check'] if state!='hold' and number(found['next_check']) else None,
                    'deadline_at':found['deadline'] if number(found['deadline']) else None,
                    'checks':found['observations'] if type(found['observations']) is int and found['observations']>=0 else None}
    return None


def local_original(root, db, replay):
    """Project only the bound bytes, public BV and observed local disposition."""
    if replay['state']!='completed' or not replay['published_urls']:
        return None
    source, parent = replay['download_job_id'], replay['publication_job_id']
    try:
        if str(uuid.UUID(source))!=source or str(uuid.UUID(parent))!=parent:
            return None
        rows=db.execute("""SELECT job_id,substr(result,1,?) FROM jobs WHERE job_id IN (?,?)
            AND source_platform='youtube' AND source_id=? AND state='completed' AND length(result)<=?""",
            (MAX_JSON,source,parent,replay['source_id'],MAX_JSON))
        results={ident:json.loads(body) for ident,body in rows}
        asset=results[source]['youtube_download_v4']['source_asset']
        path=safe_path(root/'media'/source/'youtube-whole-v4/original.mp4')
        size=asset['bytes']
        if asset['file']!=str(path) or type(size) is not int or size<=0:
            return None
        try:
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size!=size:
                return None
            present=True
        except FileNotFoundError:
            present=False
        marker=results[source].get('owner_confirmed_local_cleanup')
        if (isinstance(marker,dict) and marker==results[parent].get('owner_confirmed_local_cleanup')
                and marker.get('deleted') is True and marker.get('download_job_id')==source and marker.get('group_id')==parent
                and marker.get('file')==str(path) and marker.get('bytes')==size
                and isinstance(asset.get('sha256'),str) and re.fullmatch('[a-f0-9]{64}',asset['sha256'])
                and marker.get('sha256')==asset['sha256'] and isinstance(marker.get('bvid'),str)
                and re.fullmatch('BV[A-Za-z0-9]{10}',marker['bvid'])
                and any(link.rstrip('/')=='https://www.bilibili.com/video/'+marker['bvid'] for link in replay['published_urls'])):
            return {'state':'recorded_but_present' if present else 'manual_cleanup_confirmed',
                    'bytes':size,'bvid':marker['bvid']}
        if present and not results[parent].get('replay_parts_first_completion_v5'):
            return {'state':'original_present_without_completion_receipt','bytes':size}
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        pass
    return None


# Helpers copied into the standalone, read-only collector by build_observer.py.
RSS_POLICY = Path(__file__).with_name('rss-monitor.json')
RSS_STATES = frozenset(('pending', 'waiting_for_end', 'upcoming', 'retry', 'waiting_for_processing',
                        'pending_public', 'pending_dedicated', 'checking_public', 'checking_dedicated', 'held'))
RSS_LIMIT = 32


def rss_projection(root, db, tables, now, acquisition, pipelines):
    """Read authorized feed receipts. A completed timer tick may just be a deferral."""
    if not RSS_POLICY.exists() and not RSS_POLICY.is_symlink():
        return None
    report = dict(mode='rss', status='unavailable', checked_at=None, last_success_at=None,
                  next_check_at=None, next_tick_at=None, error_code=None, active_count=0, held_count=0,
                  waiting_count=0, items=[], items_truncated=False, counts_available=False)
    try:
        policy = read_json(RSS_POLICY, 1024, root_owned=True)
        channel = policy['channel_id']
        if (policy.get('version') != 'observer-rss-v1' or not isinstance(channel, str) or
                not re.fullmatch('UC[A-Za-z0-9_-]{22}', channel) or
                policy.get('interval_seconds') != 1800):
            raise ValueError()
        controls = root/'config/source-controls.json'
        paused = False
        if controls.exists() or controls.is_symlink():
            value = read_json(controls, 16384, root_owned=True)
            if value.get('version') != 'source-controls-v1' or not isinstance(value.get('paused_youtube_channel_ids'), list):
                raise ValueError()
            paused = channel in value['paused_youtube_channel_ids']
        report['status'] = 'paused' if (paused or (acquisition and acquisition['paused']) or
            any(p['paused'] and p['name'] in ('system','video') for p in pipelines)) else 'unverified'
        if 'schedules' in tables:
            tick = db.execute("SELECT next_due FROM schedules WHERE name='youtube_feed'").fetchone()
            if tick and number(tick[0],1):
                report['next_tick_at'] = tick[0]
        if 'source_polls' in tables:
            poll = db.execute('SELECT checked_at,last_success_at,error_code,next_check_at FROM source_polls WHERE source_key=?',
                              ('youtube-feed:'+channel,)).fetchone()
            if poll:
                checked, success, error, due = poll
                if number(checked,1) and checked <= now+5:
                    report['checked_at'] = checked
                    if number(success,1) and success <= checked:
                        report['last_success_at'] = success
                if number(due,1):
                    report['next_check_at'] = due
                if error is not None:
                    report['error_code'] = public_code(error) or 'YOUTUBE_RSS_ERROR_UNAVAILABLE'
                if report['status'] != 'paused':
                    if report['error_code']:
                        report['status'] = 'deferred' if number(due,1) and due > now else 'blocked'
                    elif report['last_success_at'] is not None:
                        report['status'] = 'fresh' if now-success <= 3660 else 'stale'
        if 'replay_rss_candidates_v1' not in tables:
            return report
        # A completed handoff belongs to the FIFO, even if pre-FIFO bookkeeping lags.
        pending = "FROM replay_rss_candidates_v1 r WHERE state NOT IN ('ended','ordinary','already_registered')"
        if 'replay_fifo_v4' in tables:
            pending += ' AND NOT EXISTS(SELECT 1 FROM replay_fifo_v4 f WHERE f.source_id=r.video_id)'
        active, held = db.execute("SELECT COUNT(*), COALESCE(SUM(state='held'),0) "+pending).fetchone()
        items = []
        for vid, state, reason, due in db.execute("SELECT video_id,state,error_code,next_check "+pending+
                " ORDER BY (state='held') DESC,next_check DESC,video_id LIMIT ?", (RSS_LIMIT,)):
            if not isinstance(vid,str) or not re.fullmatch('[A-Za-z0-9_-]{11}',vid):
                continue
            if state not in RSS_STATES:
                state, reason = 'unknown', 'YOUTUBE_RSS_CANDIDATE_STATE_UNKNOWN'
            # checking_* uses an interruption sentinel until the child exits.
            code = public_code(reason) if state in ('held','retry','waiting_for_processing','unknown') else None
            item = dict(source_id=vid,state=state,error_code=code,job_id=None,last_evidence_at=None,next_check_at=None)
            if state in ('waiting_for_end','upcoming','retry','waiting_for_processing') and number(due,1):
                item['next_check_at'] = due
            items.append(item)
        # Scan once, using only indexed job identity columns. Do not expose RSS text, raw responses or paths.
        by_id = {item['source_id']:item for item in items}
        if items:
            for job in db.execute("""SELECT job_id,source_id,updated_at,error_code,state FROM jobs
                    WHERE source_platform='maintenance' AND job_type='rss_track_check_v2'
                    AND policy_version='replay-fifo-v4' ORDER BY updated_at DESC LIMIT 256"""):
                vid, sep, mode = str(job['source_id']).partition(':')
                item = by_id.get(vid)
                if not item or not sep or mode not in ('public','dedicated') or item['job_id'] is not None:
                    continue
                if item['state']=='held':
                    if job['error_code'] != item['error_code'] or job['state'] not in BAD_STATES:
                        continue
                elif item['state'] not in ('pending_'+mode,'checking_'+mode):
                    continue
                if (number(job['updated_at'],1) and job['updated_at']<=now+5 and
                        re.fullmatch('[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',str(job['job_id']))):
                    item.update(job_id=job['job_id'],last_evidence_at=job['updated_at'])
                    if job['state'] in BAD_STATES:
                        item['error_code']=public_code(job['error_code']) or 'YOUTUBE_RSS_CHECK_STOPPED'
            if 'events' in tables and any(i['state']=='held' and not i['job_id'] for i in items):
                for stamp, raw in db.execute("""SELECT occurred_at,substr(data,1,512) FROM events
                            WHERE name='review.required' ORDER BY seq DESC LIMIT 1024"""):
                    if not number(stamp,1) or stamp > now+5:
                        continue
                    try:
                        event=json.loads(raw)
                    except (ValueError, TypeError, RecursionError):
                        continue
                    if not isinstance(event,dict) or not isinstance(event.get('source_id'),str):
                        continue
                    item=by_id.get(event['source_id'])
                    if (item and item['state']=='held' and item['last_evidence_at'] is None and
                            item['error_code'] and event.get('code')==item['error_code']):
                        item['last_evidence_at']=stamp
        report.update(active_count=active,held_count=held,waiting_count=active-held,items=items,
                      items_truncated=active>len(items),counts_available=True)
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,RecursionError):
        report.update(status='unavailable',error_code='YOUTUBE_RSS_EVIDENCE_UNAVAILABLE')
    return report


def published_translation_successor(db, row, tables):
    """Older versions may still have failed nodes after a proven, edited or retranslated publication."""
    if (row['job_type']!='machine_translation_node' or row['source_platform']!='machine_model' or
            row['state']!='failed' or 'publications' not in tables):
        return False
    match=TRANSLATION_SOURCE.fullmatch(row['source_id'] or '')
    if not match:
        return False
    parent,role=match.group('parent'),match.group('role')
    current=db.execute("""SELECT source_id,external_publish_id,stage,substr(result,1,?) FROM jobs
        WHERE job_id=? AND state='completed' AND source_platform='x' AND job_type='tweet_process'""",(MAX_JSON+1,parent)).fetchone()
    if not current or not isinstance(current[3],str) or len(current[3])>MAX_JSON:
        return False
    try:
        result=json.loads(current[3])
        if current[2]=='superseded_by_published_edit':
            link=result['superseded_by']
            successor=db.execute("""SELECT job_id,substr(payload,1,?) FROM jobs WHERE source_platform='x'
                AND job_type='tweet_process' AND state='completed' AND source_id=? AND external_publish_id=?""",
                (MAX_JSON+1,link['source_id'],link['external_id'])).fetchall()
            if len(successor)!=1 or len(successor[0][1])>MAX_JSON:
                return False
            parent=successor[0][0]
            edits=json.loads(successor[0][1])['post']['edit_history_tweet_ids']
            if not isinstance(edits,list) or current[0] not in edits[:-1] or edits[-1]!=link['source_id']:
                return False
        else:
            selected=result['machine_model_resolution'][role]['selected_model_job_id']
            if not isinstance(selected,str) or selected==row['job_id']:
                return False
            base=parent+':'+role
            if not db.execute("""SELECT 1 FROM jobs WHERE job_id=? AND source_platform='machine_model'
                    AND job_type='machine_translation_node' AND state='completed' AND stage='model_receipts_verified'
                    AND source_id IN (?,?,?,?,?,?,?) AND policy_version=?""",
                    (selected,base,base+':revision-1',base+':v8',base+':v8:revision-1',base+':v9',
                     base+':v10:revision-1',base+':v11:revision-1',row['policy_version'])).fetchone():
                return False
        receipt=db.execute("""SELECT p.platform,p.state,p.external_id,p.external_url FROM publications p
            JOIN jobs j ON j.job_id=p.job_id WHERE j.job_id=? AND p.source_platform='x' AND j.source_id=p.source_id
            AND p.external_id=j.external_publish_id AND p.state='completed' AND p.platform='bilibili'""",(parent,)).fetchall()
        return len(receipt)==1 and bool(public_url(receipt[0]))
    except (ValueError,KeyError,TypeError,IndexError,RecursionError,sqlite3.Error):
        return False


LOOKUP_CODES = {
    'REPLAY_PART_PENDING_MODERATION', 'REPLAY_PART_PENDING_TRANSCODING',
    'REPLAY_PART_NEAR_END_SEEK_UNKNOWN', 'REPLAY_PART_NEAR_END_PLAY_UNKNOWN',
    'REPLAY_LATER_MANAGER_LIST_UNSTABLE', 'REPLAY_LATER_MANAGER_PAGE_LIMIT',
    'REPLAY_LATER_MANAGER_PAGINATION_INCOMPLETE', 'REPLAY_LATER_PUBLICATION_NOT_OBSERVED',
    'REPLAY_LATER_PUBLIC_NOT_READY', 'REPLAY_DRAFT_PUBLIC_INVENTORY_INCOMPLETE',
    'REPLAY_PART_LOOKUP_NOT_OBSERVED', 'REPLAY_PART_LOOKUP_TIME_OR_POLL_LIMIT',
    'REPLAY_PART_LOOKUP_EVIDENCE_INVALID', 'REPLAY_PART_UNVERIFIED_BROWSER_STATE'
}


def publication_lookup(db, job, now):
    """Report bounded read-only evidence, never convert a candidate to a receipt."""
    if job['state'] not in ('publish_unknown','awaiting_moderation') or not re.fullmatch(
            r'replay_part_publish_v5_p[0-9]{2}',job.get('job_type') or ''):
        return None
    try:
        row = db.execute("""SELECT status,first_seen,deadline,next_check,polls_total,
            active_child_id,substr(record,1,8193) FROM replay_part_lookup_schedule_v5
            WHERE parent_job_id=?""", (job['job_id'],)).fetchone()
        if row is None:
            return None
        status, start, end, due, count, active, raw = row
        if (status not in ('waiting','blocked','stalled') or not number(start) or not number(end)
                or not start <= now or end <= start or type(count) is not int or count < 1 or len(raw)>8192):
            return None
        record = json.loads(raw)
        child = record.get('last_child_id')
        if not isinstance(child,str) or str(uuid.UUID(child))!=child:
            return None
        last = db.execute("""SELECT updated_at,substr(result,1,4097),substr(payload,1,16385)
            FROM jobs WHERE job_id=? AND state='completed' AND job_type='replay_part_lookup_v5'""",
            (child,)).fetchone()
        if not last or not number(last[0]) or not start <= last[0] <= now:
            return None
        result, payload = json.loads(last[1]), json.loads(last[2])
        if (result.get('parent_job_id') != job['job_id'] or result.get('lookup_only') is not True
                or result.get('public_submits') != 0 or payload.get('publication_authorized') is not False
                or payload.get('source_id')!=job['source_id'] or payload.get('parent_publish_job_id')!=job['job_id']
                or payload.get('part_job_type')!=job['job_type'] or result.get('observed_state')!=record.get('last_state')):
            return None
        code = record.get('last_code')
        if code not in LOOKUP_CODES:
            if code or record.get('last_state')!='pending_unverified':
                return None
            code='REPLAY_PART_UNVERIFIED_BROWSER_STATE'
        details = dict(job_id=job['job_id'],code=code,checked_at=last[0],checks=count,
                       deadline_at=end,scheduled=status=='waiting' and now < end and
                       (bool(active) or (number(due) and now-120 <= due <= end)))
        if details['scheduled'] and not active and number(due):
            details['next_check_at']=due
        bv = record.get('candidate_external_id')
        if (isinstance(bv,str) and re.fullmatch(r'BV[A-Za-z0-9]{10}',bv)
                and re.fullmatch(r'[a-f0-9]{64}',record.get('evidence_sha256') or '')):
            details['candidate_bvid']=bv
            labels=record.get('native_status_labels')
            if isinstance(labels,list):
                details['labels']=[s for s in ('转码中','审核中','审核通过') if s in labels]
        return details
    except (ValueError,TypeError,AttributeError,KeyError,RecursionError,sqlite3.Error):
        return None


def collect_snapshot(root, database, *, now=None, backup=None, active_tweet_policy='machine-tweet-v4-api-relations'):
    # Files can rotate independently during a long WAL read. Check each at read
    # time, without advancing the timestamp of the older database observation.
    file_clock = now
    root = safe_path(root); now = time.time() if now is None else now
    if not number(now): raise ValueError('OBSERVER_INVALID_TIME')
    with readonly_database(database) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'jobs','pipelines','heartbeats'} <= tables: raise ValueError('OBSERVER_REQUIRED_TABLES_MISSING')
        evidence_tables={name for name,cols in WAIT_COLUMNS.items() if name in tables
                         and cols <= {r[1] for r in db.execute('PRAGMA table_info('+name+')')}}
        pipelines = [{'name': r['name'], 'paused': bool(r['paused'])} for r in db.execute("SELECT name,paused FROM pipelines WHERE name IN ('tweet','video','system') ORDER BY name")]
        acquisition=None
        if 'youtube_acquisition_access' in evidence_tables:
            access=db.execute('SELECT paused,error_code,not_before FROM youtube_acquisition_access WHERE singleton=1').fetchone()
            if access and access['paused'] in (0,1):
                acquisition={'paused':bool(access['paused']),'code':public_code(access['error_code']),
                             'not_before':access['not_before'] if number(access['not_before']) and access['not_before']>0 else None}
        rss=rss_projection(root,db,tables,now,acquisition,pipelines)
        fifo = [dict(r) for r in db.execute("SELECT candidate_id,source_id,state,reason,plan_job_id,download_job_id,publication_job_id,refresh_job_id,updated_at FROM replay_fifo_v4 WHERE state NOT IN ('excluded','existing') ORDER BY (state='completed'),updated_at DESC LIMIT ?", (MAX_REPLAYS,))] if 'replay_fifo_v4' in tables else []
        references = {r[k] for r in fifo for k in ('plan_job_id','download_job_id','publication_job_id','refresh_job_id') if r[k]}
        parent_ids = [r['publication_job_id'] for r in fifo if r['publication_job_id']]
        children = []
        if parent_ids and 'replay_part_children_v5' in tables:
            children = [dict(r) for r in db.execute('SELECT parent_job_id,child_job_id FROM replay_part_children_v5 WHERE parent_job_id IN ('+','.join('?'*len(parent_ids))+') ORDER BY parent_job_id,part_index LIMIT 100', parent_ids)]
            references.update(r['child_job_id'] for r in children)
        if references and 'replay_part_lookup_schedule_v5' in tables:
            current_parents=sorted(references)
            references.update(r[0] for r in db.execute('SELECT active_child_id FROM replay_part_lookup_schedule_v5 WHERE active_child_id IS NOT NULL AND parent_job_id IN ('+','.join('?'*len(current_parents))+') LIMIT 100',current_parents))
        if 'publications' in tables: references.update(current_repost_checks(db))
        if 'youtube_readiness_waits_v4' in evidence_tables:
            plans = [r['plan_job_id'] for r in fifo if r['plan_job_id'] and r['state'] in ('waiting_readiness','hold')]
            if plans:
                references.update(r[0] for r in db.execute('SELECT active_child_id FROM youtube_readiness_waits_v4 '
                    'WHERE active_child_id IS NOT NULL AND state IN (\'waiting_readiness\',\'hold\') AND parent_job_id IN ('
                    +','.join('?'*len(plans))+')',plans))
        has_next_run = any(r[1]=='next_run' for r in db.execute('PRAGMA table_info(jobs)'))
        fields = FIELDS + (',next_run' if has_next_run else '')
        records = [dict(r) for r in db.execute('SELECT '+fields+' FROM jobs ORDER BY created_at DESC LIMIT 100')]
        # Old, unresolved work can outlive hundreds of successful polling jobs.
        periodic = sorted(PERIODIC)
        # Keep one pair per kind. Sorting the whole poll history can spill to a
        # temporary file, which the hardened production collector cannot create.
        latest_by_kind = {}
        for kind, ident, created in db.execute('SELECT job_type,job_id,created_at FROM jobs WHERE job_type IN ('
                                               +','.join('?'*len(periodic))+')',periodic):
            if kind not in latest_by_kind or (created,ident)>latest_by_kind[kind]:
                latest_by_kind[kind]=(created,ident)
        latest_periodic = {kind:pair[1] for kind,pair in latest_by_kind.items()}
        rss_active=bool(rss and rss['status']!='unavailable')
        if rss_active:
            for retired in ('youtube_live_monitor','youtube_discovery'):
                latest_periodic.pop(retired,None)
        if latest_periodic:
            ids=list(latest_periodic.values())
            records += [dict(r) for r in db.execute('SELECT '+fields+' FROM jobs WHERE job_id IN ('+','.join('?'*len(ids))+')',ids)]
        records += [dict(r) for r in db.execute('SELECT '+fields+""" FROM jobs WHERE queue='tweet' AND (policy_version=? OR (job_type IN ('tweet_process','x_official_cached_reparse_v1','x_official_media_ingest_v1') AND policy_version GLOB ? AND (updated_at>=? OR state='publish_unknown')))
            AND state IN ('failed','awaiting_review','auth_expired','publish_unknown','retry_scheduled','upload_pending')
            ORDER BY updated_at DESC LIMIT 75""",(active_tweet_policy,active_tweet_policy+':source-[1-9]*',now-86400))]
        if references:
            records += [dict(r) for r in db.execute('SELECT '+fields+' FROM jobs WHERE job_id IN ('+','.join('?'*len(references))+')', sorted(references))]
        records = list({r['job_id']: r for r in records}.values())
        def active_policy(row):
            return row['policy_version']==active_tweet_policy or (
                row['job_type'] in ('tweet_process','x_official_cached_reparse_v1','x_official_media_ingest_v1') and row['source_platform']=='x' and
                re.fullmatch(re.escape(active_tweet_policy)+r':source-[1-9][0-9]{0,3}',row['policy_version'] or '') and
                (row['updated_at']>=now-86400 or row['state']=='publish_unknown'))
        def priority(row):
            linked = row['job_id'] in references
            eligible = linked or row['job_id'] in latest_periodic.values() or (
                row['queue']=='tweet' and active_policy(row))
            return (eligible and row['state']!='completed',linked,row['created_at'])
        records.sort(key=priority, reverse=True)
        records = records[:MAX_JOBS]; jobs = []
        publications = []
        if records and 'publications' in tables:
            publications = [dict(r) for r in db.execute('SELECT job_id,platform,state,external_id,external_url FROM publications WHERE job_id IN ('+','.join('?'*len(records))+') LIMIT 300', [r['job_id'] for r in records])]
        links = {r['job_id']: public_url(r) for r in publications if public_url(r)}
        translation_parents = sorted({m.group('parent') for row in records
            if (m := TRANSLATION_SOURCE.fullmatch(row['source_id'] or '')) and row['job_type'] == 'machine_translation_node'})
        parent_publications = {}
        if translation_parents and 'publications' in tables:
            parent_publications = {r['job_id']: public_url(r) for r in
                db.execute('SELECT job_id,platform,state,external_id,external_url FROM publications WHERE job_id IN ('+','.join('?'*len(translation_parents))+') LIMIT 200', translation_parents)
                if public_url(r)}
        for row in records:
            historical = '_history_' in row['job_type'] or row['job_type'] == 'video_process'
            current = (row['job_id'] in references or (latest_periodic.get(row['job_type']) == row['job_id']
                if row['job_type'] in PERIODIC else row['queue'] != 'video' and active_policy(row)))
            if (current and row['job_type'] in ('x_official_cached_reparse_v1','x_official_media_ingest_v1')
                    and row['source_platform']=='x' and row['state']=='failed'):
                # A bound downstream job takes over alert ownership for this source.
                historical = row['updated_at'] < now-86400 or bool(db.execute(
                    """SELECT 1 FROM jobs WHERE queue='tweet' AND source_platform='x'
                       AND source_id=? AND policy_version=? AND job_type='tweet_process' LIMIT 1""",
                    (row['source_id'],row['policy_version'])).fetchone())
            current = bool(current and not historical)
            item = {k: row[k] for k in FIELDS.split(',') if k != 'policy_version'}
            for key in ('source_platform','source_id','job_type','queue','state','stage','external_publish_id'): item[key] = token(item[key])
            item['error_code'] = row['error_code'] if isinstance(row['error_code'], str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', row['error_code']) else None
            resolution = translation_resolution(db, row, parent_publications)
            if resolution is not None:
                resolution = {k: (token(v) if k in ('revision_stage', 'revision_error_code') and isinstance(v, str) else v)
                              for k, v in resolution.items()}
            if current and published_translation_successor(db,row,tables):
                historical=True
                current=False
            item.update(is_historical=historical or not current, is_current=current,
                        source_url=source_url(row['source_platform'],row['source_id']), published_url=links.get(row['job_id']),
                        resolution=resolution, normal_wait=is_normal_wait(row),
                        attention='waiting_source_reconciliation' if is_normal_wait(row) else
                                  ('error' if row['state'] in BAD_STATES else None))
            if (item['state']=='retry_scheduled' and item['error_code'] not in ('WAITING_YOUTUBE_READINESS','WAITING_RESOURCE')
                    and number(row.get('next_run')) and row['next_run']>0):
                item['retry_at']=row['next_run']
            evidence = access_evidence(root,item)
            if evidence:
                item['access_evidence']=evidence
            if current and 'replay_part_lookup_schedule_v5' in tables:
                evidence=publication_lookup(db,item,now)
                if evidence:
                    item['publication_lookup']=evidence
            item['progress'] = progress(root, db, item, file_clock); jobs.append(item)
        replay_items = []
        for row in fifo:
            item = {k: token(v) if isinstance(v,str) else v for k,v in row.items()}
            title = None
            if 'youtube_videos' in tables:
                found = db.execute('SELECT title FROM youtube_videos WHERE video_id=?', (row['source_id'],)).fetchone()
                if found and isinstance(found[0],str): title = found[0][:512]
            related = {row['publication_job_id']} | {r['child_job_id'] for r in children if r['parent_job_id']==row['publication_job_id']}
            checks=[j['publication_lookup'] for j in jobs if j['job_id'] in related and j.get('publication_lookup')]
            if checks:
                item['publication_checks']=checks[:32]
            item.update(title=title, source_url=source_url('youtube',row['source_id']), published_urls=sorted({links[k] for k in related if k in links}))
            item['wait']=replay_wait(db,evidence_tables,row)
            item['local_original']=local_original(root,db,item)
            replay_items.append(item)
        beats = {r['name']: r['at'] for r in db.execute('SELECT name,at FROM heartbeats')}
        stale = [name for name in BEATS if not number(beats.get(name)) or not 0<=now-beats[name]<=120]
        containers=container_status(root/'data/host-status.json',file_clock)
        if containers['available'] and any(c['state']=='running' and c['name']=='lighthouse-hub-replay-acquisition-worker-1'
                                           for c in containers['items']):
            for name in ('worker:replay-acquisition','worker:replay-acquisition-producer'):
                if not number(beats.get(name)) or not 0<=now-beats[name]<=150:
                    stale.append(name)
        local = datetime.fromtimestamp(now,CN); day=local.replace(hour=0,minute=0,second=0,microsecond=0); month=day.replace(day=1)
        counts = [{'state':state,'count':count} for state,count in sorted(Counter(j['state'] for j in jobs if j['is_current'] and j['updated_at']>=day.timestamp()).items())]
        usage = {name:[dict(r) for r in db.execute('SELECT provider,COUNT(*) calls,SUM(units) quota_units,SUM(cost_usd) reserved_upper_bound_usd FROM api_calls WHERE started_at>=? GROUP BY provider LIMIT 30', (start.timestamp(),))] if 'api_calls' in tables else [] for name,start in (('daily',day),('monthly',month))}
        for rows in usage.values():
            for row in rows: row['provider'] = token(row['provider'], 50)
    shanghai = oa_health(now)
    tokyo = oa_tokyo(root, now)
    return {'version': VERSION, 'generated_at': now, 'read_only': True, 'provider_requests': 0,
            **({'oa_health':shanghai} if shanghai is not None else {}),
            **({'oa_tokyo':tokyo} if tokyo else {}),
            'health': {'database':'ok','status':'degraded' if stale or (rss and
                (rss['status'] not in ('paused','fresh') or not rss['counts_available'] or rss['held_count'])) else 'ready','stale_services':stale},
            'system': system_usage(root), 'containers': containers,
            'pipelines': pipelines, 'jobs':jobs,'replays':replay_items, 'youtube_acquisition':acquisition,
            **({'youtube_rss':rss} if rss else {}),
            'diagnostics_version':1, 'unreadable_evidence_tables':sorted((set(WAIT_COLUMNS)&tables)-evidence_tables),
            'failures':[j for j in jobs if j['is_current'] and j['state'] in BAD_STATES
                        and not j.get('normal_wait')
                        and not (j.get('resolution') or {}).get('supersession_complete')],
            'waiting':[j for j in jobs if j['is_current'] and j.get('normal_wait')],
            'daily_report':{'date':local.date().isoformat(),'timezone':'Asia/Shanghai','job_counts':counts,
                'job_counts_scope':'current_jobs_in_bounded_snapshot',
                'api_usage':usage,'estimated':True,'charges_confirmed':False}, 'backup':backup_status(backup,file_clock)}


def write_snapshot(output, snapshot):
    output = safe_path(output); parent = safe_path(output.parent)
    if not parent.is_dir(): raise ValueError('OBSERVER_OUTPUT_PARENT_REQUIRED')
    raw = json.dumps(snapshot,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    if len(raw)>MAX_JSON: raise ValueError('OBSERVER_SNAPSHOT_TOO_LARGE')
    temporary = parent / ('.observer-'+uuid.uuid4().hex+'.tmp')
    try:
        with os.fdopen(os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o640),'wb') as stream:
            if os.name=='posix': os.fchmod(stream.fileno(),0o640)
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary,output)
        if os.name=='posix':
            fd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
    finally:
        if temporary.exists(): temporary.unlink()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('root','database','output'): parser.add_argument('--'+name,required=True,type=Path)
    parser.add_argument('--backup-status',type=Path);parser.add_argument('--active-tweet-policy',default='machine-tweet-v4-api-relations')
    args=parser.parse_args()
    try:
        snapshot=collect_snapshot(args.root,args.database,backup=args.backup_status,active_tweet_policy=args.active_tweet_policy)
        write_snapshot(args.output,snapshot)
        print(json.dumps({'version':VERSION,'written':True,'generated_at':snapshot['generated_at'],'provider_requests':0}))
    except (OSError,ValueError,TypeError,sqlite3.Error,KeyError):
        print(json.dumps({'error_code':'OBSERVER_COLLECTION_FAILED'}),file=sys.stderr);raise SystemExit(1) from None


if __name__=='__main__':main()
