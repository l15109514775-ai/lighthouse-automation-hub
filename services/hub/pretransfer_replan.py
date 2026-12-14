"""One measured V4 replan before the first media byte, on the original dispatch."""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import time
import uuid

from adapters.youtube_readiness_evidence_v3 import validate_runtime_snapshot
from .db import encode
from .errors import HubError
from .locks import require_queue_lock
from .replay_multipart_v4 import digest, plan_whole_replay
from .replay_fifo_v4 import DOWNLOAD_JOB, PLAN_JOB, VERSION
from .youtube_download_v4 import STATE

KEY = 'pretransfer_replan_v1'
CODE = 'YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED'
REPLANNED = 'YOUTUBE_WHOLE_INVENTORY_REPLANNED'


def require(ok):
    if not ok:
        raise HubError(CODE, review=True)


def check_delta(old, new):
    """Only exact positive byte and rate revisions. Never silently accept drift."""
    require(old.keys() == new.keys())
    for key in old.keys() - {'source_plan_basis','whole_budget'}:
        require(old[key] == new[key])
    a, b = old['source_plan_basis'], new['source_plan_basis']
    require(a['highest_tier'] == b['highest_tier'])
    require(len(a['selected_formats']) == len(b['selected_formats']) == 2)
    require(a['selected_formats'] != b['selected_formats'])
    for field in ('selected_formats', 'source_inventory'):
        for x, y in zip(a[field], b[field], strict=True):
            require(x.keys() == y.keys())
            for k in x:
                if x[k] == y[k] and type(x[k]) is type(y[k]):
                    continue
                if k == 'filesize':
                    require(all(type(v) is int and v > 0 for v in (x[k], y[k])))
                else:
                    require(k == 'bitrate_kbps' and all(type(v) in (int,float) and
                            math.isfinite(v) and v > 0 for v in (x[k], y[k])))


def _read(path, maximum, ref=None):
    s = path.lstat()
    require(path.resolve() == path and stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and
            0 < s.st_size <= maximum)
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)), 'rb') as fd:
        require(os.path.samestat(s, os.fstat(fd.fileno())))
        raw = fd.read(maximum+1)
    require(len(raw) == s.st_size)
    if ref is not None:
        require(ref['file'] == str(path) and ref['bytes'] == len(raw) and
                ref['sha256'] == hashlib.sha256(raw).hexdigest())
    return json.loads(raw)


def _evidence_file(area, ref, prefix):
    name = Path(ref['file']).name
    require(re.fullmatch(prefix+r'-[a-f0-9-]{36}\.json', name))
    return area / name


def _facts(area):
    require(area.resolve() == area and area.is_dir())
    facts = {}
    for entry in area.iterdir():
        s = entry.lstat()
        require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and len(facts) < 4)
        facts[entry.name] = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    return facts


def _check_eligibility(job, held):
    require(job['job_type'] == DOWNLOAD_JOB and job['queue'] == 'video' and
            job['policy_version'] == VERSION and job['source_platform'] == 'youtube' and
            job['attempts'] == 1 and job['stage'] == 'youtube_whole_acquiring' and
            not job['external_publish_id'] and set(job['result']) == {STATE})
    if held:
        require(job['state'] == 'awaiting_review' and job['error_code'] == CODE and
                job['lease_owner'] is None and job['lease_until'] is None)
    else:
        require(job['state'] == 'processing' and job['lease_owner'] and job['lease_until'] > time.time())


