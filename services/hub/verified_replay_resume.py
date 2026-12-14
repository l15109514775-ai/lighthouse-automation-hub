"""One maintenance-authorized local continuation of a verified, exhausted V4 download."""
import hashlib
import json
from pathlib import Path
import re
import stat
import time
import uuid

from .db import encode
from .errors import HubError


KEY = 'verified_local_resume_v1'
ARMED = 'YOUTUBE_VERIFIED_LOCAL_RESUME_AUTHORIZED'
ARM_ACTION = 'arm_verified_local_resume'
CLAIM_ACTION = 'claim_verified_local_resume'
DOWNLOAD = 'youtube_replay_download_v4'
POLICY = 'replay-fifo-v4'


def require(condition):
    if not condition:
        raise HubError('YOUTUBE_VERIFIED_LOCAL_RESUME_EVIDENCE_CHANGED', review=True)


def no_publication(db, source, job, checksum):
    if db.execute('SELECT 1 FROM publications WHERE job_id=? OR (source_platform=? AND source_id=?)',
                  (job,'youtube',source)).fetchone():
        return False
    # Groups and delivery outputs are initialized lazily on an installation's first replay.
    checks = (
        ('replay_part_groups_v5','source_id=? OR download_job_id=?',(source,job)),
        ('replay_delivery_outputs_v5','job_id=?',(job,)),
        ('bilibili_uploads','artifact_sha256=? OR instr(publication_key,?) OR instr(metadata,?)',(checksum,source,source)),
    )
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return not any(name in tables and db.execute('SELECT 1 FROM '+name+' WHERE '+where+' LIMIT 1',args).fetchone()
                   for name,where,args in checks)


def check_registered(db, row, verified, permit, fifo_state):
    require(row['job_type']==DOWNLOAD and row['source_platform']=='youtube' and row['queue']=='video'
            and row['policy_version']==POLICY and row['stage']=='youtube_whole_verified'
            and not row['lease_owner'] and row['lease_until'] is None and not row['external_publish_id'])
    require(verified.get('state')=='verified' and verified['binding']['job_id']==row['job_id']
            and verified['binding']['video_id']==row['source_id']
            and verified['source_asset']['sha256']==permit['source_sha256']
            and verified['receipt']['source_to_merged_packet_coverage_verified'] is True)
    candidate=db.execute('SELECT * FROM replay_fifo_v4 WHERE candidate_id=?',(permit['candidate_id'],)).fetchone()
    require(candidate and candidate['state']==fifo_state and candidate['source_id']==row['source_id']
            and candidate['download_job_id']==row['job_id'] and candidate['target_uid']==permit['target_uid']
            and candidate['publication_job_id'] is None
            and no_publication(db,row['source_id'],row['job_id'],permit['source_sha256']))
    require(candidate['reason']==('RETRY_EXHAUSTED_AFTER_RESTART' if fifo_state=='hold' else None))
    custody=db.execute('SELECT operation_id,binding_sha256,record_sha256,record FROM youtube_track_custody_v4 WHERE job_id=?',
                       (row['job_id'],)).fetchone()
    require(custody and custody['operation_id']==permit['custody_operation_id']
            and custody['binding_sha256']==hashlib.sha256(encode(verified['binding']).encode()).hexdigest()
            and hashlib.sha256(custody['record'].encode()).hexdigest()==permit['custody_sha256']==custody['record_sha256']
            and json.loads(custody['record'])['verified_receipt']['sha256']==permit['verified_sha256'])


