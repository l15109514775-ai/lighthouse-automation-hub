"""Consume authorized OA drafts, reviewed publications and dynamic posts."""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import re
import stat
import tempfile
import urllib.error
import shutil
import subprocess
import time
from urllib.parse import urlsplit
import urllib.request
import uuid

from services.hub.locks import resource_guard
from services.hub.errors import HubError

ROOT = Path('/opt/lighthouse-hub')
STATE = ROOT / 'data/oa-drafts'
HOST = os.environ['OA_GATEWAY_HOST']
UID = os.environ['OA_TARGET_UID']
CHUNK = 4194304
QUEUE_POLL_SECONDS = 4 * 60 * 60
LANES = {
    'draft': ({}, 'processing', 'needs_check', ('saved','needs_check')),
    'dynamic': ({'dynamic': True}, 'processing', 'unknown', ('published','unknown','blocked')),
    'review': ({'review': True}, 'publishing', 'unknown', ('submitted','unknown','blocked')),
}


def sync_dir(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def durable(path, data):
    """Persist a complete marker before the next external action."""
    if path.parent.resolve()!=path.parent or path.is_symlink() or path.exists():
        raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data.encode('utf8'))
            temp.flush()
            os.fsync(temp.fileno())
        os.link(temp.name, path)
        sync_dir(path.parent)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def journal(lane):
    if lane not in LANES or STATE.resolve()!=STATE:
        raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
    return STATE/('claim-'+lane+'.json')


def finish_intent(lane,attempt):
    path=journal(lane)
    if path.is_symlink() or path.read_text('utf8')!=attempt:
        raise HubError('OA_CLAIM_INTENT_MISMATCH', review=True)
    path.unlink()
    sync_dir(STATE)


def _canonical_id(value):
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _require_no_pending(lane):
    """Before every new claim the lane settles all its local pending markers."""
    parent = STATE / 'dynamic' if lane == 'dynamic' else STATE
    if parent.is_symlink():
        raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
    if lane == 'dynamic' and not parent.exists():
        return
    marker = {'dynamic': 'pending', 'draft': 'pending.json', 'review': 'publication-pending.json'}[lane]
    for folder in parent.iterdir():
        if folder.is_symlink():
            raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
        if folder.is_dir() and ((folder / marker).exists() or (folder / marker).is_symlink()):
            raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)


def claim(lane):
    options=LANES[lane][0]
    attempt=str(uuid.uuid4())
    durable(journal(lane),attempt)
    value=rpc('claim',attempt,**options)
    if value=={} or (lane=='review' and value is None):
        finish_intent(lane,attempt)
        return attempt,None
    if not isinstance(value,dict) or not _canonical_id(value.get('id')):
        raise HubError('OA_CLAIM_RESULT_INVALID', review=True)
    return attempt,value


def reconcile_claim(lane):
    """A response may have been lost. Never repeat a claim to discover its result."""
    path=journal(lane)
    if path.is_symlink():
        raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
    if not path.exists():
        return False
    attempt=path.read_text('utf8')
    if not _canonical_id(attempt):
        raise HubError('OA_CLAIM_INTENT_MISMATCH', review=True)
    options,active,unconfirmed,terminal=LANES[lane]
    receipt=rpc('lookup_attempt',attempt,**options)
    # Migration 074 records a committed empty poll in the same transaction.
    # A missing, stale or contradictory receipt cannot release an intent.
    if receipt == {'state': 'empty', 'lane': lane, 'attempt': attempt}:
        _require_no_pending(lane)
        finish_intent(lane, attempt)
        return False  # the scheduled cycle may proceed with a fresh attempt
    if (not isinstance(receipt,dict) or receipt.get('attempt')!=attempt or
            receipt.get('state') not in (*terminal,active) or
            not _canonical_id(receipt.get('id'))):
        raise HubError('OA_CLAIM_LOOKUP_UNRESOLVED', review=True)
    ident=receipt['id']
    folder=(STATE/'dynamic' if lane=='dynamic' else STATE)/ident
    marker=folder/{'dynamic':'pending','draft':'pending.json','review':'publication-pending.json'}[lane]
    if folder.resolve()!=folder or marker.is_symlink():
        raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
    if marker.exists():
        # A crash after writing pending but before retiring the claim intent.
        # Let the ordinary durable receipt path handle this on the next pass.
        raw=marker.read_text('utf8')
        if (lane=='draft' and json.loads(raw)!={'id':ident,'attempt':attempt}) or (lane!='draft' and raw!=attempt):
            raise HubError('OA_CLAIM_INTENT_MISMATCH', review=True)
        if receipt['state']!=active:
            raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
        finish_intent(lane,attempt)
        return False
    if receipt['state']==active:
        # No browser action is possible before the pending marker is durable
        # and finish_intent has completed. Never manufacture a positive result.
        sentinels={'draft':('saved.json','reported.json'),'dynamic':('intent','url','reported'),
                   'review':('submit-intent','submitted.json','publication-reported.json')}
        if any((folder/name).exists() or (folder/name).is_symlink() for name in sentinels[lane]):
            raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
        rpc(unconfirmed,attempt,ident,**options)
    finish_intent(lane,attempt)
    return True



