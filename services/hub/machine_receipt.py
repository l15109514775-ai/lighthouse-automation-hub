"""Match an interrupted dispatch to its committed X parent. No platform calls."""
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .db import encode


KINDS = {
    'machine-tweet-v1':'dynamic_website_machine_v1',
    'machine-tweet-v2':'dynamic_website_machine_v2',
    'machine-tweet-v3-api':'dynamic_website_machine_v3_api',
    'machine-tweet-v4-api-relations':'dynamic_website_machine_v4_api_relations',
}


def _matches(parent, receipt, child):
    try:
        payload=json.loads(parent['payload'])
        if not isinstance(payload,dict):
            return False
        if 'post' in payload and payload['post']['id']!=parent['source_id']:
            return False
        if 'url' in payload:
            src=urlsplit(payload['url'])
            if (src.scheme!='https' or src.hostname not in ('x.com','www.x.com','twitter.com','www.twitter.com')
                    or src.username or src.password or
                    not src.path.rstrip('/').endswith('/status/'+parent['source_id'])):
                return False
        job = json.loads(parent['result'])
        request = json.loads(child['payload'])
        manifest = job['machine_web']
        evidence = job['website_publication_evidence']
        result = job['publication']
        version = child['policy_version']
        account = receipt['account_id']
        ident = receipt['external_id']
        link = receipt['external_url']
        generation=re.fullmatch(re.escape(version)+r'(?::source-([1-9][0-9]{0,3}))?',parent['policy_version'])
        if not generation or generation[1] is not None and not 2<=int(generation[1])<=1000:
            return False
        path=Path(evidence['file'])
        if (evidence['observer']!='server_browser_ui' or not path.is_absolute() or '..' in path.parts
                or path.name not in ('visible-result.json','result.json')
                or path.parts[-5:-2]!=('media',parent['job_id'],'website-attempts')
                or str(uuid.UUID(path.parent.name))!=path.parent.name):
            return False
        prior=json.loads(child['result'])
        if not isinstance(prior,dict) or prior.get('parent_job_id',parent['job_id'])!=parent['job_id']:
            return False
        for recorded in (prior,prior.get('reconciled_result',{})):
            if (not isinstance(recorded,dict) or recorded.get('external_id') not in (None,ident)
                    or recorded.get('url') not in (None,link)):
                return False
        key = hashlib.sha256(encode(['bilibili','x',parent['source_id'],account,KINDS[version]]).encode()).hexdigest()
        return (
            parent['state']=='completed' and parent['stage']=='machine_publication_visible'
            and parent['source_platform']=='x' and parent['job_type']=='tweet_process' and parent['queue']=='tweet'
            and job['machine_dispatch_job_id']==child['job_id']
            and child['source_platform']=='machine_web' and child['job_type']=='tweet_machine_publish'
            and child['queue']=='tweet' and child['source_id']==request['parent_job_id']==parent['job_id']
            and request['version']==manifest['policy']==result['policy']==version
            and re.fullmatch('[0-9a-f]{64}',request['manifest_sha256'])
            and request['manifest_sha256']==manifest['manifest_sha256']
            and re.fullmatch('[0-9a-f]{64}',evidence['sha256'])
            and receipt['state']==manifest['state']==result['state']=='completed'
            and receipt['idempotency_key']==key and receipt['kind']==KINDS[version]
            and receipt['source_id']==parent['source_id'] and receipt['source_platform']=='x'
            and receipt['platform']=='bilibili' and result['transport']=='website_ui'
            and re.fullmatch('site_uid:[0-9]{1,25}',account)
            and re.fullmatch('[0-9]{1,25}',ident)
            and parent['external_publish_id']==manifest['external_publish_id']==result['external_id']==ident
            and child['external_publish_id'] in (None,ident)
            and link==manifest['external_url']==result['url']
            and link.rstrip('/') in ('https://t.bilibili.com/'+ident,'https://www.bilibili.com/opus/'+ident))
    except (KeyError,IndexError,ValueError,TypeError,AttributeError,RecursionError):
        return False


