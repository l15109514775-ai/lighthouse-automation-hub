"""Durable per-recipient intents for job status messages.

The existing owner ledger hosts these additional tables. No event text, QQ
destination, binding secret or notification preference is persisted here.
"""
import os
import sqlite3
import stat
import uuid
from datetime import datetime


def _uuid(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError('Invalid job notice identity')
    return value


def position(at, event_id):
    if not isinstance(at, str):
        raise ValueError('Invalid job cursor')
    stamp = datetime.fromisoformat(at.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('Timezone required')
    return stamp, _uuid(event_id)


def job_events(value):
    if not isinstance(value, dict) or value.get('enabled') is not True:
        raise ValueError('Job notifications disabled')
    events = value.get('events')
    if not isinstance(events, list) or len(events) > 50:
        raise ValueError('Invalid job notification count')
    previous = None
    for event in events:
        if not isinstance(event, dict) or event.get('event') not in ('started', 'completed', 'failed'):
            raise ValueError('Invalid job notification type')
        if type(event.get('member_eligible')) is not bool:
            raise ValueError('Job notification scope migration required')
        for key in ('job_id', 'request_id', 'member_id', 'owner_id'):
            _uuid(event.get(key))
        current = position(event.get('created_at'), event.get('id'))
        if previous is not None and current <= previous:
            raise ValueError('Unsorted job notifications')
        previous = current
    return events


def same_event(before, after):
    fields = ('id', 'event', 'created_at', 'request_id', 'job_id', 'member_id', 'owner_id')
    return all(before[k] == after[k] for k in fields)


class JobReceipts:
    def __init__(self, path, legacy=None):
        if not path.is_file() or path.resolve() != path.absolute():
            raise ValueError('Job receipt ledger missing or unsafe')
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Unexpected receipt ledger')
        self.db = sqlite3.connect(path.absolute().as_uri()+'?mode=rw', uri=True, timeout=5)
        try:
            if not os.path.samestat(info, path.lstat()):
                raise ValueError('Ledger changed')
            self.db.execute('PRAGMA synchronous=FULL')
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                names = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'notices', 'cursor'} <= names:
                    raise ValueError('Invalid notification ledger')
                if bool('job_delivery' in names) != bool('job_progress' in names):
                    raise ValueError('Incomplete notification ledger')
                if 'job_delivery' not in names:
                    self.db.execute("""CREATE TABLE job_delivery (
                        event_id TEXT NOT NULL, lane TEXT NOT NULL CHECK(lane IN ('owner','member')),
                        stamp TEXT NOT NULL, request_id TEXT NOT NULL, job_id TEXT NOT NULL,
                        actor_id TEXT NOT NULL, destination_hash TEXT,
                        state TEXT NOT NULL CHECK(state IN ('sending','uncertain','sent','held','skipped')),
                        reason TEXT NOT NULL, message_id TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY(event_id,lane))""")
                    self.db.execute("""CREATE TABLE job_progress (
                        id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT, event_id TEXT)""")
                    at, eid = (legacy or {}).get('at'), (legacy or {}).get('id')
                    if at is not None or eid is not None:
                        position(at, eid)
                    self.db.execute("INSERT INTO job_progress VALUES(1,?,?)", (at, eid))
                self.cursor()
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def cursor(self):
        row = self.db.execute('SELECT stamp,event_id FROM job_progress WHERE id=1').fetchone()
        if not row:
            raise ValueError('Job notification cursor missing')
        if row != (None, None):
            position(*row)
        return row

    def pending(self, event, lane):
        row = self.db.execute("""SELECT stamp,request_id,job_id,actor_id FROM job_delivery
                                WHERE event_id=? AND lane=?""", (event['id'],lane)).fetchone()
        if row and row != (event['created_at'],event['request_id'],event['job_id'],event[lane+'_id']):
            raise ValueError('Job notice identity changed')
        return not row

    def reserve(self, event, lane, destination_hash=None, *, state='sending', reason='dispatch'):
        if state not in ('sending', 'held', 'skipped') or (state == 'sending' and not destination_hash):
            raise ValueError('Invalid job delivery intent')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if not self.pending(event, lane):
                return False
            self.db.execute("""INSERT INTO job_delivery (
                event_id,lane,stamp,request_id,job_id,actor_id,destination_hash,state,reason)
                VALUES(?,?,?,?,?,?,?,?,?)""", (event['id'],lane,event['created_at'],event['request_id'],
                event['job_id'],event[lane+'_id'],destination_hash,state,reason))
            return True

    def before_send_cancel(self, event_id, lane):
        with self.db:
            result = self.db.execute("""UPDATE job_delivery SET state='held',
                reason='binding_changed_before_send',updated_at=CURRENT_TIMESTAMP
                WHERE event_id=? AND lane=? AND state='sending'""",(event_id,lane))
            if result.rowcount != 1:
                raise ValueError('Job delivery already settled')

    def finish(self, event_id, lane, message_id=None):
        if message_id is not None and (not isinstance(message_id, str) or not message_id or len(message_id)>200):
            raise ValueError('Invalid QQ receipt')
        status, reason = ('sent','receipt') if message_id else ('uncertain','receipt_unknown')
        with self.db:
            result = self.db.execute("""UPDATE job_delivery SET state=?,reason=?,message_id=?,
                updated_at=CURRENT_TIMESTAMP WHERE event_id=? AND lane=? AND state='sending'""",
                (status,reason,message_id,event_id,lane))
            if result.rowcount != 1:
                raise ValueError('Job delivery already settled')

    def advance(self, event):
        # Never resume an interrupted 'sending'. It needs independent review.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if any(self.pending(event, k) for k in ('owner','member')):
                raise ValueError('Job delivery missing recipient')
            current = self.cursor()
            if current[0] is None or position(event['created_at'],event['id']) > position(*current):
                self.db.execute('UPDATE job_progress SET stamp=?,event_id=? WHERE id=1',
                                (event['created_at'],event['id']))

    def status(self):
        return dict(self.db.execute('SELECT state,count(*) FROM job_delivery GROUP BY state'))