class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


http = urllib.request.build_opener(NoRedirect())


def rpc(action, attempt, job=None, *, review=False, dynamic=False, data=None):
    token = Path('/run/secrets/oa-draft-worker').read_text().strip()
    gateway = Path('/run/secrets/oa-gateway').read_text().strip()
    body = {'p_key':token, 'p_action':action, 'p_attempt':attempt, 'p_id':job}
    endpoint = 'st_submission_worker' if review else 'st_draft_worker_custom'
    if dynamic:
        endpoint = 'st_dynamic_worker'
    if review or dynamic:
        body['p_data'] = data
    req = urllib.request.Request('https://'+HOST+'/v1/rdb/rest/rpc/'+endpoint,
        data=json.dumps(body).encode(), headers={'Content-Type':'application/json','Authorization':'Bearer '+gateway})
    with http.open(req,timeout=20) as response:
        return json.load(response)


def receive(job, folder):
    size = job['bytes']
    links = job['links']
    if not 0 < size <= 1073741824 or len(links)!=(size+CHUNK-1)//CHUNK:
        raise ValueError('invalid_size')
    if shutil.disk_usage(folder).free < size + 15_000_000_000:
        raise ValueError('disk_low')
    name = str(uuid.UUID(job['id']))+'.mp4'
    digest = hashlib.sha256()
    with (folder/name).open('xb') as output:
        for i,link in enumerate(links):
            url=urlsplit(link)
            expected='/v1/storages/object/sign/subtitle-deliveries/'+job['path']+'/part-'+str(i).zfill(4)
            if url.scheme!='https' or url.netloc!=HOST or url.path!=expected or url.fragment:
                raise ValueError('invalid_source')
            count=min(CHUNK,size-i*CHUNK)
            relay = ROOT / "data/oa-drafts/relay.sock"
            if relay.is_socket():
                with socket.socket(socket.AF_UNIX) as conn:
                    conn.settimeout(95)
                    conn.connect(str(relay))
                    conn.sendall(json.dumps({"url":link,"size":count}).encode()+b"\n")
                    conn.shutdown(socket.SHUT_WR)
                    with conn.makefile("rb") as stream:
                        data = stream.read(count+1)
            else:
                with http.open(link,timeout=90) as response:
                    data=response.read(count+1)
            if len(data)!=count:
                raise ValueError('incomplete_part')
            output.write(data)
            digest.update(data)
    if digest.hexdigest()!=job['sha256']:
        raise ValueError('integrity_mismatch')
    return name


def dynamic_cycle():
    if reconcile_claim('dynamic'):
        return 'inspect'
    storage = STATE/'dynamic'
    storage.mkdir(exist_ok=True, mode=0o700)
    def settle(folder):
        url_file = folder/'url'
        url = url_file.read_text() if url_file.exists() else None
        state = 'published' if url else ('unknown' if (folder/'intent').exists() else 'blocked')
        marker = folder/'pending'
        rpc(state, marker.read_text(), folder.name, dynamic=True, data=url)
        marker.rename(folder/'reported')
        for picture in folder.glob('[0-8].jpg'):
            picture.unlink()
        return state
    inspection = False
    for marker in storage.glob('*/pending'):
        if settle(marker.parent) != 'published':
            inspection = True
    attempt,job = claim('dynamic')
    if not job:
        return 'inspect' if inspection else None
    folder = storage/str(uuid.UUID(job['id']))
    folder.mkdir(mode=0o700)
    durable(folder/'pending',attempt)
    finish_intent('dynamic',attempt)
    try:
        hashes = []
        for index, encoded in enumerate(job['images']):
            picture = base64.b64decode(encoded, validate=True)
            (folder/f'{index}.jpg').write_bytes(picture)
            hashes.append(hashlib.sha256(picture).hexdigest())
        spec = dict(uid=UID, caption=job['caption'], images=hashes)
        (folder/'draft.json').write_text(json.dumps(spec))
        browser(folder, 'dynamic')
    finally:
        if settle(folder) != 'published':
            inspection = True
    if inspection:
        return 'inspect'