def check_files(root, job, verified_sha256, source_sha256, custody):
    folder=Path(root)/'media'/job/'youtube-whole-v4'
    require(folder.resolve()==folder and str(uuid.UUID(job))==job)
    for reference in (custody['merged'],custody['verified_receipt'],*custody['tracks']):
        path=Path(reference['file'])
        require(path.parent==folder and path.resolve()==path)
        st=path.stat()
        require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and
                (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)==
                tuple(reference[k] for k in ('device','inode','bytes','mtime_ns','ctime_ns')))
    ref=custody['verified_receipt']
    require(Path(ref['file'])==folder/'verified.json' and ref['bytes']<=300000
            and hashlib.sha256((folder/'verified.json').read_bytes()).hexdigest()==verified_sha256==ref['sha256']
            and Path(custody['merged']['file'])==folder/'original.mp4' and custody['merged']['sha256']==source_sha256
            and custody['state']=='releasing' and len(custody['tracks'])==2
            and custody['progress']=={a['file']:'pending' for a in custody['tracks']})


def arm(store, root, *, job_id, source_id, candidate_id, target_uid, expected_attempts,
        source_sha256, verified_sha256, reference, apply=False):
    require(str(uuid.UUID(job_id))==job_id and str(uuid.UUID(candidate_id))==candidate_id
            and re.fullmatch('[A-Za-z0-9_-]{11}',source_id) and re.fullmatch('[0-9]{1,20}',target_uid)
            and re.fullmatch('[A-Za-z0-9_.-]{1,100}',reference) and type(expected_attempts) is int and expected_attempts>0
            and all(re.fullmatch('[a-f0-9]{64}',v) for v in (source_sha256,verified_sha256)))
    prior=store.query('SELECT outcome FROM audit WHERE action=? AND target=? ORDER BY seq DESC LIMIT 1',(ARM_ACTION,job_id))
    if prior:
        p=json.loads(prior[0]['outcome'])
        require(p['reference']==reference and p['source_id']==source_id and p['job_id']==job_id and
                p['expected_attempts']==expected_attempts and p['target_uid']==target_uid and p['candidate_id']==candidate_id
                and p['verified_sha256']==verified_sha256 and p['source_sha256']==source_sha256)
        return {'status':'already_recorded','reference':reference}
    records=store.query('SELECT operation_id,record_sha256,record FROM youtube_track_custody_v4 WHERE job_id=?',(job_id,))
    require(len(records)==1)
    op=records[0]
    check_files(root,job_id,verified_sha256,source_sha256,json.loads(op['record']))
    permit={'job_id':job_id,'source_id':source_id,'candidate_id':candidate_id,'target_uid':target_uid,
            'expected_attempts':expected_attempts,'source_sha256':source_sha256,'verified_sha256':verified_sha256,
            'custody_operation_id':op['operation_id'],'custody_sha256':op['record_sha256'],
            'track_release':'existing_verified_merge_policy','reference':reference,'local_only':True}
    def check(db):
        row=db.execute('SELECT * FROM jobs WHERE job_id=?',(job_id,)).fetchone()
        require(row and row['source_id']==source_id and row['attempts']==expected_attempts and row['state']=='failed'
                and row['error_code']=='RETRY_EXHAUSTED_AFTER_RESTART')
        result=json.loads(row['result'])
        require(KEY not in result and result.get('download_performed') is True and result.get('publish_performed') is False)
        check_registered(db,row,result['youtube_download_v4'],permit,'hold')
        return result
    if not apply:
        db=store.connect()
        try:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN');check(db)
        finally:
            db.close()
        return {'status':'ready','reference':reference}
    with store.transaction() as db:
        result=check(db)
        require(not db.execute('SELECT 1 FROM audit WHERE action=? AND target=?',(ARM_ACTION,job_id)).fetchone())
        now=time.time()
        result[KEY]={'state':'armed','permit':permit}
        db.execute('UPDATE jobs SET state=?,error_code=?,result=?,next_run=?,updated_at=? WHERE job_id=?',
                   ('retry_scheduled',ARMED,encode(result),now,now,job_id))
        db.execute("UPDATE replay_fifo_v4 SET state='download_queued',reason=NULL,updated_at=? WHERE candidate_id=?",
                   (now,candidate_id))
        db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                   (now,'maintenance',ARM_ACTION,job_id,encode(permit)))
    return {'status':'armed','reference':reference}


