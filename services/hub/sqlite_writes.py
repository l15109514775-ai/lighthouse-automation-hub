"""SQLite admission and diagnostics. No transaction body is replayed."""
import logging
import random
import re
import sqlite3
import time


logger = logging.getLogger(__name__)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(levelname)s %(name)s %(message)s'))
    logger.addHandler(handler)
logger.propagate = False


def is_busy(error):
    code = getattr(error, 'sqlite_errorcode', None)
    return (isinstance(error, sqlite3.OperationalError) and type(code) is int
            and code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def diagnostic(stage, error, *, job=None):
    # Never include exception messages, SQL parameters, payloads or HTTP data.
    reason = getattr(error, 'sqlite_errorname', None) or getattr(error, 'code', None)
    if not isinstance(reason, str) or not re.fullmatch('[A-Z][A-Z0-9_]{0,95}', reason):
        reason = type(error).__name__
    ident = (job or {}).get('job_id', '')
    phase = (job or {}).get('stage', '')
    logger.warning('stage=%s error=%s job=%s phase=%s', stage, reason,
                   ident if isinstance(ident,str) and re.fullmatch('[a-f0-9-]{36}',ident) else '-',
                   phase if isinstance(phase,str) and re.fullmatch('[a-z][a-z0-9_]{0,79}',phase) else '-')


def begin_write(db):
    try:
        db.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as error:
        if db.in_transaction or not is_busy(error):
            raise
        diagnostic('begin_write_wait', error)
        time.sleep(random.uniform(0.15, 0.45))
        # A single additional admission attempt. The normal busy_timeout still
        # bounds each try and the caller's transaction has never been entered.
        db.execute('BEGIN IMMEDIATE')
