"""Server-side coordinator for one explicitly owner-reviewed tweet image.

The browser prepares a draft, this process durably reserves dispatch, and only
then grants one send. Neither retries nor a restarted process blindly resend.
"""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import uuid
from datetime import datetime

from .db import encode
from .errors import HubError, PublishUnknown
from .evidence import sha256_file
from .locks import resource_guard
from .supervised_web import SupervisedWeb, KIND
from .machine_tweets import active_backfill


def _browser_document(path):
    try:
        meta=path.lstat()
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink!=1 or meta.st_size>262144 or
                path.resolve()!=path.absolute()):
            raise ValueError()
        with path.open('rb') as stream:
            data=stream.read(262145)
        if len(data)>262144:
            raise ValueError()
        doc=json.loads(data)
        if not isinstance(doc,dict):
            raise ValueError()
        return doc
    except (OSError,ValueError,RecursionError):
        raise HubError('WEB_PUBLICATION_EVIDENCE_INVALID',review=True) from None


def run_reviewed_tweet(settings, store, job_id):
    service = SupervisedWeb(settings, store)
    return _run_website(settings,store,job_id,service,KIND,'maintenance')


def run_machine_tweet(settings,store,job_id):
    from .machine_routes import machine_service
    job=store.get(job_id)
    if not job:raise HubError('MACHINE_QUEUE_REQUEST_INVALID')
    service=machine_service(settings,store,job['policy_version'])
    return _run_website(settings,store,job_id,service,service.kind,'machine-policy')