def _evidence_bytes(file, limit):
    if file.resolve() != file:
        raise ValueError('unexpected link')
    fd = os.open(file, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise ValueError('unexpected receipt')
        buf = stream.read(limit + 1)
        if len(buf) != info.st_size:
            raise ValueError('incomplete receipt')
        return buf


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate receipt key')
    return obj


def submission_receipt(folder, attempt):
    """Only a bound, atomic V2 receipt may settle a reviewed submission."""
    def proof(name):
        return json.loads(_evidence_bytes(folder / name, 8192), object_pairs_hook=_unique_object)

    try:
        saved = proof('saved.json')
        sent = proof('submitted.json')
        intent = proof('submit-intent')
        revision = hashlib.sha256(_evidence_bytes(folder / 'review.jpg', 2_000_000)).hexdigest()
        draft_id, sha, bvid = sent['draftId'], sent['sha256'], sent['bvid']
        if (not _canonical_id(attempt) or not _canonical_id(folder.name)
                or sent['version'] != 2 or saved['version'] != 2
                or intent != dict(attempt=attempt, revision=revision, version=2)
                or sent['attempt'] != attempt or sent['revision'] != revision
                or sent['uid'] != UID or saved['uid'] != UID
                or sent['id'] != folder.name or saved['id'] != folder.name
                or saved['state'] != 'saved' or sent['state'] != 'submitted'
                or sent['publiclyVerified'] is not False
                or not re.fullmatch('[1-9][0-9]{0,17}', draft_id) or saved['draftId'] != draft_id
                or not re.fullmatch('[a-f0-9]{64}', sha) or saved['sha256'] != sha
                or (bvid is not None and not re.fullmatch('BV[A-Za-z0-9]{10}', bvid))):
            raise ValueError('inconsistent proof')
        return dict(version=2, revision=revision, draft_id=draft_id, sha256=sha, bvid=bvid)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True) from None


def settle_review(marker):
    """Keep the pending file on any uncertain or conflicting acknowledgement."""
    folder = marker.parent
    if folder.parent != STATE or not _canonical_id(folder.name) or folder.resolve() != folder:
        raise HubError('OA_CLAIM_PATH_CONFLICT', review=True)
    attempt = _evidence_bytes(marker, 36).decode('ascii')
    reported = folder / 'publication-reported.json'
    if (not _canonical_id(attempt) or os.path.lexists(reported)
            or any((folder / k).is_symlink() for k in ('submit-intent', 'submitted.json'))):
        raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
    if os.path.lexists(folder / 'submitted.json'):
        evidence = submission_receipt(folder, attempt)
        reply = rpc('submitted_v2', attempt, folder.name, review=True,
                    data=json.dumps(evidence, separators=(',', ':')))
        if reply != {'state': 'submitted', 'bvid': evidence['bvid']}:
            raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
        state = 'submitted'
    else:
        state = 'unknown' if os.path.lexists(folder / 'submit-intent') else 'blocked'
        if rpc(state, attempt, folder.name, review=True) != {}:
            raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
    marker.rename(reported)
    sync_dir(folder)
    return state

