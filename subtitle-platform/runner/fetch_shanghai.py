#!/usr/bin/env python3
"""Shanghai fetcher: download a claimed job's video, extract audio, send to SV, clean up."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = 'https://example-env.api.tcloudbasegateway.com/v1/rdb/rest/rpc/st_cloud_worker_call'
INGEST = os.environ.get('SUBTITLE_INGEST_URL', 'http://ingest.example.invalid:18081/ingest')
ROOT = '/root/subtitle-work'


def load_env(path='/root/subtitle/secrets.env'):
    env = {}
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if line and '=' in line:
            k, v = line.split('=', 1)
            env[k] = v
    return env


def rpc(payload, timeout=60):
    req = urllib.request.Request(API, data=json.dumps(payload).encode(), method='POST',
                                 headers={'Authorization': 'Bearer ' + ENV['SUBTITLE_PLATFORM_GATEWAY_KEY'],
                                          'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def send_audio(job, claim, audio):
    import base64
    fields = ('job_id', 'lease_id', 'state', 'sha256', 'byte_size', 'source_expires_at',
              'max_video_seconds', 'max_text_requests', 'max_secondary_requests',
              'authorization_scope', 'workflow_version')
    compact = {k: claim[k] for k in fields if k in claim}
    compact['handoff'] = 'verified-audio-v1'
    encoded = base64.b64encode(json.dumps(compact,separators=(',', ':')).encode()).decode()
    if len(encoded) > 4096:
        raise ValueError('handoff_metadata_oversized')
    with open(audio, 'rb') as f:
        data = f.read(60*1024*1024+1)
    if not 0 < len(data) <= 60*1024*1024:
        raise ValueError('handoff_audio_size')
    headers = {'Content-Type':'audio/mpeg', 'X-Token':ENV['SUBTITLE_INGEST_TOKEN'],
               'X-Job-Id':job, 'X-Claim':encoded, 'X-Source-Sha256':claim['sha256'],
               'X-Audio-Sha256':hashlib.sha256(data).hexdigest()}
    print(json.dumps({'event':'handoff_start','job':job,'header_bytes':len(encoded),'audio_bytes':len(data)}),flush=True)
    try:
        req = urllib.request.Request(INGEST,data=data,headers=headers,method='POST')
        with urllib.request.urlopen(req,timeout=3600) as response:
            result=json.load(response)
        if result.get('state')!='processed' or result.get('code')!=0:
            raise RuntimeError('ingest_worker_failed')
    except Exception as error:
        print(json.dumps({'event':'handoff_failed','job':job,'error':type(error).__name__,
                          'http_status':getattr(error,'code',None)}),flush=True)
        raise
    print(json.dumps({'event':'ingested','job':job,'state':'processed'}),flush=True)


def main():
    global ENV
    job = sys.argv[1]
    ENV = load_env()
    claim = rpc({'p_key': ENV['SUBTITLE_PLATFORM_TOKEN'], 'p_action': 'claim', 'p_job': job,
                 'p_payload': {'workflow_version': 'per-job-v1'}})
    print(json.dumps({'event': 'claimed', 'state': claim.get('state'), 'sources': len(claim.get('sources') or [])}), flush=True)
    if claim.get('state') != 'running':
        return 1
    work = os.path.join(ROOT, job)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    source = os.path.join(work, 'source.media')
    digest = hashlib.sha256()
    total = 0
    for index, item in enumerate(claim['sources']):
        req = urllib.request.Request(item['url'], headers={'Accept-Encoding': 'identity'}, method='GET')
        with urllib.request.urlopen(req, timeout=300) as r, open(source, 'ab') as out:
            count = 0
            while True:
                block = r.read(1024 ** 2)
                if not block:
                    break
                out.write(block)
                digest.update(block)
                count += len(block)
                total += len(block)
            if count != item['byte_size']:
                raise SystemExit('chunk_mismatch %d %d %d' % (index, count, item['byte_size']))
    if total != claim['byte_size'] or digest.hexdigest() != claim['sha256']:
        raise SystemExit('source_hash_mismatch')
    audio = os.path.join(work, 'audio.mp3')
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', source, '-vn', '-ac', '1', '-ar', '16000',
                    '-b:a', '64k', audio], check=True)
    send_audio(job,claim,audio)
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == '__main__':
    ENV = {}
    raise SystemExit(main())