def _run_website(settings,store,job_id,service,kind,principal):
    with resource_guard(settings.root/'data/locks/heavy'):
        job, manifest = service._snapshot(job_id)
        known = store.query('SELECT * FROM publications WHERE job_id=? AND kind=?', (job_id, kind))
        if known and known[0]['state'] == 'completed':
            return {'state': 'completed', 'url': known[0]['external_url'], 'external_id': known[0]['external_id'], 'sent': False}
        attempt_id = str(uuid.uuid4())
        folder = settings.root/'media'/job_id/'website-attempts'/attempt_id
        folder.mkdir(parents=True, mode=0o700)
        unresolved=bool(known and known[0]['state']!='rejected')
        spec = {'version': 'bilibili-ui-transport-v1', 'job_id': job_id, 'attempt_id': attempt_id,
                'mode': 'lookup' if unresolved else 'publish', 'source_url': manifest['source_url'],
                'target_site_uid': manifest['target_site_uid'], 'target_name': manifest['target_name'],
                'file': manifest['render']['png'], 'artifact_sha256': manifest['render']['sha256'], 'caption': manifest['caption']}
        if principal=='machine-policy':
            posted=datetime.fromisoformat(job['payload']['post']['created_at'].replace('Z','+00:00')).timestamp()
            expires=posted+service.policy()['max_post_age_seconds']
            # run_machine_tweet() is called with the parent tweet_process id, so
            # the authorization is looked up on the job's own source id.
            auth=active_backfill(settings,job)
            if auth:
                expires=max(expires,auth['not_after'])
                spec['owner_backfill']={'source_id':job['source_id'],'authorized_at':auth['authorized_at'],
                    'not_after':auth['not_after'],'reference':auth['reference']}
                store.audit('owner','owner_backfill_authorized',job_id,json.dumps(
                    {'source_id':job['source_id'],'not_after':auth['not_after'],'reference':auth['reference']},
                    ensure_ascii=False))
            spec.update(machine_policy=service.version,dispatch_expires_at=expires)
        # The browser does not inherit relay/API or maintenance credentials.
        env = {k: os.environ[k] for k in ('PATH', 'PLAYWRIGHT_BROWSERS_PATH', 'TEMP', 'TMP', 'TMPDIR') if k in os.environ}
        env.update(HUB_ROOT=str(settings.root), BILIBILI_EXPECTED_SITE_UID=manifest['target_site_uid'],
                   HUB_BROWSER_CHANNEL=settings.config.get('web_browser_channel','chromium'),
                   XDG_CONFIG_HOME='/tmp/lighthouse-browser-config',XDG_CACHE_HOME='/tmp/lighthouse-browser-cache')
        proc = subprocess.Popen(['node', str(settings.root/'adapters/browser_publisher.mjs')],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        reserved = unresolved
        try:
            proc.stdin.write(encode(spec).encode('utf-8')); proc.stdin.close()
            deadline = time.monotonic()+18*60
            preparation_deadline = time.monotonic()+300
            while time.monotonic()<deadline:
                result_file = folder/'result.json'
                if result_file.exists():
                    outcome = _browser_document(result_file)
                    if outcome.get('state') in ('published_visible', 'existing_visible'):
                        evidence = outcome.get('evidence')
                        if not isinstance(evidence,dict):
                            raise HubError('WEB_PUBLICATION_EVIDENCE_INVALID',review=True)
                        evidence_file = folder/'visible-result.json'
                        with evidence_file.open('x',encoding='utf-8') as out:
                            out.write(encode(evidence));out.flush();os.fsync(out.fileno())
                        if not reserved:
                            permit = service.reserve(principal, job_id, site_uid=spec['target_site_uid'],
                                artifact_sha256=spec['artifact_sha256'], caption_sha256=manifest['caption_sha256'])
                            if not permit['can_click_publish']:raise PublishUnknown()
                            reserved = True
                        return service.record_visible(principal, job_id, evidence_file)
                    if reserved:
                        if outcome.get('error_code')=='AUTH_EXPIRED':
                            store.event('auth.expired',{'job_id':job_id,'component':'bilibili_website'},dedup_key='web-auth:'+job_id)
                        raise PublishUnknown()
                    error=outcome.get('error_code')
                    safe=error if isinstance(error,str) and re.fullmatch('[A-Z][A-Z0-9_]{0,95}',error) else 'WEB_PUBLICATION_BLOCKED'
                    raise HubError(safe, review=principal=='maintenance')
                ready = folder/'ready.json'
                if ready.exists() and not reserved:
                    actual = _browser_document(ready)
                    if (actual.get('attempt_id') != attempt_id or actual.get('site_uid') != spec['target_site_uid'] or
                            actual.get('artifact_sha256') != spec['artifact_sha256'] or
                            actual.get('caption_sha256') != manifest['caption_sha256']):
                        raise HubError('SUPERVISED_WEBSITE_DRAFT_MISMATCH', review=True)
                    permit = service.reserve(principal, job_id, site_uid=spec['target_site_uid'],
                        artifact_sha256=spec['artifact_sha256'], caption_sha256=manifest['caption_sha256'])
                    if not permit['can_click_publish']:raise PublishUnknown()
                    reserved = True
                    tmp = folder/'commit.partial'
                    tmp.write_text(encode({'action': 'publish', 'attempt_id': attempt_id,
                                          'artifact_sha256': spec['artifact_sha256']}), 'utf-8')
                    tmp.replace(folder/'commit.json')
                if proc.poll() is not None:
                    if reserved:raise PublishUnknown()
                    raise HubError('WEB_BROWSER_EXITED_BEFORE_DISPATCH', review=True)
                if not ready.exists() and time.monotonic()>preparation_deadline:
                    if reserved:raise PublishUnknown()
                    raise HubError('WEB_DRAFT_PREPARATION_TIMEOUT', retryable=True)
                time.sleep(0.25)
            raise PublishUnknown() if reserved else HubError('WEB_DRAFT_PREPARATION_TIMEOUT', retryable=True)
        except (HubError,OSError,TypeError,ValueError,RecursionError) as exc:
            code=exc.code if isinstance(exc,HubError) else 'WEB_PUBLICATION_IO_ERROR'
            if not isinstance(code,str) or not re.fullmatch('[A-Z][A-Z0-9_]{0,95}',code):
                code='WEB_PUBLICATION_BLOCKED'
            store.audit(principal,'web_dispatch_interrupted',job_id,
                        encode({'reserved':reserved,'attempt_id':attempt_id,'code':code}))
            if reserved:
                raise PublishUnknown() from None
            if isinstance(exc,HubError):
                raise
            raise HubError(code,review=True) from None
        finally:
            # The result is written before the Node transport's finally closes
            # Chromium. Give that cleanup its bounded natural exit window first.
            if proc.poll() is None:
                try:proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=5)