def reviewed_cycle():
    if reconcile_claim('review'):
        return 'inspect'
    outcome = None
    # Settle durable receipts before classifying a lost reservation as unknown.
    for marker in STATE.glob('*/publication-pending.json'):
        if settle_review(marker) != 'submitted':
            outcome = 'inspect'
    rpc('recover', str(uuid.uuid4()), review=True)
    attempt,job = claim('review')
    if job:
        folder = STATE / str(uuid.UUID(job['id']))
        marker = folder/'publication-pending.json'
        if any(os.path.lexists(folder / p) for p in ('submitted.json','submit-intent','publication-reported.json')):
            raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
        durable(marker,attempt)
        finish_intent("review",attempt)
        try:
            browser(folder, 'publish', job['revision'])
        finally:
            if settle_review(marker) != 'submitted':
                outcome = 'inspect'
    for marker in STATE.glob('*/preview-request'):
        folder = marker.parent
        if not (folder/'reported.json').exists() or not (folder/'saved.json').exists():
            continue
        report = json.loads((folder/'reported.json').read_text())
        image = folder/'review.jpg'
        if not image.exists():
            try:
                browser(folder, 'preview')
            except (subprocess.SubprocessError, OSError):
                marker.rename(folder/'preview-blocked')
                outcome = 'inspect'
                print('preview requires inspection',folder.name,flush=True)
                continue
        try:
            if (not _canonical_id(folder.name) or folder.resolve() != folder
                    or report.get('id') != folder.name or not _canonical_id(report.get('attempt'))):
                raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True)
            rpc('preview', report['attempt'], folder.name, review=True,
                data=base64.b64encode(_evidence_bytes(image, 2_000_000)).decode())
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 409):
                raise
            # The server refused this screenshot. Keep its evidence, do not
            # publish or resend, and let other independently owned rows run.
            if os.path.lexists(folder / 'preview-blocked'):
                raise HubError('OA_CLAIM_RECEIPT_CONFLICT', review=True) from None
            marker.rename(folder / 'preview-blocked')
            print('oa preview rejected',folder.name,exc.code,flush=True)
            outcome = 'inspect'
            continue
        marker.rename(folder/'preview-delivered')
    return outcome


def browser(folder, mode, *args):
    subprocess.run(['node','adapters/oa_private_draft.mjs',str(folder),mode,*args],
                   cwd=ROOT,check=True,timeout=240,stdout=subprocess.DEVNULL)


def cycle():
    if reconcile_claim("draft"):
        return "inspect"
    inspection = False
    # Before polling, settle local outcomes from any previous process exit.
    for marker in STATE.glob('*/pending.json'):
        record=json.loads(marker.read_text())
        folder=marker.parent
        outcome='saved' if (folder/'saved.json').is_file() else 'needs_check'
        rpc(outcome,record['attempt'],record['id'])
        if outcome == 'needs_check':
            inspection = True
        marker.rename(folder/'reported.json')
    # Remove only media with a saved receipt and an acknowledged outcome.
    for receipt in STATE.glob("*/saved.json"):
        folder = receipt.parent
        if folder.is_symlink() or receipt.is_symlink() or not (folder/"reported.json").is_file():
            continue
        record = json.loads(receipt.read_text())
        job_id = str(uuid.UUID(folder.name))
        if record.get("id") != job_id or record.get("state") != "saved":
            raise ValueError("invalid_saved_receipt")
        media = folder/(job_id+".mp4")
        if media.is_symlink():
            raise ValueError("unsafe_media_path")
        if media.is_file():
            media.unlink()
    attempt,job=claim('draft')
    if not job:
        return 'inspect' if inspection else None
    job_id=str(uuid.UUID(job['id']))
    folder=STATE/job_id
    folder.mkdir(mode=0o700)
    (folder/'preview-request').touch()
    marker=folder/'pending.json'
    durable(marker,json.dumps({'id':job_id,'attempt':attempt}))
    finish_intent('draft',attempt)
    try:
        if job.get('cover'):
            cover = base64.b64decode(''.join(job['cover'].split()), validate=True)
            if hashlib.sha256(cover).hexdigest() != job['cover_hash']:
                raise ValueError('cover_hash_mismatch')
            (folder/'oa-cover.jpg').write_bytes(cover)
        name=receive(job,folder)
        # receive() verified the bytes before we pass their identity to the browser.
        spec = dict(id=job_id, uid=UID, filename=name, bytes=job['bytes'], sha256=job['sha256'],
                    title=job['title'], description=job['description'], source=job['source'],
                    tags=job.get('tags'), cover_hash=job.get('cover_hash'))
        durable(folder/'draft.json',json.dumps(spec))
        subprocess.run(['node','adapters/oa_private_draft.mjs',str(folder)],cwd=ROOT,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=3900)
    except Exception as exc:
        print('draft requires inspection',job_id,type(exc).__name__,flush=True)
    state='saved' if (folder/'saved.json').is_file() else 'needs_check'
    rpc(state,attempt,job_id)
    marker.rename(folder/'reported.json')
    if state=='saved':
        (folder/(job_id+'.mp4')).unlink()
    if inspection or state == 'needs_check':
        return 'inspect'



