#!/usr/bin/python3 -IB
"""One-way delivery of bounded OA event evidence. No credential or task payloads."""
import contextlib
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

ACCOUNT = 'oa-summary'
COMMAND = 'deliver-oa-health-v1'
TRANSPORT = 'oa-event-v1'
SOCKET = '/run/lighthouse-oa-ingest.sock'
RECORD = Path('/var/lib/lighthouse-oa-health/shanghai.json')
SENDER = Path('/etc/lighthouse-oa-send')
LIMIT = 2048
PERIOD = {'subtitle': 14400, 'cleanup': 43200}
STATES = ('sleeping', 'due', 'failed', 'repeated_failure', 'overdue', 'inactive',
          'no_sample', 'no_evidence', 'sample_stale', 'unverified')
PHASES = {('ok', 'verified'), ('not_started', 'not_started'), ('failed', 'not_started'),
          ('ok', 'failed'), ('ok', 'deadline'), ('ok', 'batch_limit'), ('ok', 'unconfirmed'),
          ('ok', 'blocked'), ('ok', 'deferred')}
LANE_KEYS = ('period_seconds', 'sampled_at', 'last_observed_at', 'last_failure_at', 'failed_slots', 'state')
BASE_KEYS = {'version', 'transport', 'read_only', 'as_of', 'checks'}


def require(value):
    if not value:
        raise ValueError('OA_STATUS_INVALID')


def unique(items):
    result = dict(items)
    require(len(result) == len(items))
    return result


def encode(doc):
    return json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def pack(report):
    """Project anew. Extra attributes and upstream messages never cross the host boundary."""
    require(report['version'] == 'oa-health-v1' and report['read_only'] is True)
    doc = {'version': 'oa-health-v1', 'transport': TRANSPORT, 'read_only': True,
           'as_of': report['as_of'], 'checks': {}}
    if report.get('code') == 'OA_JOURNAL_UNAVAILABLE':
        doc['code'] = report['code']
    else:
        require(report.get('code') is None)
    for name in PERIOD:
        source = report['checks'][name]
        item = {k: source[k] for k in LANE_KEYS}
        if name == 'cleanup' and 'last_pass' in source:
            item['last_pass'] = {k: source['last_pass'][k] for k in ('at', 'retention', 'objects')}
        doc['checks'][name] = item
    return encode(doc)


def validate(raw, now, *, previous=False):
    require(0 < len(raw) <= LIMIT)
    doc = json.loads(raw.decode('ascii'), object_pairs_hook=unique)
    require(isinstance(doc, dict) and set(doc) in (BASE_KEYS, BASE_KEYS | {'code'}))
    require(doc['version'] == 'oa-health-v1' and doc['transport'] == TRANSPORT and doc['read_only'] is True)
    require('code' not in doc or doc['code'] == 'OA_JOURNAL_UNAVAILABLE')
    at = doc['as_of']
    require(type(at) is int and 0 < at <= now + 5 and (previous or now - at <= 120))
    require(isinstance(doc['checks'], dict) and doc['checks'].keys() == PERIOD.keys())
    for name, period in PERIOD.items():
        item = doc['checks'][name]
        fields = set(LANE_KEYS)
        if name == 'cleanup' and 'last_pass' in item:
            fields.add('last_pass')
        require(isinstance(item, dict) and item.keys() == fields)
        require(type(item['period_seconds']) is int and item['period_seconds'] == period)
        n, state = item['failed_slots'], item['state']
        require(type(n) is int and 0 <= n <= 2048 and state in STATES)
        sample = item['sampled_at']
        require(sample is None or type(sample) is int and 0 < sample <= at)
        for key in ('last_observed_at','last_failure_at'):
            t = item[key]
            require(t is None or type(t) is int and 0 < t <= (sample or 0))
        good, bad = item['last_observed_at'] or 0, item['last_failure_at'] or 0
        if state in ('sleeping','due'):
            require(good > bad and not n)
        if state in ('failed','repeated_failure'):
            require(bad and bad >= good and n and (n == 1) == (state == 'failed'))
        if state == 'no_sample':
            require(not sample and not n)
        if 'last_pass' in item:
            phase = item['last_pass']
            require(isinstance(phase, dict) and phase.keys() == {'at','retention','objects'})
            observed = phase['at']
            require(type(observed) is int and 0 < observed <= (sample or 0))
            require((phase['retention'],phase['objects']) in PHASES)
            if phase['objects'] == 'verified':
                require(observed == good)
            elif phase['objects'] in ('failed','not_started'):
                require(observed == bad)
            else:
                require(state == 'unverified')
    require(encode(doc) == raw)
    return doc


def acknowledge(raw):
    return b'OK ' + hashlib.sha256(raw).hexdigest().encode('ascii') + b'\n'