def take_authorized(store, db, max_attempts, now):
    row=db.execute("""SELECT * FROM jobs WHERE queue='video' AND source_platform='youtube' AND job_type=?
        AND policy_version=? AND state='retry_scheduled' AND error_code=? AND stage='youtube_whole_verified'
        AND attempts=? AND next_run<=? ORDER BY created_at,job_id LIMIT 1""",
        (DOWNLOAD,POLICY,ARMED,max_attempts,now)).fetchone()
    if not row:
        return None
    from .locks import require_queue_lock
    require_queue_lock(store,'video')
    jid=row['job_id']
    try:
        result=json.loads(row['result']);marker=result[KEY];permit=marker['permit']
        require(marker['state']=='armed' and permit['local_only'] is True and permit['job_id']==jid
                and permit['source_id']==row['source_id'] and permit['expected_attempts']==max_attempts)
        require(db.execute("SELECT 1 FROM audit WHERE principal='maintenance' AND action=? AND target=? AND outcome=?",
                           (ARM_ACTION,jid,encode(permit))).fetchone())
        require(not db.execute('SELECT 1 FROM audit WHERE action=? AND target=?',(CLAIM_ACTION,jid)).fetchone())
        check_registered(db,row,result['youtube_download_v4'],permit,'download_queued')
    except (HubError,KeyError,TypeError,ValueError):
        code='YOUTUBE_VERIFIED_LOCAL_RESUME_EVIDENCE_CHANGED'
        db.execute("UPDATE jobs SET state='awaiting_review',error_code=?,updated_at=? WHERE job_id=?",(code,now,jid))
        db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                   (now,'worker','verified_local_resume_rejected',jid,code))
        db.execute('INSERT INTO events(event_id,name,occurred_at,data) VALUES(?,?,?,?)',
                   (str(uuid.uuid4()),'review.required',now,encode({'job_id':jid,'queue':'video','code':code})))
        return None
    record=db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                      (now,'worker',CLAIM_ACTION,jid,encode(permit)))
    marker.update(state='consumed',claim_audit_seq=record.lastrowid)
    db.execute('UPDATE jobs SET result=?,error_code=NULL WHERE job_id=?',(encode(result),jid))
    return row


def attempt_allowed(store, current, maximum):
    if 1<=current['attempts']<=maximum:
        return True
    if current['attempts']!=maximum+1 or current['job_type']!=DOWNLOAD:
        return False
    marker=current['result'].get(KEY) or {}
    if not isinstance(marker,dict) or marker.get('state')!='consumed' or type(marker.get('claim_audit_seq')) is not int:
        return False
    permit=marker.get('permit')
    if (not isinstance(permit,dict) or permit.get('job_id')!=current['job_id'] or permit.get('source_id')!=current['source_id']
            or permit.get('expected_attempts')!=maximum or permit.get('local_only') is not True):
        return False
    return bool(store.query("SELECT 1 FROM audit WHERE seq=? AND principal='worker' AND action=? AND target=? AND outcome=?",
                            (marker['claim_audit_seq'],CLAIM_ACTION,current['job_id'],encode(permit))))


def main():
    import argparse
    from .config import Settings
    from .db import Store
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('job-id','source-id','candidate-id','target-uid','source-sha256','verified-sha256','reference'):
        parser.add_argument('--'+name,required=True)
    parser.add_argument('--expected-attempts',required=True,type=int)
    parser.add_argument('--apply',action='store_true')
    args=vars(parser.parse_args())
    settings=Settings.load()
    require(settings.db_path.is_file() and settings.config['max_attempts']==args['expected_attempts']
            and settings.config['target_bilibili_site_uid']==args['target_uid'])
    print(json.dumps(arm(Store(settings.db_path),settings.root,**args)))


if __name__=='__main__':
    main()
