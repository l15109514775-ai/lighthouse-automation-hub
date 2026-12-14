from pathlib import Path
import hashlib
import re
import time
from .db import encode
from .errors import HubError, PublishRejected, PublishUnknown
from .evidence import sha256_file
from .locks import resource_guard


# A receipt and its job are committed in separate transactions. Both the
# scheduler and reconciler must find a terminal receipt left by a crash.
PENDING_VIDEO_FROM = """ FROM publications p JOIN jobs j ON j.job_id=p.job_id
    WHERE p.platform='bilibili' AND p.kind='video'
    AND j.state!='completed'
    AND p.source_platform=j.source_platform AND p.source_id=j.source_id
    AND (j.external_publish_id IS NULL OR p.external_id IS NULL OR j.external_publish_id=p.external_id)
    AND (p.state IN ('dispatching','unknown','awaiting_moderation','upload_pending')
         OR (p.state IN ('completed','failed') AND p.external_id IS NOT NULL
             AND j.state IN ('publish_unknown','awaiting_moderation','upload_pending')))"""


def _check_job(job, current):
    if not current or any(current[k]!=job[k] for k in ('source_platform','source_id','job_type','policy_version')):
        raise HubError('PUBLICATION_BINDING_CHANGED',review=True)
    if job.get('lease_owner') or current['lease_owner'] or current['state']=='processing':
        if (not job.get('lease_owner') or current['lease_owner']!=job['lease_owner']
                or current['state']!='processing' or current['attempts']!=job['attempts']
                or (current['lease_until'] or 0)<=time.time()):
            raise HubError('PUBLICATION_LEASE_LOST',review=True)
    elif current['state']!='pending' or job['state']!='pending':
        raise HubError('PUBLICATION_JOB_NOT_PENDING',review=True)
    if current['external_publish_id'] is not None:
        raise HubError('PUBLICATION_BINDING_CHANGED',review=True)


def _valid_receipt(response,kind,*,lookup=False):
    if not isinstance(response,dict):
        return False
    ident,url,state=response.get('external_id'),response.get('url'),response.get('state')
    if not isinstance(ident,str) or not ident or ident.strip()!=ident:
        return False
    if url is not None and (not isinstance(url,str) or not url.startswith('https://')):
        return False
    if kind=='video' and (not re.fullmatch(r'BV[A-Za-z0-9]{10}',ident)
                          or url not in (None,'https://www.bilibili.com/video/'+ident)):
        return False
    if lookup and state=='failed':
        return response.get('error_code')=='BILIBILI_MODERATION_REJECTED'
    return state in ('completed','awaiting_moderation','upload_pending') and response.get('error_code') is None


def _replace_receipt(db,previous,state,external_id=None,url=None):
    # Preserve any newer observation, including a platform receipt committed
    # while the sender was waiting on HTTP. Never turn it back into a rejection.
    changed=db.execute("""UPDATE publications SET state=?,external_id=?,external_url=COALESCE(?,external_url),updated_at=?
        WHERE idempotency_key=? AND job_id=? AND platform=? AND source_platform=? AND source_id=?
        AND account_id=? AND kind=? AND state=? AND updated_at=? AND external_id IS ? AND external_url IS ?""",
        (state,external_id,url,time.time(),previous['idempotency_key'],previous['job_id'],previous['platform'],
         previous['source_platform'],previous['source_id'],previous['account_id'],previous['kind'],
         previous['state'],previous['updated_at'],previous['external_id'],previous['external_url'])).rowcount
    if changed!=1:
        raise PublishUnknown()