def check_selected(lane, identifier, revision):
    """One final read under the existing worker identity, never a claim or retry."""
    if lane not in ('review', 'dynamic') or not _canonical_id(identifier):
        return False
    if lane == 'review':
        if not re.fullmatch('[0-9a-f]{64}', revision):
            return False
        folder, pending = STATE / identifier, 'publication-pending.json'
    else:
        if revision:
            return False
        folder, pending = STATE / 'dynamic' / identifier, 'pending'
    marker = folder / pending
    if folder.resolve() != folder or marker.is_symlink() or not marker.is_file() or marker.stat().st_size != 36:
        return False
    attempt = marker.read_text('ascii')
    if not _canonical_id(attempt):
        return False
    result = rpc('check_publish', attempt, identifier, **LANES[lane][0], data=revision or None)
    return (type(result) is dict and set(result) == {'allowed'} and result['allowed'] is True
            and not marker.is_symlink() and marker.read_text('ascii') == attempt)


def health_signal(lane, started, state, code):
    """Bounded local evidence only. A telemetry failure must never replay an action."""
    path = STATE / ('health-' + lane + '.json')
    try:
        if STATE.resolve() != STATE or path.is_symlink():
            raise ValueError('unsafe path')
        last = None
        if path.exists():
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 1024:
                raise ValueError('invalid signal file')
            try:
                prev = json.loads(path.read_bytes())
                if isinstance(prev, dict) and prev.get('lane') == lane:
                    at = prev.get('last_success_at')
                    if type(at) is int and 0 < at <= started:
                        last = at
            except (ValueError, RecursionError):
                print('oa', lane, 'OA_PREVIOUS_SAMPLE_INVALID', flush=True)
        end = None if state == 'running' else int(time.time())
        sample = dict(version=1, lane=lane, started_at=started, finished_at=end,
                      last_success_at=end if state == 'succeeded' else last, state=state, code=code)
        with tempfile.NamedTemporaryFile(dir=STATE, delete=False) as tmp:
            try:
                tmp.write(json.dumps(sample, allow_nan=False).encode('ascii'))
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, path)
                sync_dir(STATE)
            finally:
                tmp.close()
                Path(tmp.name).unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError):
        print('oa', lane, 'OA_HEALTH_WRITE_FAILED', flush=True)


def failure_signal(exc):
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
        return 'auth_failed', 'AUTH'
    if isinstance(exc, HubError) and exc.code.startswith('OA_CLAIM_'):
        return 'unresolved', 'INTENT'
    if isinstance(exc, (TimeoutError, ConnectionError, urllib.error.URLError)):
        return 'failed', 'TRANSPORT'
    return 'failed', 'INTERNAL'

def run_cycles():
    # A failed channel may not skip other independently authorized work.
    for lane,consume in (('dynamic',dynamic_cycle),('draft',cycle),('review',reviewed_cycle)):
        started = int(time.time())
        health_signal(lane, started, 'running', 'NONE')
        try:
            outcome = consume()
        except Exception as exc:
            state, code = failure_signal(exc)
            print('oa', lane, exc.code if isinstance(exc, HubError) else type(exc).__name__, flush=True)
        else:
            state, code = ('unresolved', 'RECEIPT') if outcome == 'inspect' else ('succeeded', 'NONE')
        health_signal(lane, started, state, code)


def run():
    # Align to the existing UTC+8 four-hour slots without extra idle RPCs.
    while True:
        next_poll = (int(time.time()) // QUEUE_POLL_SECONDS + 1) * QUEUE_POLL_SECONDS
        while time.time() < next_poll:
            time.sleep(max(0, next_poll-time.time()))
        while True:
            try:
                with resource_guard(ROOT/'data/locks/video',ROOT/'data/locks/bilibili-video-profile'):
                    run_cycles()
            except HubError as exc:
                if exc.code=='HEAVY_RESOURCE_BUSY':
                    time.sleep(60)
                    continue
                print('oa lock',exc.code,flush=True)
            break


if __name__=='__main__':
    os.umask(0o077)
    STATE.mkdir(mode=0o700,exist_ok=True)
    run()