def historical_limit(store, job, binding, name, failure):
    """Grant just the archived metadata failure its original HTTP limit."""
    marker = (job.get('result') or {}).get(KEY)
    if not marker:
        return None
    try:
        # A lease or network failure before acquire() can delay the rename
        # until a later attempt. The audited content identifies the receipt.
        archived = re.fullmatch(r'failure-before-attempt-([1-9][0-9]{0,2})\.json',name)
        if (not (name == 'download-result.json' or
                 archived and 2 <= int(archived[1]) <= job['attempts']) or
                binding.get('request_mode') != 'fifo-v4' or job['job_type'] != DOWNLOAD_JOB or
                marker['job_id'] != job['job_id'] or marker['source_id'] != job['source_id'] or
                marker['binding_sha256'] != digest(binding) or
                marker['failure_sha256'] != digest(failure) or failure.get('error_code') != CODE or
                failure['http']['response_kinds'].get('media',0) != 0):
            return None
        previous = marker['previous'][STATE]['binding']
        if (previous['source_plan'] != failure['source_plan'] or
                previous['official_identity_sha256'] != binding['official_identity_sha256'] or
                previous['job_id'] != job['job_id'] or previous['video_id'] != binding['video_id']):
            return None
        check_delta(previous['whole_replay_plan'], binding['whole_replay_plan'])
        signed = store.query('SELECT outcome FROM audit WHERE target=? AND action=?',(job['job_id'], KEY))
        if len(signed) == 1 and json.loads(signed[0]['outcome'])['revision'] == digest(marker):
            return previous['source_plan']['max_http_requests']
    except (HubError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return None
    return None


def replan(service, job, *, held=False):
    """Validate existing evidence only. The next attempt must still fetch and match a live inventory."""
    require_queue_lock(service.store, 'video')
    try:
        return _apply(service, job, held)
    except HubError:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
        raise HubError(CODE, review=True) from exc


def _apply(service, job, held):
    from adapters.ytdlp_highest_v2 import resume_http_stats, preflight_budget, require_clear_selected_formats
    from adapters.ytdlp_whole_v4 import budget_limits
    current = service.store.get(job['job_id'])
    require(current is not None)
    _check_eligibility(current, held)
    require(all(current[k] == job[k] for k in ('payload','result','attempts','lease_owner')))
    require(service.settings.config['max_attempts'] > 1)
    jid, vid = current['job_id'], current['source_id']
    require(str(uuid.UUID(jid)) == jid)
    frame = current['payload']['fifo_v4']
    candidate = service.fifo.candidate(frame['candidate_id'])
    require(candidate['download_job_id'] == jid and not candidate['publication_job_id'] and
            candidate['plan_job_id'] == frame['plan_job_id'] and
            candidate['state'] == ('hold' if held else 'download_queued') and
            (not held or candidate['reason'] == CODE))
    parent = service.store.get(candidate['plan_job_id'])
    prior = current['payload']['whole_replay_plan']
    require(parent['job_type'] == PLAN_JOB and parent['source_id'] == vid and parent['state'] == 'completed'
            and parent['result']['replay_fifo_plan_v4']['plan'] == prior)
    service.fifo.observed_identity(candidate,service._row(vid),service.fifo.policy())
    previous = current['result'][STATE]
    binding = service.resource_binding(current)
    require(previous['state'] == 'acquiring' and previous['binding'] == binding and
            previous['publication_authorized'] is False and previous['human_review'] is False and
            not set(previous).intersection(('source_asset','parts','receipt','delivery_v5')))
    area = service.settings.root / 'media' / jid / 'youtube-whole-v4'
    files = _facts(area)
    failure = _read(area/'download-result.json',262144)
    ticket = _read(area/'ticket.json',524288)
    require(ticket['job_id'] == jid and ticket['binding'] == binding and
            ticket['root'] == str(service.settings.root) and
            (held or ticket['lease_owner'] == current['lease_owner']))
    require(failure['error_code'] == CODE and failure['source_plan'] == binding['source_plan']
            and failure['review'] is True and failure['retryable'] is False)
    ref = failure['metadata_observation']
    official_ref = previous['official_observation']
    info_file = _evidence_file(area,ref,'extractor-observation')
    official_file = _evidence_file(area,official_ref,'official-source')
    require(set(files) == {'download-result.json','ticket.json',info_file.name,official_file.name})
    official = _read(official_file,262144,official_ref)
    obs = _read(info_file,2097152,ref)
    require(official['job_id'] == jid and official['source_id'] == vid and
            official['identity_sha256'] == binding['official_identity_sha256'] and
            official['observed_at'] == official_ref['observed_at'])
    require(obs['version'] == 'youtube-extractor-observation-v4' and obs['job_id'] == jid and
            obs['binding_sha256'] == digest(binding) and obs['media_downloaded'] is False and
            obs['publication_authorized'] is False and obs['human_review'] is False and
            obs['http'] == failure['http'] and obs['http']['response_kinds'].get('media',0) == 0)
    validate_runtime_snapshot(obs['extractor_info'],obs.get('normalization'))
    when = datetime.fromisoformat(obs['recorded_at'].replace('Z','+00:00'))
    require(when.tzinfo is not None and current['created_at']-2 <= when.timestamp() <= time.time()+2)
    fresh = plan_whole_replay(binding['official_raw'],obs['extractor_info'],
                              observed_at=obs['recorded_at'],policy=binding['planning_policy'],now=when.timestamp())
    check_delta(prior,fresh)
    selected = []
    for track in fresh['source_plan_basis']['selected_formats']:
        matches = [v for v in obs['extractor_info']['formats'] if v.get('format_id') == track['format_id']]
        require(len(matches) == 1 and matches[0].get('has_drm') is False)
        selected.append(matches[0])
    require_clear_selected_formats(selected)
    usage = resume_http_stats(service.store,current,binding,area)
    require(usage['requests'] > 0 and usage['requests'] == failure['http']['requests'])
    revised = deepcopy(current)
    payload = revised['payload']
    payload['whole_replay_plan'] = fresh
    payload['whole_replay_plan_sha256'] = payload['fifo_v4']['plan_sha256'] = digest(fresh)
    if 'direct_replay' in payload:
        from .rolling_replay import strategy
        payload['direct_replay']=strategy(fresh)
        require(payload['direct_replay'] is not None)
    new_binding = service.resource_binding(revised)
    reserve = (payload.get('direct_replay') or {}).get('free_bytes',fresh['whole_budget']['required_free_bytes'])
    require(shutil.disk_usage(area).free >= reserve)
    remaining = new_binding['source_plan']['max_http_requests'] - usage['requests']
    require(remaining > 0)
    preflight_budget(service.store,new_binding,remaining,limits_function=budget_limits,request_cap=20000)
    marker = {'job_id':jid,'source_id':vid,'previous':current['result'],'previous_state':current['state'],
              'attempts':current['attempts'],'observed_at':obs['recorded_at'],'cause':CODE,
              'failure_sha256':digest(failure),'observation':ref,'binding_sha256':digest(new_binding),
              'old_plan':digest(prior),'new_plan':digest(fresh),'requests':usage['requests'],
              'previous_bytes':usage['response_bytes'],'publication_authorized':False}
    result = {KEY:marker}
    with service.store.transaction() as db:
        stored = db.execute('SELECT * FROM jobs WHERE job_id=?',(jid,)).fetchone()
        _check_eligibility({**dict(stored),'result':json.loads(stored['result'])},held)
        require(stored['payload'] == encode(current['payload']) and stored['result'] == encode(current['result'])
                and stored['lease_owner'] == current['lease_owner'] and stored['attempts'] == current['attempts'])
        active = db.execute('SELECT * FROM replay_fifo_v4 WHERE candidate_id=?',(candidate['candidate_id'],)).fetchone()
        require(active and dict(active) == {**candidate,'source_payload':encode(candidate['source_payload'])})
        require(db.execute("SELECT 1 FROM jobs WHERE job_id=? AND state='completed' AND result=?",
                           (parent['job_id'], encode(parent['result']))).fetchone())
        require(db.execute("SELECT count(*) FROM replay_fifo_dispatches_v4 WHERE candidate_id=? AND job_id=?",
                           (candidate['candidate_id'],jid)).fetchone()[0] == 1)
        require(not db.execute('SELECT 1 FROM audit WHERE target=? AND action=?',(jid,KEY)).fetchone())
        require(not db.execute("SELECT 1 FROM source_tombstones WHERE source_platform='youtube' AND source_id=?",(vid,)).fetchone())
        require(not db.execute("SELECT 1 FROM publications WHERE source_platform='youtube' AND source_id=?",(vid,)).fetchone())
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='replay_part_groups_v5'").fetchone():
            require(not db.execute('SELECT 1 FROM replay_part_groups_v5 WHERE source_id=?',(vid,)).fetchone())
        require(not service.fifo._existing(db,vid,except_jobs=(parent['job_id'],jid)))
        require(not db.execute("SELECT 1 FROM pipelines WHERE name='video' AND paused<>0").fetchone())
        require(not db.execute("SELECT 1 FROM youtube_acquisition_access WHERE paused<>0").fetchone())
        counters = db.execute("SELECT count(*),sum(units),sum(state='done') FROM api_calls WHERE provider=? AND job_id=?",
                              (usage['provider'],jid)).fetchone()
        require(tuple(counters) == (usage['requests'],)*3)
        require(files == _facts(area) and shutil.disk_usage(area).free >= reserve)
        now = time.time()
        if held:
            require(db.execute("""UPDATE jobs SET payload=?,result=?,state='retry_scheduled',
                        stage='youtube_inventory_replanned',error_code=NULL,updated_at=?,next_run=?
                        WHERE job_id=? AND state='awaiting_review' AND attempts=1 AND error_code=?""",
                        (encode(payload),encode(result),now,now,jid,CODE)).rowcount == 1)
            require(db.execute("""UPDATE replay_fifo_v4 SET state='download_queued',reason=NULL,updated_at=?
                        WHERE candidate_id=? AND download_job_id=? AND state='hold' AND reason=?""",
                        (now,candidate['candidate_id'],jid,CODE)).rowcount == 1)
        else:
            require(db.execute("""UPDATE jobs SET payload=?,result=?,stage='youtube_inventory_replanned',updated_at=?
                        WHERE job_id=? AND state='processing' AND attempts=1 AND lease_owner=? AND lease_until>?""",
                        (encode(payload),encode(result),now,jid,current['lease_owner'],now)).rowcount == 1)
        note = {'revision':digest(marker),'before':marker['old_plan'],'after':marker['new_plan'],
                'previous_error':CODE,'requests_retained':usage['requests'],'new_dispatches':0}
        db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                   (now,'maintenance' if held else 'worker:replay-acquisition',KEY,jid,encode(note)))
    if not held:
        job.update(payload=payload,result=result,stage='youtube_inventory_replanned')
    return service.store.get(jid)