class Publishing:
    def __init__(self, settings, store, adapter):
        self.settings, self.store, self.adapter = settings, store, adapter

    def submit(self, job, artifact, account_id, kind):
        if self.settings.dry_run:
            return {'state':'dry_run','sent':False}
        cfg = self.settings.config
        if not cfg['auto_publish'] or not cfg['first_publish_accepted']:
            raise HubError('FIRST_PUBLISH_ACCEPTANCE_REQUIRED', review=True)
        if account_id not in cfg['authorized_bilibili_accounts']:
            raise HubError('TARGET_ACCOUNT_NOT_AUTHORIZED', review=True)
        file = Path(artifact['file']).resolve()
        if not file.is_relative_to((self.settings.root / 'media').resolve()) or not file.is_file():
            raise HubError('PUBLISH_ARTIFACT_PATH_INVALID', review=True)
        actual = sha256_file(file)
        review = self.store.query('SELECT * FROM publication_reviews WHERE job_id=?', (job['job_id'],))
        if (not review or review[0]['review_kind'] != 'human' or not review[0]['reviewer'] or not review[0]['rights_evidence']
                or review[0]['account_id'] != account_id or review[0]['artifact_sha256'] != actual
                or (job['result'].get('rights_evidence') and review[0]['rights_evidence']!=job['result']['rights_evidence'])
                or artifact.get('sha256') != actual or review[0]['source_sha256'] != job['result'].get('source_sha256')):
            raise HubError('PUBLISH_REVIEW_EVIDENCE_REQUIRED', review=True)
        def revalidate():
            if kind=='video':
                from .video_reviews import VideoReviews
                current=self.store.get(job['job_id'])
                _check_job(job,current)
                VideoReviews(self.settings,self.store).verify_approval(current,artifact,account_id)
        revalidate()
        if self.adapter.account_identity() != account_id:
            raise HubError('TARGET_ACCOUNT_IDENTITY_MISMATCH', review=True)
        return self._dispatch(job, artifact, account_id, kind, revalidate=revalidate)

    def _dispatch(self, job, artifact, account_id, kind, *, revalidate=None):
        # Internal transport state machine; never exposed as an API or MCP tool.
        # Tests exercise this with an in-memory fake platform, without fabricating human reviews.
        key = hashlib.sha256(encode(['bilibili',job['source_platform'],job['source_id'],account_id,kind]).encode()).hexdigest()
        # The private upload happens before the final dispatch reservation.
        # Serialize it per business key without holding SQLite over network I/O.
        with resource_guard(Path(self.store.path).parent/'locks'/'publication-dispatch'/key):
            return self._dispatch_locked(key,job,artifact,account_id,kind,revalidate)

    def _dispatch_locked(self,key,job,artifact,account_id,kind,revalidate):
        identity=(key,job['job_id'],'bilibili',job['source_platform'],job['source_id'],account_id,kind)
        match="""SELECT * FROM publications WHERE idempotency_key=?
                 OR (platform,source_platform,source_id,account_id,kind)=(?,?,?,?,?)"""
        params=(key,*identity[2:])
        known=self.store.query(match,params)
        if known:
            row=known[0]
            if len(known)!=1 or tuple(row[k] for k in ('idempotency_key','job_id','platform','source_platform',
                                                      'source_id','account_id','kind'))!=identity:
                raise HubError('PUBLICATION_BINDING_CHANGED',review=True)
            if row['state']!='rejected':
                return self.reconcile(key,expected=row)
            if row['external_id'] is not None or row['external_url'] is not None:
                raise PublishUnknown()
            # Count dispatch reservations, including explicit rejections after
            # restart. A legacy rejection without an audit entry counts as one.
            attempts=self.store.query("""SELECT COUNT(*) n FROM audit
                WHERE target=? AND action='publication_dispatch_reserved'""",(key,))[0]['n']
            if max(1,attempts)>=self.settings.config.get('max_attempts',4):
                raise HubError('PUBLICATION_REJECTION_LIMIT',review=True)
        _check_job(job,self.store.get(job['job_id']))
        prepare=getattr(self.adapter,'prepare',None)
        if prepare is not None:
            prepare(key,artifact)
        # A long upload cannot outlive a revoked review or changed source/metadata.
        if revalidate is not None:
            revalidate()
        with self.store.transaction() as db:
            _check_job(job,db.execute('SELECT * FROM jobs WHERE job_id=?',(job['job_id'],)).fetchone())
            if known!=[dict(row) for row in db.execute(match,params)]:
                raise PublishUnknown()
            if not known:
                db.execute('INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (*identity,'dispatching',None,None,time.time()))
            else:
                _replace_receipt(db,known[0],'dispatching')
                if attempts==0:
                    db.execute("""INSERT INTO audit(at,principal,action,target,outcome)
                        VALUES(?,'worker','publication_dispatch_reserved',?,'legacy_rejection')""",(time.time(),key))
            db.execute("""INSERT INTO audit(at,principal,action,target,outcome)
                VALUES(?,'worker','publication_dispatch_reserved',?,'dispatching')""",(time.time(),key))
            reservation=db.execute('SELECT * FROM publications WHERE idempotency_key=?',(key,)).fetchone()
        def review_before_send():
            revalidate()
            _check_job(job,self.store.get(job['job_id']))
            if self.store.query(match,params)!=[dict(reservation)]:
                raise PublishUnknown()
        try:
            reviewed_send=getattr(self.adapter,'send_reviewed',None)
            response = reviewed_send(key,artifact,review_before_send) if reviewed_send and revalidate else self.adapter.send(key, artifact)
            if not _valid_receipt(response,kind):
                raise PublishUnknown()
        except PublishRejected:
            with self.store.transaction() as db:
                _replace_receipt(db,reservation,'rejected')
            raise
        except BaseException:
            with self.store.transaction() as db:
                _replace_receipt(db,reservation,'unknown')
            raise PublishUnknown() from None
        with self.store.transaction() as db:
            _replace_receipt(db,reservation,response['state'],response['external_id'],response.get('url'))
        return response

    def reconcile(self, key, *, expected=None):
        rows = self.store.query('SELECT * FROM publications WHERE idempotency_key=?', (key,))
        if not rows:
            raise HubError('PUBLICATION_NOT_FOUND', review=True)
        previous = rows[0]
        if expected is not None and previous!=expected:
            raise PublishUnknown()
        if previous['state'] == 'completed':
            response={'state':'completed','external_id':previous['external_id'],'url':previous['external_url']}
            if not _valid_receipt(response,previous['kind']):
                raise PublishUnknown()
            return response
        if previous['state'] not in ('dispatching','unknown','upload_pending','awaiting_moderation','failed'):
            raise HubError('PUBLICATION_NOT_RECONCILABLE',review=True)
        try:
            response = self.adapter.lookup(key, previous['external_id'])
        except HubError:
            # Keep auth, budget and rate-limit evidence while the publication record stays unresolved.
            raise
        except Exception:
            raise PublishUnknown() from None
        if (not _valid_receipt(response,previous['kind'],lookup=True) or
                previous['external_id'] not in (None, response['external_id'])):
            # Even not-found is not proof of absence after an asynchronous timeout.
            raise PublishUnknown()
        with self.store.transaction() as db:
            _replace_receipt(db,previous,response['state'],response['external_id'],response.get('url'))
        return response
