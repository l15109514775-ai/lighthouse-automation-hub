"""Consume only owner-authorized OA draft requests. No public submission action."""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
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
    for marker in storage.glob('*/pending'):
        settle(marker.parent)
    attempt = str(uuid.uuid4())
    job = rpc('claim', attempt, dynamic=True)
    if not job:
        return
    folder = storage/str(uuid.UUID(job['id']))
    folder.mkdir(mode=0o700)
    (folder/'pending').write_text(attempt)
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
        settle(folder)



def reviewed_cycle():
    attempt = str(uuid.uuid4())
    # Settle durable receipts before classifying a lost reservation as unknown.
    for marker in STATE.glob('*/publication-pending.json'):
        folder = marker.parent
        status = publication_status(folder)
        rpc(status, marker.read_text(), str(uuid.UUID(folder.name)), review=True)
        marker.rename(folder/'publication-reported.json')
    rpc('recover', attempt, review=True)
    job = rpc('claim', attempt, review=True)
    if job:
        folder = STATE / str(uuid.UUID(job['id']))
        marker = folder/'publication-pending.json'
        marker.write_text(attempt)
        try:
            browser(folder, 'publish', job['revision'])
        finally:
            rpc(publication_status(folder), attempt, job['id'], review=True)
            marker.rename(folder/'publication-reported.json')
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
                print('preview requires inspection',folder.name,flush=True)
                continue
        rpc('preview', report['attempt'], report['id'], review=True,
            data=base64.b64encode(image.read_bytes()).decode())
        marker.rename(folder/'preview-delivered')


def publication_status(folder):
    if (folder/'submitted.json').is_file():
        return 'submitted'
    return 'unknown' if (folder/'submit-intent').exists() else 'blocked'


def browser(folder, mode, *args):
    subprocess.run(['node','adapters/oa_private_draft.mjs',str(folder),mode,*args],
                   cwd=ROOT,check=True,timeout=240,stdout=subprocess.DEVNULL)


def cycle():
    # Before polling, settle local outcomes from any previous process exit.
    for marker in STATE.glob('*/pending.json'):
        record=json.loads(marker.read_text())
        folder=marker.parent
        outcome='saved' if (folder/'saved.json').is_file() else 'needs_check'
        rpc(outcome,record['attempt'],record['id'])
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
    attempt=str(uuid.uuid4())
    job=rpc('claim',attempt)
    if not job:
        return
    job_id=str(uuid.UUID(job['id']))
    folder=STATE/job_id
    folder.mkdir(mode=0o700)
    (folder/'preview-request').touch()
    marker=folder/'pending.json'
    marker.write_text(json.dumps({'id':job_id,'attempt':attempt}))
    try:
        if job.get('cover'):
            cover = base64.b64decode(''.join(job['cover'].split()), validate=True)
            if hashlib.sha256(cover).hexdigest() != job['cover_hash']:
                raise ValueError('cover_hash_mismatch')
            (folder/'oa-cover.jpg').write_bytes(cover)
        name=receive(job,folder)
        (folder/'draft.json').write_text(json.dumps({'id':job_id,'uid':UID,'filename':name,'title':job['title'],'description':job['description'],'source':job['source'],'tags':job.get('tags'),'cover_hash':job.get('cover_hash')}))
        subprocess.run(['node','adapters/oa_private_draft.mjs',str(folder)],cwd=ROOT,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=3900)
    except Exception as exc:
        print('draft requires inspection',job_id,type(exc).__name__,flush=True)
    state='saved' if (folder/'saved.json').is_file() else 'needs_check'
    rpc(state,attempt,job_id)
    marker.rename(folder/'reported.json')
    if state=='saved':
        (folder/(job_id+'.mp4')).unlink()


if __name__=='__main__':
    os.umask(0o077)
    STATE.mkdir(mode=0o700,exist_ok=True)
    while True:
        try:
            with resource_guard(ROOT/'data/locks/video',ROOT/'data/locks/bilibili-video-profile'):
                dynamic_cycle()
                cycle()
                reviewed_cycle()
        except HubError as exc:
            if exc.code!='HEAVY_RESOURCE_BUSY': print('worker',exc.code,flush=True)
        except Exception as exc:
            print('worker',type(exc).__name__,flush=True)
        time.sleep(120)
