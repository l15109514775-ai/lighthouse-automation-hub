"""Bounded, host-side maintenance for Lighthouse. No inbound network listener."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
import uuid

ACTIONS = {
    'observer': 'restart_observer', 'acquisition': 'restart_acquisition',
    'publication': 'restart_publication', 'scheduler': 'restart_scheduler',
    'tweet': 'restart_tweet', 'system': 'restart_system',
}
QUEUES = ('system', 'tweet', 'video', 'moderation')
CONTROL = frozenset(ACTIONS.values()) | {'check_youtube', 'archive_verified'}
HEX = re.compile('[0-9a-f]{32}')
CODE = re.compile('[A-Z][A-Z0-9_]{1,95}')
PUBLIC_STATES = ('observing','ready','deferred','running','verifying','recovered','escalated','unknown','closed')
DDL = """
CREATE TABLE IF NOT EXISTS incidents (
 id TEXT PRIMARY KEY, key TEXT NOT NULL, code TEXT NOT NULL, category TEXT NOT NULL,
 queue TEXT NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL,
 first_seen REAL NOT NULL, last_seen REAL NOT NULL, samples INTEGER NOT NULL,
 misses INTEGER NOT NULL, due REAL, attempted REAL, outcome TEXT, closed REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS open_incident ON incidents(key) WHERE closed IS NULL;
CREATE INDEX IF NOT EXISTS attempts_by_action ON incidents(action,attempted);
CREATE TABLE IF NOT EXISTS audit (
 seq INTEGER PRIMARY KEY, incident_id TEXT NOT NULL, at REAL NOT NULL, action TEXT NOT NULL,
 state TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
 incident_id TEXT PRIMARY KEY, received REAL NOT NULL, disposition TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_binding (key TEXT PRIMARY KEY, job_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sensors (name TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY, name TEXT NOT NULL, queue TEXT NOT NULL, code TEXT NOT NULL,
 incident_id TEXT NOT NULL, occurred_at REAL NOT NULL, UNIQUE(name,incident_id)
);
"""


def need(ok, code):
    if not ok:
        raise ValueError(code)


def safe_read(path, limit, owner=None):
    need(path.resolve() == path, 'PATH_UNSAFE')
    st = path.lstat()
    need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= limit, 'INVALID_FILE')
    if owner is not None:
        need(st.st_uid == owner and not st.st_mode & 0o022, 'INVALID_OWNER')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
        before = os.fstat(src.fileno())
        need(os.path.samestat(st,before), 'FILE_REPLACED')
        raw = src.read(limit+1)
        after = os.fstat(src.fileno())
        need(len(raw) == st.st_size and st.st_mtime_ns == after.st_mtime_ns and
             st.st_ctime_ns == after.st_ctime_ns, 'FILE_CHANGED')
    return raw


def save(path, value, mode=0o600):
    need(path.resolve() == path and path.parent.is_dir(), 'INVALID_PARENT')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        os.fchmod(f.fileno(),mode)
        f.write(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name,path)
    fd = os.open(path.parent,os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def valid_time(t):
    return type(t) in (int,float) and math.isfinite(t) and t > 0


@dataclass(frozen=True)
class Signal:
    category: str
    code: str
    queue: str
    resource: str
    action: str = 'notify_only'
    due: float | None = None

    @property
    def key(self):
        # The model never supplies a command, resource, path, or fault classification.
        return hashlib.sha256(json.dumps([self.category,self.queue,self.code,self.resource]).encode()).hexdigest()


@dataclass(frozen=True)
class _OASuccess:
    category: str
    at: int


def _oa_recoveries(db, live, observed, at):
    # Re-reading a previous success, including one from before an authorization
    # failure, must not satisfy the two-snapshot recovery rule.
    for signal in live:
        if signal.category.startswith('oa:'):
            need(signal.action == 'notify_only', 'BAD_SIGNAL')
            db.execute("""INSERT INTO sensors(name,at) VALUES(?,?)
                          ON CONFLICT(name) DO UPDATE SET at=max(at,excluded.at)""", (signal.category, at))
    return {s.category for s in observed if isinstance(s, _OASuccess) and s.at <= at
            and db.execute('SELECT 1 FROM sensors WHERE name=? AND at<?', (s.category, s.at)).fetchone()}


class Journal:
    """Claim in an immediate local transaction. A crash after claim never replays the action."""
    def __init__(self,path):
        need(path.resolve()==path and path.parent.is_dir(),'JOURNAL_PATH')
        self.path=path
        with closing(self.connect()) as db:
            db.executescript(DDL)

    def connect(self):
        db=sqlite3.connect(self.path,timeout=5,isolation_level=None)
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        return db

    @staticmethod
    def _note(db,ident,now,action,state,reason):
        need(state in PUBLIC_STATES and CODE.fullmatch(reason),'INVALID_AUDIT')
        db.execute('INSERT INTO audit(incident_id,at,action,state,reason) VALUES(?,?,?,?,?)',
                   (ident,now,action,state,reason))

    @staticmethod
    def _event(db,ident,s,kind,now):
        db.execute('INSERT OR IGNORE INTO events(name,queue,code,incident_id,occurred_at) VALUES(?,?,?,?,?)',
                   ('lighthouse.'+kind,s['queue'],s['code'],ident,now))

    def _attention(self,db,row,now):
        """Distinct follow-up when a previously authorized action needs a person."""
        notice=uuid.uuid5(uuid.UUID(hex=row['id']),'owner-attention').hex
        self._event(db,notice,{'queue':row['queue'],'code':'MAINTENANCE_REVIEW_REQUIRED'},'incident',now)

    def reconcile(self,signals,observed,now,*,sample_at=None):
        """Absence in a truncated/stale snapshot is not proof of recovery."""
        live={s.key:s for s in signals}
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            if sample_at is not None:
                need(valid_time(sample_at) and 0<=now-sample_at<=120,'INVALID_SAMPLE')
                prev=db.execute("SELECT at FROM sensors WHERE name='snapshot'").fetchone()
                if prev and prev[0]>=sample_at:
                    db.rollback()
                    return False
                db.execute("INSERT OR REPLACE INTO sensors VALUES('snapshot',?)",(sample_at,))
            oa_recovered = _oa_recoveries(db, live.values(), observed, sample_at or now)
            for row in db.execute("SELECT * FROM incidents WHERE closed IS NULL").fetchall():
                ident,action=row['id'],row['action']
                if row['state']=='running':
                    db.execute("UPDATE incidents SET state='unknown',outcome='INTERRUPTED_AFTER_CLAIM' WHERE id=?",(ident,))
                    self._note(db,ident,now,action,'unknown','INTERRUPTED_AFTER_CLAIM')
                    self._attention(db,row,now)
                if row['key'] in live:
                    continue
                seen = (row['category'] in oa_recovered if row['category'].startswith('oa:') else
                        row['category'] in observed or row['key'] in observed)
                if not seen:
                    db.execute('UPDATE incidents SET misses=0,samples=0 WHERE id=?',(ident,))
                    continue
                if now-row['last_seen'] < 20:
                    continue
                if row['misses'] < 1 or now-row['last_seen']>240:
                    db.execute("UPDATE incidents SET misses=1,last_seen=? WHERE id=?",(now,ident))
                    continue
                db.execute("UPDATE incidents SET state='recovered',closed=?,due=NULL WHERE id=?",(now,ident))
                self._note(db,ident,now,action,'recovered','TWO_HEALTHY_SAMPLES')
                self._event(db,ident,row,'recovered',now)
            for key,s in live.items():
                need(s.queue in QUEUES and CODE.fullmatch(s.code) and
                     s.action in CONTROL | {'notify_only','existing_flow'},'BAD_SIGNAL')
                if s.category=='job':
                    db.execute('INSERT OR IGNORE INTO job_binding VALUES(?,?)',(key,s.resource))
                row=db.execute('SELECT * FROM incidents WHERE key=? AND closed IS NULL',(key,)).fetchone()
                if not row:
                    ident=uuid.uuid4().hex
                    state='observing' if s.action in CONTROL else 'deferred' if s.action=='existing_flow' else 'escalated'
                    db.execute('INSERT INTO incidents VALUES(?,?,?,?,?,?,?,?,?,1,0,?,NULL,NULL,NULL)',
                               (ident,key,s.code,s.category,s.queue,s.action,state,now,now,s.due))
                    self._note(db,ident,now,s.action,state,s.code)
                    self._event(db,ident,dict(code=s.code,queue=s.queue),'incident',now)
                else:
                    ident=row['id']
                    if 0<=now-row['last_seen']<20 and row['action']==s.action:
                        if row['misses']:db.execute('UPDATE incidents SET misses=0,samples=1 WHERE id=?',(ident,))
                        continue
                    stable=not row['misses'] and 0<now-row['last_seen']<=240 and row['action']==s.action
                    count=row['samples']+1 if stable else 1
                    state=row['state']
                    due=row['due']
                    action=row['action']
                    if row['attempted'] is None:
                        action=s.action
                        if action in CONTROL:
                            due=max(s.due or 0,due or 0) or None
                            if due and now<due:
                                state='deferred'
                            elif count>=3 and now-row['first_seen']>=110:
                                state='ready'
                            else:
                                state='observing'
                        elif action=='existing_flow':
                            state,due='deferred',s.due
                        else:
                            state,due='escalated',None
                    elif state=='verifying' and now-row['attempted']>300:
                        state='escalated'
                    if row['state']!='running':
                        db.execute('UPDATE incidents SET last_seen=?,samples=?,misses=0,state=?,due=?,action=? WHERE id=?',
                                   (now,count,state,due,action,ident))
                        if state!=row['state']:
                            self._note(db,ident,now,action,state,'STATE_CHANGED')
                            if state=='escalated' and row['action'] in CONTROL:
                                self._attention(db,row,now)
            db.commit()
            return True

    def request(self,ident,created,now):
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM incidents WHERE id=? AND closed IS NULL',(ident,)).fetchone()
            if not (row and HEX.fullmatch(ident) and valid_time(created) and
                    row['first_seen']<=created<=now+5 and now-created<=300 and
                    row['action'] in CONTROL and not row['misses'] and row['attempted'] is None and
                    row['state'] in ('observing','ready','deferred')):
                return False
            ok=db.execute("INSERT OR IGNORE INTO requests VALUES(?,?,'accepted')",(ident,now)).rowcount
            if ok:self._note(db,ident,now,row['action'],row['state'],'CHECK_REQUEST_ACCEPTED')
            db.commit()
            return bool(ok)

    def get_ready(self):
        with closing(self.connect()) as db:
            return [dict(v) for v in db.execute("""SELECT i.* FROM incidents i
                    LEFT JOIN requests req ON i.id=req.incident_id
                    WHERE i.closed IS NULL AND i.state='ready' AND i.attempted IS NULL AND i.misses=0
                    ORDER BY req.received IS NULL,i.first_seen LIMIT 12""")]

    def claim(self,item,now):
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM incidents WHERE id=?',(item['id'],)).fetchone()
            if not (row and row['action'] in CONTROL and row['state']=='ready' and not row['misses']
                    and row['key']==item['key'] and row['action']==item['action'] and row['closed'] is None
                    and row['attempted'] is None and row['samples']>=3 and 0<=now-row['last_seen']<120
                    and now>=max(row['first_seen']+110,row['due'] or 0)):
                return False
            limit=86400 if row['action'] in ('check_youtube','archive_verified') else 21600
            if (db.execute('SELECT 1 FROM incidents WHERE action=? AND attempted>?',(row['action'],now-limit)).fetchone()
                    or db.execute('SELECT count(*) FROM incidents WHERE attempted>?',(now-86400,)).fetchone()[0]>=4):
                db.execute("UPDATE incidents SET state='deferred',due=? WHERE id=?",(now+1800,row['id']))
                self._note(db,row['id'],now,row['action'],'deferred','COOLDOWN')
                db.commit()
                return False
            db.execute("UPDATE incidents SET state='running',attempted=?,due=NULL WHERE id=?",(now,row['id']))
            self._note(db,row['id'],now,row['action'],'running','CLAIMED')
            db.commit()
            return True

    def answer(self,item,now,state,outcome):
        need(state in ('verifying','unknown','escalated'),'BAD_OUTCOME')
        with closing(self.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            updated=db.execute("""UPDATE incidents SET state=?,outcome=? WHERE id=? AND state='running'
                            AND attempted IS NOT NULL""",(state,outcome,item['id'])).rowcount
            need(updated==1,'CLAIM_LOST')
            self._note(db,item['id'],now,item['action'],state,outcome)
            if state in ('unknown','escalated'):
                self._attention(db,item,now)
            db.commit()

    def public(self,now):
        with closing(self.connect()) as db:
            current=db.execute("""SELECT id AS incident_id,code,queue,first_seen,state,action,due AS next_check_at,
                misses,attempted,outcome,EXISTS(SELECT 1 FROM requests WHERE incident_id=incidents.id) AS asked
                FROM incidents WHERE closed IS NULL ORDER BY first_seen DESC LIMIT 80""").fetchall()
            payload=[]
            for value in current:
                q=dict(value)
                q['requestable']=not q.pop('asked') and q['action'] in CONTROL and q['state'] in ('observing','ready','deferred') and q['misses']==0 and q['attempted'] is None
                for k in ('misses','attempted','outcome'):q.pop(k)
                payload.append(q)
            recent=[dict(v) for v in db.execute('SELECT incident_id,reason AS code,action,state,at FROM audit ORDER BY seq DESC LIMIT 30')]
            events=[dict(v) for v in db.execute('SELECT name,queue,code,incident_id,occurred_at FROM events ORDER BY seq DESC LIMIT 100')]
            for item in payload:
                notice=uuid.uuid5(uuid.UUID(hex=item['incident_id']),'owner-attention').hex
                if any(e['incident_id']==notice for e in events):
                    item['attention_id']=notice
            return dict(version=1,generated_at=now,incidents=payload,events=events[::-1],recent=recent)


def _shanghai_signals(source, generated, now):
    """Read the raw collector format. A fresh envelope cannot refresh a lane."""
    if not isinstance(source, dict) or source.get('availability') != 'current':
        return
    at, checks = source.get('as_of'), source.get('checks')
    if type(at) is not int or not 0 < at <= generated or now-at > 900 or not isinstance(checks, dict):
        return
    for lane, period, offset in (('subtitle', 14400, 10), ('cleanup', 43200, 60)):
        item = checks.get(lane)
        if not isinstance(item, dict) or item.keys() != {
                'state', 'sampled_at', 'last_observed_at', 'last_failure_at', 'failed_slots'}:
            continue
        sampled, slots = item['sampled_at'], item['failed_slots']
        positive, negative = item['last_observed_at'], item['last_failure_at']
        if (type(sampled) is not int or not 0 < sampled <= at or now-sampled > 900
                or type(slots) is not int or not 0 <= slots <= 2048
                or any(type(t) is not int or not 0 < t <= sampled for t in (positive, negative) if t is not None)):
            continue
        category, state = 'oa:'+lane, item['state']
        good, bad = positive or 0, negative or 0
        latest = max(good, bad)
        shift = 8*3600 - offset
        due = ((latest+shift)//period + 1)*period - shift
        if state == 'inactive' and lane == 'subtitle':
            yield Signal(category, 'OA_POLL_INACTIVE', 'system', lane)
        elif not latest or now > due+900:
            if latest and state == 'overdue' and lane == 'subtitle' and sampled > due+900:
                yield Signal(category, 'OA_POLL_OVERDUE', 'system', lane)
        elif state in ('failed', 'repeated_failure') and bad >= good and slots:
            code = 'OA_SUBTITLE_FAILED' if lane == 'subtitle' else 'OA_RETENTION_FAILED'
            yield Signal(category, code, 'system', lane)
        elif state in ('sleeping', 'due') and good > bad and not slots:
            yield _OASuccess(category, good)


def _tokyo_signals(source, generated, now):
    """Fixed local lanes only. Never copy worker error text or infer a successful publication."""
    if not isinstance(source, dict):
        return
    slot = int(now)//14400 * 14400
    for lane, limit in (('draft', 5400), ('dynamic', 900), ('review', 900)):
        item = source.get(lane)
        if not isinstance(item, dict) or item.keys() != {
                'version', 'lane', 'state', 'code', 'started_at', 'finished_at', 'last_success_at'}:
            continue
        started, finished, success = item['started_at'], item['finished_at'], item['last_success_at']
        state, code = item['state'], item['code']
        if (type(item['version']) is not int or item['version'] != 1 or item['lane'] != lane
                or started is None or any(type(t) is not int or not 0 < t <= generated
                                          for t in (started, finished, success) if t is not None)
                or (state == 'running') != (finished is None)
                or finished is not None and (finished < started or finished < slot)
                or state != 'succeeded' and success is not None and success > started):
            continue
        category = 'oa:'+lane
        if state == 'succeeded' and code == 'NONE' and success == finished:
            yield _OASuccess(category, success)
        elif state == 'running' and code == 'NONE' and limit < now-started < 14400:
            yield Signal(category, f'OA_TOKYO_{lane.upper()}_OVERDUE', 'system', lane)
        elif (state == 'auth_failed' and code == 'AUTH' or
              state in ('failed', 'unresolved') and code in ('INTENT','TRANSPORT','INTERNAL','RECEIPT','LOCK')):
            yield Signal(category, f'OA_TOKYO_{lane.upper()}_{state.upper()}', 'system', lane)


def derive(snapshot,now,facts):
    """Build only typed signals. A missing queue or sample never clears a remote hold."""
    alerts=[]
    observed=set()
    if (not isinstance(snapshot,dict) or snapshot.get('version')!='lighthouse-observer-snapshot-v1' or
            snapshot.get('read_only') is not True or snapshot.get('provider_requests')!=0 or
            not valid_time(snapshot.get('generated_at')) or not 0<=now-snapshot['generated_at']<=120):
        return [Signal('observer','STALE_OBSERVER','system','observer','restart_observer')],{'observer'}
    observed.add('observer')
    for field, signals in (('oa_health', _shanghai_signals), ('oa_tokyo', _tokyo_signals)):
        for signal in signals(snapshot.get(field), snapshot['generated_at'], now):
            if isinstance(signal, _OASuccess):
                observed.add(signal)
            else:
                alerts.append(signal)
    if all(facts['unhealthy'].get(role) is not None for role in ACTIONS if role!='observer'):
        observed.add('workers')
    for role,queue in [('acquisition','video'),('publication','video'),('scheduler','system'),
                       ('system','system'),('tweet','tweet')]:
        if facts['unhealthy'].get(role):
            alerts.append(Signal('workers','STALE_WORKER',queue,role,ACTIONS[role]))
    observed.add('disk')
    if facts['space']<24_000_000_000:
        alerts.append(Signal('disk','DISK_LOW','system','volume','archive_verified'))
    if 'backup' in snapshot and isinstance(snapshot['backup'],dict) and snapshot['backup'].get('status'):
        observed.add('backup')
        if snapshot['backup'].get('status') not in ('verified',):
            alerts.append(Signal('backup','BACKUP_UNVERIFIED_OR_STALE','system','cloudbase'))
    access=facts['access']
    if not access['paused']:
        observed.add('youtube')
    if access['paused']:
        code=access['error_code']
        if code not in ('YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED','YOUTUBE_DOWNLOAD_RATE_LIMITED',
                         'YOUTUBE_PLAYER_CHALLENGE','YOUTUBE_SESSION_AUTH_EXPIRED'):
            code='SOURCE_PAUSED'
        permit=facts.get('approval')
        use=code=='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED' and permit is not None
        alerts.append(Signal('youtube',code,'video','gate-'+str(access['revision']),
                             'check_youtube' if use else 'notify_only',facts.get('due') if use else None))
    elif (snapshot.get('youtube_rss') or {}).get('status') in ('stale','unavailable'):
        alerts.append(Signal('youtube','YOUTUBE_RSS_STALE','system','rss'))
    # Identifiers and arbitrary errors never leave the host. Old lookup results
    # cannot become a retry, and no paid API call can be replayed here.
    if facts.get('remote_known'):observed.add('remote')
    for ident in facts.get('unresolved',[]):
        alerts.append(Signal('remote','PUBLISH_UNKNOWN','moderation',ident,'existing_flow'))
    if facts.get('jobs_known'):observed.add('job')
    for ident,queue,state,err in facts.get('jobs',[]):
        code=err if err in ('YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED','AUTH_EXPIRED',
            'YOUTUBE_SESSION_AUTH_EXPIRED','API_BUDGET_EXCEEDED','NETWORK_ERROR',
            'RETRY_EXHAUSTED_AFTER_RESTART','PROCESS_INTERRUPTED','API_RATE_LIMITED') else 'JOB_REVIEW_REQUIRED'
        alerts.append(Signal('job',code,queue,ident))
    if facts.get('overdue'):
        alerts.append(Signal('workers','QUEUE_OVERDUE','system','lease'))
    return alerts,observed


def receive(inbox,journal,now):
    # Non-root processes may submit a single opaque incident ID. Never consume
    # paths, code, action names, credentials, URLs or command arguments.
    for row in journal.public(now)['incidents']:
        p=inbox/(row['incident_id']+'.json')
        if not os.path.lexists(p):
            continue
        if not HEX.fullmatch(p.stem):
            continue
        try:
            body=json.loads(safe_read(p,512))
            if (not isinstance(body,dict) or set(body)!= {'incident_id','created_at'} or
                    body['incident_id']!=p.stem):
                continue
            journal.request(p.stem,body['created_at'],now)
        except (ValueError,TypeError,OSError,RecursionError):
            continue
        # Only a request marker is removed; the journal keeps the decision.
        if p.parent==inbox and not p.is_symlink():
            p.unlink(missing_ok=True)


def run_cycle(journal,adapter,inbox,report,now=None, *, auto=True):
    now=time.time() if now is None else now
    signals,scope=adapter.sense(now)
    new=journal.reconcile(signals,scope,now,sample_at=getattr(adapter,'sample_at',None))
    receive(inbox,journal,now)
    if auto and new:
        for item in journal.get_ready():
            latest,_=adapter.sense(now)
            selected=next((s for s in latest if s.key==item['key'] and s.action==item['action']),None)
            if not selected or selected.due and selected.due>now:
                continue
            if not adapter.allowed(selected) or not journal.claim(item,now):
                continue
            try:
                state,reason=adapter.recover(selected)
            except Exception:
                # If the system call may have run, do not guess or retry it.
                state,reason='unknown','ACTION_OUTCOME_UNKNOWN'
            journal.answer(item,max(time.time(),now),state,reason)
            break
    output=journal.public(now)
    save(report,output,0o644)
    return output
