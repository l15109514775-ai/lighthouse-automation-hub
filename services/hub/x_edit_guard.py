"""One last, transactional X edit-chain check before authorizing a click.

Only top-level posts identify edits. Replies and quoted context stay separate.
This guard can deny a reservation, never grant one or mark a job published.
"""
import json
import re

from .errors import HubError


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9]{1,30}', value) is not None


def _history(source_id, post):
    if not _identifier(source_id) or not isinstance(post, dict) or post.get('id') != source_id:
        raise HubError('X_EDIT_HISTORY_NOT_VERIFIED', review=True)
    # Old, pre-API records did not carry an edit array. Missing is different
    # from a supplied array that is empty, ambiguous or inconsistent.
    ids = post.get('edit_history_tweet_ids', [source_id])
    if (not isinstance(ids, list) or not ids or not all(map(_identifier, ids))
            or len(set(ids)) != len(ids) or source_id not in ids):
        raise HubError('X_EDIT_HISTORY_NOT_VERIFIED', review=True)
    return ids


def require_unreserved_edit(db, job, account_id, *, confirmed_retry_key=None):
    """Run inside the same BEGIN IMMEDIATE that will insert the reservation."""
    if not db.in_transaction:
        raise HubError('X_EDIT_RESERVATION_TRANSACTION_REQUIRED', review=True)
    sid = job['source_id']
    post = job['payload'].get('post')
    ids = _history(sid, post)
    if job['payload'].get('source_api') == 'x-v2-official' and 'edit_history_tweet_ids' not in post:
        raise HubError('X_EDIT_HISTORY_NOT_VERIFIED', review=True)
    if ids[-1] != sid:
        raise HubError('X_EDIT_LATEST_REVIEW_REQUIRED', review=True)
    current = db.execute("""SELECT payload FROM jobs WHERE job_id=? AND source_platform='x'
        AND job_type='tweet_process' AND source_id=?""", (job['job_id'],sid)).fetchone()
    if not current or json.loads(current[0]) != job['payload']:
        raise HubError('X_EDIT_SOURCE_CHANGED', review=True)

    # Inspect only X tweet parents, not model requests, media, or references.
    # Include older generations so a revision seen in reverse order and a
    # partial edit chain spanning three captures cannot evade the check.
    links = {}
    unsafe = set()
    orphaned = set()
    bound = {tuple(item) for item in db.execute("""SELECT job_id,source_id FROM publications
        WHERE platform='bilibili' AND source_platform='x'""")}
    for row in db.execute("""SELECT j.job_id, j.source_id, j.state, j.external_publish_id,
            CASE WHEN json_valid(j.payload) THEN json_extract(j.payload,'$.post.id') END,
            CASE WHEN json_valid(j.payload) THEN json_type(j.payload,'$.post.edit_history_tweet_ids') END,
            CASE WHEN json_valid(j.payload) THEN json_extract(j.payload,'$.post.edit_history_tweet_ids') END
        FROM jobs j WHERE j.source_platform='x' AND j.job_type='tweet_process'"""):
        prior, ident, state, external, original, kind, raw = row
        if (external or state=='publish_unknown') and (prior,ident) not in bound:
            orphaned.add(ident)
        if kind is None:
            continue
        versions = json.loads(raw) if kind=='array' else []
        try:
            _history(ident, {'id':original,'edit_history_tweet_ids':versions})
        except HubError:
            # A broken unrelated capture must not stall every author.
            unsafe.add(ident)
            unsafe.update(v for v in versions if _identifier(v))
            continue
        if sid in versions and versions[-1]!=sid and (prior,ident) not in bound:
            raise HubError('X_EDIT_LATEST_REVIEW_REQUIRED', review=True)
        for value in versions:
            links.setdefault(value,set()).add(ident)
            links.setdefault(ident,set()).add(value)
    aliases = set(ids)
    pending = list(aliases)
    while pending:
        for value in links.get(pending.pop(), ()):
            if value not in aliases:
                aliases.add(value)
                pending.append(value)
    if aliases & (unsafe | orphaned):
        raise HubError('X_EDIT_CHAIN_RECONCILE_REQUIRED', review=True)
    for source, in db.execute("SELECT source_id FROM source_tombstones WHERE source_platform='x'"):
        if source != sid and source in aliases:
            raise HubError('X_EDIT_CHAIN_OWNER_HOLD', review=True)
    for source, prior_job, key, state, external in db.execute("""SELECT source_id,job_id,idempotency_key,state,
            external_id FROM publications WHERE source_platform='x' AND platform='bilibili' AND account_id=?""",
            (account_id,)):
        if source not in aliases:
            continue
        # Only SupervisedWeb may pass this key, after its existing operator
        # nonacceptance checks. A backfill date override does not authorize edits.
        if (confirmed_retry_key and key==confirmed_retry_key and prior_job==job['job_id']
                and source==sid and state=='rejected' and not external):
            continue
        raise HubError('X_EDIT_CHAIN_RECONCILE_REQUIRED', review=True)
