"""Small, network-off by default MCP Events provider for the operations service.

Importing this module, emitting incidents and reading counters require only Python.
The authenticated MCP endpoint supplies principal identities, never request params.
No command execution or access to application credentials or media is needed.
"""
import base64
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import stat
import time
from urllib.parse import urlsplit


EVENTS = {
    'lighthouse.incident': 'A new Lighthouse operations incident requiring attention.',
    'lighthouse.recovered': 'A previously observed Lighthouse incident has recovered.',
}
QUEUES = ('video', 'tweet', 'system', 'moderation')
CODE = re.compile(r'[A-Z][A-Z0-9_]{1,95}')
INCIDENT = re.compile(r'(?:[a-f0-9]{32}|[a-f0-9]{64}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})')
DEFAULT_CODES = frozenset({
    'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED', 'YOUTUBE_DOWNLOAD_RATE_LIMITED',
    'YOUTUBE_SESSION_AUTH_EXPIRED', 'YOUTUBE_PLAYER_CHALLENGE', 'YOUTUBE_RSS_STALE',
    'YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED', 'REPLAY_FIFO_FRESH_SOURCE_REQUIRED',
    'REPLAY_PART_PENDING_TRANSCODING', 'REPLAY_PART_PENDING_MODERATION',
    'REPLAY_PART_CHILD_REQUIRES_RECONCILIATION', 'PUBLISH_UNKNOWN', 'AUTH_EXPIRED',
    'HEARTBEAT_STALE', 'STALE_WORKER', 'CONTAINER_UNHEALTHY', 'SOURCE_PAUSED',
    'INSUFFICIENT_PEAK_DISK', 'DISK_LOW', 'API_BUDGET_EXCEEDED', 'BACKUP_FAILED',
    'RECONCILE_REMOTE', 'UNKNOWN_INCIDENT',
    'OA_POLL_INACTIVE', 'OA_POLL_OVERDUE', 'OA_SUBTITLE_FAILED', 'OA_RETENTION_FAILED',
    *(f'OA_TOKYO_{lane}_{state}' for lane in ('DRAFT', 'DYNAMIC', 'REVIEW')
      for state in ('FAILED', 'AUTH_FAILED', 'UNRESOLVED', 'OVERDUE')),
})
SIGNATURE_OVERLAP = 300
VERIFICATION_CACHE = 300
LEASE_SECONDS = 120
MAX_ATTEMPTS = 5
MAX_SUBSCRIPTIONS = 32
MAX_TTL_MS = 7 * 86_400_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_events_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL, queue TEXT NOT NULL, code TEXT NOT NULL,
    incident_id TEXT NOT NULL, occurred_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ops_events_subscriptions (
    id TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, name TEXT NOT NULL, queue TEXT,
    envelope BLOB, expires REAL NOT NULL, verified REAL NOT NULL,
    generation INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops_events_deliveries (
    sub TEXT NOT NULL REFERENCES ops_events_subscriptions(id),
    seq INTEGER NOT NULL REFERENCES ops_events_outbox(seq),
    state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL,
    lease TEXT, last_code TEXT, PRIMARY KEY (sub,seq)
);
CREATE INDEX IF NOT EXISTS ops_events_due ON ops_events_deliveries(state,due);
"""


class EventError(Exception):
    """A bounded code, with no user-controlled error text."""
    def __init__(self, reason, rpc_code=-32602):
        self.reason, self.rpc_code = reason, rpc_code
        super().__init__(reason)


def _require(ok, reason='invalid_params', code=-32602):
    if not ok:
        raise EventError(reason, code)


def _wire(data):
    return json.dumps(data, separators=(',', ':'), sort_keys=True, allow_nan=False).encode()


def _hash(data):
    return hashlib.sha256(_wire(data)).hexdigest()


def _utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _key(secret):
    _require(isinstance(secret, str) and secret.startswith('whsec_') and len(secret) <= 96)
    try:
        raw = base64.b64decode(secret[6:], validate=True)
    except (ValueError, TypeError):
        raise EventError('invalid_signing_key') from None
    _require(24 <= len(raw) <= 64, 'invalid_signing_key')
    return raw


def _headers(sub_id, message_id, body, stamp, keys):
    # Standard Webhooks signs the identical byte representation for both rotation keys.
    timestamp = str(int(stamp))
    signed = message_id.encode() + b'.' + timestamp.encode() + b'.' + body
    signatures = ['v1,' + base64.b64encode(hmac.digest(_key(k), signed, hashlib.sha256)).decode() for k in keys]
    return {'Content-Type': 'application/json', 'webhook-id': message_id,
            'webhook-timestamp': timestamp, 'webhook-signature': ' '.join(signatures),
            'X-MCP-Subscription-Id': sub_id}


def _destination(url, hosts):
    _require(isinstance(url, str) and 0 < len(url) <= 2048 and url.isascii()
             and all(32 < ord(c) < 127 for c in url) and not set('\\#').intersection(url),
             'callback_denied', -32015)
    try:
        dest = urlsplit(url)
        host, port = dest.hostname, dest.port
    except ValueError:
        raise EventError('callback_denied', -32015) from None
    _require(dest.scheme == 'https' and host in hosts and port in (None, 443)
             and dest.username is None and dest.password is None
             and dest.netloc.lower() in (host, host + ':443'), 'callback_denied', -32015)
    return dest


class _CallbackHTTPS(http.client.HTTPSConnection):
    """No proxies or redirects. Check every DNS answer and dial a single pinned IP."""
    def connect(self):
        targets = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        _require(bool(targets), 'callback_denied', -32015)
        for family, _, _, _, address in targets:
            ip = ipaddress.ip_address(address[0])
            _require(family in (socket.AF_INET, socket.AF_INET6) and address[1] == 443
                     and ip.is_global and not ip.is_multicast and not ip.is_reserved
                     and not getattr(ip, 'ipv4_mapped', None) and not getattr(ip, 'sixtofour', None),
                     'callback_denied', -32015)
        family, kind, protocol, _, address = targets[0]
        with socket.socket(family, kind, protocol) as connection:
            connection.settimeout(self.timeout)
            connection.connect(address)
            self.sock = ssl.create_default_context().wrap_socket(connection, server_hostname=self.host)


def _post(url, hosts, headers, body):
    dest = _destination(url, hosts)
    path = (dest.path or '/') + ('?' + dest.query if dest.query else '')
    with closing(_CallbackHTTPS(dest.hostname, 443, timeout=10)) as conn:
        conn.request('POST', path, body=body, headers=headers)
        response = conn.getresponse()
        # Only the challenge needs a body. Never read or log application responses.
        data = response.read(4097) if headers['webhook-id'].startswith('verify_') else b''
        return response.status, data


class OpsEvents:
    def __init__(self, path, *, key=None, hosts=(), authorize=None, transport=_post,
                 clock=time.time, approved_codes=()):
        self.path = Path(path).absolute()
        _require(self.path.resolve() == self.path and self.path.parent.is_dir(), 'unsafe_db')
        if not self.path.exists():
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        s = self.path.lstat()
        _require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and
                 (os.name != 'posix' or not s.st_mode & 0o022), 'unsafe_db')
        _require(not isinstance(hosts, str), 'invalid_hosts')
        self.hosts = frozenset(hosts)
        for host in self.hosts:
            _require(isinstance(host, str) and re.fullmatch(
                r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', host),
                'invalid_hosts')
        self.codes = DEFAULT_CODES.union(approved_codes)
        _require(all(CODE.fullmatch(code) for code in self.codes), 'invalid_codes')
        self.key, self.authorize, self.transport, self.clock = key, authorize, transport, clock
        with closing(self._open()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)

    def _open(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=FULL')
        return db

    @contextmanager
    def _write(self):
        with closing(self._open()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def _cipher(self):
        _require(self.key is not None, 'not_configured', -32603)
        try:
            from cryptography.fernet import Fernet
            return Fernet(self.key)
        except (ImportError, ValueError, TypeError):
            raise EventError('not_configured', -32603) from None

    def _allowed(self, owner, name, args):
        return bool(self.authorize and self.authorize(owner, name, dict(args)) is True)

    def catalog(self, owner):
        events = []
        for name, description in EVENTS.items():
            all_queues = self._allowed(owner, name, {})
            queues = [q for q in QUEUES if self._allowed(owner, name, {'queue': q})]
            if not (all_queues or queues):
                continue
            filters = {'queue': {'type': 'string', 'enum': queues}} if queues else {}
            fields = {'queue': {'type': 'string', 'enum': list(QUEUES)},
                      'code': {'type': 'string', 'enum': sorted(self.codes)},
                      'incident_id': {'type': 'string', 'pattern': '^' + INCIDENT.pattern + '$'},
                      'occurred_at': {'type': 'number'}}
            events.append({'name': name, 'description': description, 'delivery': ['webhook'],
                           'inputSchema': {'type': 'object', 'properties': filters,
                                           'required': [] if all_queues else ['queue'],
                                           'additionalProperties': False},
                           'payloadSchema': {'type': 'object', 'properties': fields,
                                             'required': list(fields), 'additionalProperties': False}})
        return {'events': events}

    def handle(self, principal, request):
        """Call only from the authenticated HTTP adapter. No credentials in errors."""
        ident = None
        try:
            _require(isinstance(request, dict) and request.get('jsonrpc') == '2.0'
                     and type(request.get('id')) in (str, int), 'invalid_request', -32600)
            ident = request['id']
            _require(isinstance(principal, str) and 0 < len(principal) <= 256, 'access_denied', -32001)
            params = request.get('params', {})
            _require(isinstance(params, dict))
            method = request.get('method')
            if method == 'events/list':
                _require(not set(params) - {'cursor'} and params.get('cursor') is None)
                result = self.catalog(principal)
            elif method in ('events/subscribe', 'events/unsubscribe'):
                result = self._change(principal, params, method == 'events/subscribe')
            else:
                raise EventError('method_not_found', -32601)
            return {'jsonrpc': '2.0', 'id': ident, 'result': result}
        except Exception as exc:
            code, reason = (exc.rpc_code, exc.reason) if isinstance(exc, EventError) else (-32603, 'internal_error')
            return {'jsonrpc': '2.0', 'id': ident, 'error': {
                'code': code, 'message': 'CallbackEndpointError' if code == -32015 else reason,
                'data': {'reason': reason}}}

    def _challenge(self, url, sid, secret):
        value = secrets.token_urlsafe(32)
        body = _wire({'type': 'verification', 'challenge': value})
        start = self.clock()
        signature = _headers(sid, 'verify_' + secrets.token_hex(16), body, start, [secret])
        try:
            status, data = self.transport(url, self.hosts, signature, body)
            if 200 <= status < 300 and len(data) <= 4096 and 0 <= self.clock()-start <= 30:
                echoed = json.loads(data).get('challenge')
                if isinstance(echoed, str) and hmac.compare_digest(value, echoed):
                    return
        except TimeoutError:
            raise EventError('timeout', -32015) from None
        except Exception:
            raise EventError('challenge_failed', -32015) from None
        raise EventError('challenge_failed', -32015)

    @staticmethod
    def _sid(owner, url, name, args):
        return 'sub_' + _hash([owner, url, name, args])

    @staticmethod
    def _close(db, sid, reason):
        db.execute('UPDATE ops_events_subscriptions SET status=?,envelope=NULL,generation=generation+1 WHERE id=?',
                   (reason, sid))
        db.execute("""UPDATE ops_events_deliveries SET state='cancelled',lease=NULL
                      WHERE sub=? AND state IN ('pending','sending')""", (sid,))

    def _change(self, owner, params, subscribe):
        allowed = {'name','arguments','delivery'} | ({'cursor','ttlMs'} if subscribe else set())
        _require(not set(params) - allowed and params.get('cursor') is None)
        name, args, dest = params.get('name'), params.get('arguments', {}), params.get('delivery')
        _require(isinstance(name, str) and name in EVENTS and isinstance(args, dict)
                 and not set(args)-{'queue'} and ('queue' not in args or args['queue'] in QUEUES))
        _require(self._allowed(owner, name, args), 'access_denied', -32001)
        _require(isinstance(dest, dict) and dest.get('mode') == 'webhook'
                 and not set(dest) - {'url','mode','secret'})
        url = dest.get('url')
        _destination(url, self.hosts)
        sid = self._sid(owner, url, name, args)
        if not subscribe:
            with self._write() as db:
                self._close(db, sid, 'cancelled')
            return {}
        secret, ttl = dest.get('secret'), params.get('ttlMs')
        _key(secret)
        if ttl is None:
            ttl = 86_400_000
        _require(type(ttl) is int and ttl > 0, 'invalid_ttl')
        cipher = self._cipher()
        with closing(self._open()) as db:
            prev = db.execute('SELECT * FROM ops_events_subscriptions WHERE id=?', (sid,)).fetchone()
        now = self.clock()
        prior = json.loads(cipher.decrypt(prev['envelope'])) if prev and prev['envelope'] and prev['expires'] > now else {}
        if not prior or secret != prior['secret'] or not 0 <= now - prev['verified'] < VERIFICATION_CACHE:
            self._challenge(url, sid, secret)
            verified = self.clock()
        else:
            verified = prev['verified']
        _require(self._allowed(owner, name, args), 'access_denied', -32001)
        now = self.clock()
        expiry = now + min(MAX_TTL_MS, ttl)/1000
        context = {'owner': owner, 'url': url, 'secret': secret}
        if prior and secret != prior['secret']:
            context.update(previous=prior['secret'], rotate_until=now + SIGNATURE_OVERLAP)
        elif prior.get('rotate_until', 0) > now:
            context.update(previous=prior['previous'], rotate_until=prior['rotate_until'])
        envelope = cipher.encrypt(_wire(context))
        with self._write() as db:
            current = db.execute('SELECT generation FROM ops_events_subscriptions WHERE id=?', (sid,)).fetchone()
            _require((current[0] if current else 0) == (prev['generation'] if prev else 0),
                     'subscription_changed', -32002)
            if not current:
                _require(db.execute('SELECT count(*) FROM ops_events_subscriptions WHERE status=? AND expires>?',
                                    ('active',now)).fetchone()[0] < MAX_SUBSCRIPTIONS, 'subscription_limit', -32002)
            if not prior:
                self._close(db, sid, 'expired')
            db.execute("""INSERT INTO ops_events_subscriptions VALUES(?,?,?,?,?,?,?,1,'active')
              ON CONFLICT(id) DO UPDATE SET envelope=excluded.envelope,expires=excluded.expires,
              verified=excluded.verified,generation=ops_events_subscriptions.generation+1,status='active'""",
                       (sid,_hash(owner),name,args.get('queue'),envelope,expiry,verified))
        return {'id': sid, 'refreshBefore': _utc(expiry), 'cursor': None, 'truncated': False}

    def emit(self, name, *, queue, code, incident_id, occurred_at=None):
        """Enqueue a transition, with one incident ID shared by open and recovery."""
        now = self.clock()
        at = now if occurred_at is None else occurred_at
        _require(isinstance(name,str) and name in EVENTS and queue in QUEUES and
                 isinstance(incident_id,str) and INCIDENT.fullmatch(incident_id) and
                 isinstance(code,str) and type(at) in (int,float) and 0 <= at <= now+30
                 and math.isfinite(at), 'invalid_incident')
        code = code if code in self.codes else 'UNKNOWN_INCIDENT'
        event_id = 'evt_' + _hash([name, queue, incident_id])
        with self._write() as db:
            added = db.execute("""INSERT INTO ops_events_outbox(event_id,name,queue,code,incident_id,occurred_at)
                                VALUES(?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING""",
                               (event_id,name,queue,code,incident_id,at))
            if added.rowcount:
                db.execute("""INSERT INTO ops_events_deliveries(sub,seq,state,due)
                           SELECT id,?,'pending',? FROM ops_events_subscriptions WHERE name=?
                           AND (queue IS NULL OR queue=?) AND status='active' AND expires>?""",
                           (added.lastrowid,now,name,queue,now))
        return event_id

    def join_open(self, current):
        """Send only still-open incidents missed before subscription. Never replay closed ones."""
        now=self.clock()
        _require(type(current) is list and len(current)<=80)
        if not current:
            return 0
        enqueued=0
        with self._write() as db:
            for item in current:
                ident=item['incident_id']
                _require(isinstance(ident,str) and INCIDENT.fullmatch(ident) and item['queue'] in QUEUES)
                if item.get('state') in ('closed','recovered'):
                    continue
                enqueued+=db.execute("""INSERT OR IGNORE INTO ops_events_deliveries(sub,seq,state,due)
                    SELECT s.id,e.seq,'pending',? FROM ops_events_subscriptions s
                    JOIN ops_events_outbox e ON e.name=s.name AND (s.queue IS NULL OR s.queue=e.queue)
                    WHERE e.incident_id=? AND e.queue=? AND e.name='lighthouse.incident'
                    AND s.status='active' AND s.expires>? AND NOT EXISTS(
                        SELECT 1 FROM ops_events_outbox r WHERE r.name='lighthouse.recovered'
                        AND r.incident_id=e.incident_id AND r.queue=e.queue)""",
                    (now,ident,item['queue'],now)).rowcount
        return enqueued

    def status(self):
        """Counters only, safe to expose through a redacted status view."""
        with closing(self._open()) as db:
            active = db.execute("""SELECT count(*) FROM ops_events_subscriptions
                                   WHERE status='active' AND expires>?""",(self.clock(),)).fetchone()[0]
            counts = dict(db.execute('SELECT state,count(*) FROM ops_events_deliveries GROUP BY state'))
            total = db.execute('SELECT count(*) FROM ops_events_outbox').fetchone()[0]
        return {'events': total, 'active_subscriptions': active, 'deliveries': {
            k: counts.get(k,0) for k in ('pending','sending','delivered','failed','cancelled')}}

    def revoke(self, principal):
        """Called by the host when a connected account loses access."""
        with self._write() as db:
            ids = db.execute("""SELECT id FROM ops_events_subscriptions
                                WHERE owner_hash=? AND status='active'""",(_hash(principal),)).fetchall()
            for row in ids:
                self._close(db, row[0], 'revoked')
            return len(ids)

    def _claim(self):
        now = self.clock()
        with self._write() as db:
            expired = db.execute("""SELECT id FROM ops_events_subscriptions
                                    WHERE status='active' AND expires<=?""",(now,)).fetchall()
            for sub in expired:
                self._close(db, sub[0], 'expired')
            # A process may have exited after POST but before persisting the response.
            db.execute("""UPDATE ops_events_deliveries SET state='failed',lease=NULL,last_code='LEASE_EXHAUSTED'
                          WHERE state='sending' AND due<=? AND attempts>=?""",(now,MAX_ATTEMPTS))
            row = db.execute("""SELECT d.sub,d.seq,d.attempts,s.generation,s.envelope,s.queue AS filter_queue,
                       s.name AS filter_name,s.owner_hash,o.event_id,o.name,o.queue,o.code,o.incident_id,o.occurred_at
                     FROM ops_events_deliveries d JOIN ops_events_subscriptions s ON d.sub=s.id
                     JOIN ops_events_outbox o ON d.seq=o.seq
                     WHERE d.state IN ('pending','sending') AND d.due<=? AND d.attempts<?
                       AND s.status='active' AND s.expires>?
                     ORDER BY d.due,d.seq,d.sub LIMIT 1""",(now,MAX_ATTEMPTS,now)).fetchone()
            if row is None:
                return None
            token = secrets.token_hex(16)
            db.execute("""UPDATE ops_events_deliveries SET state='sending',attempts=attempts+1,due=?,lease=?
                          WHERE sub=? AND seq=?""",(now+LEASE_SECONDS,token,row['sub'],row['seq']))
            return {**row,'lease':token}

    def _deliver(self, item):
        try:
            subscription = json.loads(self._cipher().decrypt(item['envelope']))
        except Exception:
            return 'KEY_UNAVAILABLE'
        owner, url = subscription['owner'], subscription['url']
        name, queue, sid = item['name'],item['queue'],item['sub']
        args = {} if item['filter_queue'] is None else {'queue': item['filter_queue']}
        if (name not in EVENTS or queue not in QUEUES or item['filter_name'] != name
                or args.get('queue',queue) != queue or item['owner_hash'] != _hash(owner)
                or sid != self._sid(owner,url,name,args)
                or not self._allowed(owner, name, args)):
            return 'REVOKED'
        data = {k: item[k] for k in ('queue','code','incident_id','occurred_at')}
        _require(INCIDENT.fullmatch(data['incident_id']) and data['code'] in self.codes
                 and item['event_id'] == 'evt_' + _hash([name, queue, data['incident_id']]), 'invalid_incident')
        body = _wire({'eventId':item['event_id'], 'name':name, 'timestamp':_utc(data['occurred_at']),
                      'data':data, 'cursor':None})
        _require(len(body)<=262144, 'payload_too_large')
        now = self.clock()
        with closing(self._open()) as db:
            current = db.execute("""SELECT 1 FROM ops_events_subscriptions s JOIN ops_events_deliveries d
                        ON d.sub=s.id WHERE s.id=? AND s.status='active' AND s.expires>? AND s.generation=?
                        AND d.seq=? AND d.lease=? AND d.state='sending' AND d.due>?""",
                        (sid,now,item['generation'],item['seq'],item['lease'],now)).fetchone()
        if not current:
            return 'SUBSCRIPTION_CHANGED'
        keys = [subscription['secret']]
        if subscription.get('rotate_until',0) > now:
            keys.append(subscription['previous'])
        _destination(url,self.hosts)
        headers = _headers(sid,item['event_id'],body,now,keys)
        status, _ = self.transport(url,self.hosts,headers,body)
        _require(type(status) is int and 100 <= status <= 599,'invalid_response')
        return 'OK' if 200 <= status < 300 else 'HTTP_' + str(status)

    def _finish(self,item,code):
        failure = code != 'OK'
        transient = code in ('HTTP_408','HTTP_429','TRANSPORT_ERROR','SUBSCRIPTION_CHANGED') or code.startswith('HTTP_5')
        retry = failure and transient and item['attempts']+1 < MAX_ATTEMPTS
        state = 'pending' if retry else 'failed' if failure else 'delivered'
        now = self.clock()
        with self._write() as db:
            updated = db.execute("""UPDATE ops_events_deliveries SET state=?,last_code=?,lease=NULL,due=?
                        WHERE sub=? AND seq=? AND state='sending' AND lease=?""",
                        (state,code if failure else None,now+15*2**item['attempts'],
                         item['sub'],item['seq'],item['lease']))
            if updated.rowcount!=1:
                return 'cancelled'
            if code in ('REVOKED','HTTP_410','CALLBACK_DENIED'):
                generation = db.execute('SELECT generation FROM ops_events_subscriptions WHERE id=?',
                                        (item['sub'],)).fetchone()
                if generation and generation[0]==item['generation']:
                    self._close(db,item['sub'],'revoked')
        return state

    def dispatch(self,limit=10):
        """Explicit, bounded delivery loop. The caller owns scheduling."""
        _require(type(limit) is int and 1 <= limit <= 50)
        counts = dict(delivered=0, pending=0, failed=0, cancelled=0)
        if not self.hosts or self.key is None or self.authorize is None:
            return counts
        self._cipher()
        for _ in range(limit):
            item = self._claim()
            if item is None:
                break
            try:
                code = self._deliver(item)
            except EventError as exc:
                code = 'CALLBACK_DENIED' if exc.reason == 'callback_denied' else 'INVALID_EVENT'
            except (ValueError,TypeError,KeyError,OverflowError):
                code = 'INVALID_EVENT'
            except Exception:
                code = 'TRANSPORT_ERROR'
            counts[self._finish(item,code)] += 1
        return counts