def matching_dispatch(db, job, response):
    """No browser return value can replace a committed and bound receipt."""
    if not isinstance(response,dict) or response.get('state')!='completed':
        return False
    child=db.execute('SELECT * FROM jobs WHERE job_id=?',(job['job_id'],)).fetchone()
    if (not child or child['state']!='processing' or not child['lease_owner']
            or child['lease_owner']!=job.get('lease_owner') or child['attempts']!=job['attempts']
            or (child['lease_until'] or 0)<=time.time() or child['source_id']!=job['source_id']):
        return False
    parent=db.execute('SELECT * FROM jobs WHERE job_id=?',(child['source_id'],)).fetchone()
    receipts=db.execute("SELECT * FROM publications WHERE job_id=? AND state<>'rejected'",
                        (child['source_id'],)).fetchall()
    return bool(parent and len(receipts)==1 and _matches(parent,receipts[0],child)
                and receipts[0]['external_id']==response.get('external_id')
                and receipts[0]['external_url']==response.get('url')
                and not db.execute("""SELECT 1 FROM publications WHERE platform='bilibili' AND account_id=?
                                      AND external_id=? AND job_id<>? LIMIT 1""",
                                      (receipts[0]['account_id'],receipts[0]['external_id'],parent['job_id'])).fetchone())


def reconcile_child(db, child, *, recovery=False):
    """Called under the existing write transaction. Only recovery owns processing."""
    if (child['job_type']!='tweet_machine_publish' or child['source_platform']!='machine_web'
            or child['queue']!='tweet' or child['state']!=('processing' if recovery else 'publish_unknown')):
        return None
    parent = db.execute('SELECT * FROM jobs WHERE job_id=?',(child['source_id'],)).fetchone()
    if not parent:
        return None
    rows = db.execute("SELECT * FROM publications WHERE job_id=? AND state<>'rejected'",
                      (parent['job_id'],)).fetchall()
    if not rows and parent['state'] not in ('completed','publish_unknown'):
        return None
    if len(rows)==1 and rows[0]['state'] in ('dispatching','unknown') and parent['state']=='publish_unknown':
        return 'publish_unknown'
    if len(rows)!=1 or not _matches(parent,rows[0],child):
        return 'conflict'
    row=rows[0]
    if db.execute("""SELECT 1 FROM publications WHERE platform=? AND account_id=?
                     AND external_id=? AND idempotency_key<>? LIMIT 1""",
                  (row['platform'],row['account_id'],row['external_id'],row['idempotency_key'])).fetchone():
        return 'conflict'
    try:
        result=json.loads(child['result'])
    except (ValueError,TypeError,RecursionError):
        return 'conflict'
    if not isinstance(result,dict):
        return 'conflict'
    result.update(parent_job_id=parent['job_id'],previous_dispatch_state=child['state'],
                  previous_dispatch_error=child['error_code'],
                  reconciled_result=dict(state='completed',external_id=row['external_id'],
                                         url=row['external_url'],sent=False))
    now=time.time()
    changed=db.execute("""UPDATE jobs SET state='completed',error_code=NULL,result=?,external_publish_id=?,
        stage='machine_website_reconciled',updated_at=?,lease_owner=NULL,lease_until=NULL
        WHERE job_id=? AND state=? AND updated_at=? AND lease_owner IS ? AND attempts=?""",
        (encode(result),row['external_id'],now,child['job_id'],child['state'],child['updated_at'],
         child['lease_owner'],child['attempts'])).rowcount
    if changed!=1:
        raise RuntimeError('MACHINE_RECEIPT_CHILD_CHANGED')
    db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
               (now,'worker:tweet','machine_receipt_reconciled',child['job_id'],
                encode({'parent':parent['job_id'],'external_id':row['external_id'],'sent':False})))
    return 'completed'


def reconcile_waiting_child(db,parent_id,version):
    child=db.execute("""SELECT * FROM jobs WHERE source_platform='machine_web' AND source_id=?
        AND job_type='tweet_machine_publish' AND policy_version=? AND state='publish_unknown'""",
        (parent_id,version)).fetchone()
    return reconcile_child(db,child) if child else None