def record(raw, now, path=RECORD):
    """Single monotonic record. Never accept a caller-provided path over the wire."""
    import fcntl
    doc = validate(raw, now)
    require(path.parent.resolve() == path.parent)
    st = path.parent.stat()
    require(st.st_uid == os.geteuid() and not st.st_mode & 0o022)
    with contextlib.ExitStack() as stack:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, parent)
        fcntl.flock(parent, fcntl.LOCK_EX)
        if os.path.lexists(path):
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
                info = os.fstat(f.fileno())
                require(info.st_uid == st.st_uid and info.st_nlink == 1 and stat.S_ISREG(info.st_mode)
                        and stat.S_IMODE(info.st_mode) == 0o600)
                old = f.read(LIMIT + 1)
            if raw == old:
                return acknowledge(raw)
            prior = validate(old, now, previous=True)
            require(doc['as_of'] > prior['as_of'])
            for name in PERIOD:
                latest = doc['checks'][name]
                old_lane = prior['checks'][name]
                def moment(lane):
                    return max(lane['last_observed_at'] or 0, lane['last_failure_at'] or 0,
                               lane.get('last_pass',{}).get('at',0))
                # A missing sample is explicit uncertainty. It never grants a recovery.
                require(not moment(latest) or moment(latest) >= moment(old_lane))
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
            stack.callback(Path(f.name).unlink, missing_ok=True)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name,path)
        os.fsync(parent)
    return acknowledge(raw)


def receive():
    """systemd Accept=yes, on a private, local Unix socket."""
    import pwd
    import signal
    signal.alarm(12)
    with socket.socket(fileno=os.dup(0)) as peer:
        require(peer.family == socket.AF_UNIX)
        uid = struct.unpack('3i',peer.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]
        require(uid == pwd.getpwnam(ACCOUNT).pw_uid)
        with peer.makefile('rb') as stream:
            raw = stream.read(LIMIT + 1)
        peer.sendall(record(raw,int(time.time())))


def forward(original, args):
    """This restricted login shell accepts exactly one forced operation."""
    require(args == ['-c',COMMAND] and original == COMMAND)
    import pwd
    import signal
    require(os.geteuid() != 0 and os.geteuid() == pwd.getpwnam(ACCOUNT).pw_uid)
    signal.alarm(15)
    raw = sys.stdin.buffer.read(LIMIT + 1)
    validate(raw,int(time.time()))
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as local:
        local.settimeout(10)
        local.connect(SOCKET)
        local.sendall(raw)
        local.shutdown(socket.SHUT_WR)
        with local.makefile('rb') as f:
            require(f.read(80) == acknowledge(raw))
    sys.stdout.buffer.write(acknowledge(raw))


def deliver():
    """Use only the locally installed read-only summarizer and the fixed peer."""
    import fcntl
    with open('/run/lighthouse-oa-send.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        report = subprocess.run(['/usr/bin/python3','-IB','/usr/local/lib/lighthouse-oa-health/oa_health.py','--journal'],
                                capture_output=True,timeout=18,check=False)
        require(report.returncode in (0,1,2))
        raw = pack(json.loads(report.stdout,object_pairs_hook=unique))
        validate(raw,int(time.time()))
        address = ipaddress.IPv4Address((SENDER/'target').read_text('ascii').strip())
        require(address.is_global)
        args = ['/usr/bin/ssh','-F','/dev/null','-T','-o','IdentitiesOnly=yes','-o','IdentityAgent=none',
                '-o','BatchMode=yes','-o','ClearAllForwardings=yes','-o','StrictHostKeyChecking=yes',
                '-o','UpdateHostKeys=no','-o','ConnectTimeout=8','-o','ConnectionAttempts=1',
                '-o','UserKnownHostsFile='+str(SENDER/'known_hosts'),'-o','GlobalKnownHostsFile=/dev/null',
                '-i',str(SENDER/'sender'),ACCOUNT+'@'+str(address),COMMAND]
        result = subprocess.run(args,input=raw,capture_output=True,timeout=25,env={'PATH':'/usr/bin:/bin','LC_ALL':'C'})
        require(result.returncode == 0 and result.stdout == acknowledge(raw))
        print('OA_STATUS_ACCEPTED',flush=True)


def follow():
    """Blocking follow, not a new timer. No raw journal data in the SSH input."""
    args = ['/usr/bin/journalctl','-u','subtitle-poller.service','--no-pager','--follow','-n','0',
            '--output=json','--output-fields=MESSAGE']
    with subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
        for line in proc.stdout:
            try:
                msg = json.loads(line)['MESSAGE']
                if not isinstance(msg,str) or len(msg)>8192 or not msg.startswith('{'):
                    continue
                if json.loads(msg).get('event') not in ('cycle','cycle_failed','fetch_done','fetch_failed'):
                    continue
            except (KeyError,ValueError,AttributeError,TypeError,RecursionError):
                continue
            try:
                deliver()
            except (ValueError,KeyError,TypeError,RecursionError,OSError,subprocess.SubprocessError):
                print('OA_HANDOFF_UNCONFIRMED',file=sys.stderr,flush=True)
        raise RuntimeError('OA_JOURNAL_ENDED')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        if sys.argv[1:] == ['--accept-local']:
            receive()
        elif sys.argv[1:] == ['--push']:
            deliver()
        elif sys.argv[1:] == ['--follow']:
            follow()
        else:
            forward(os.environ.get('SSH_ORIGINAL_COMMAND'),sys.argv[1:])
    except (ValueError,KeyError,TypeError,RecursionError,RuntimeError,OSError,subprocess.SubprocessError):
        print('OA_HANDOFF_UNCONFIRMED',file=sys.stderr)
        sys.exit(1)
