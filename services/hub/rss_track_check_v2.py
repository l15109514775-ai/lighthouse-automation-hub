"""Leased video-queue admission. Commit the one-shot reservation before any HTTP."""
import json
import os
import re
import subprocess
import sys
import time

from adapters.youtube_rss_replay import CHISE, SOURCE, trusted
from .db import encode
from .errors import HubError
from .rss_replay_discovery import admit, anonymous_only, route_check, wait_processing, PROCESSING_CODES, login_first
from .source_controls import source_paused
from .youtube_access import AcquisitionAccess


def require(test, code):
    if not test:
        raise HubError(code,review=True)


def verify_watch(result,entry,feed_sha,job,mode):
    vid=entry['video_id']
    require(result.get('job_id')==job['job_id'] and result.get('source_id')==vid and
            result.get('mode')==mode and
            result.get('dedicated_session_loaded') is (mode=='dedicated') and result.get('live_status')=='was_live',
            'RSS_TRACK_RECEIPT_INVALID')
    raw=result.get('verified_watch',{})
    require(trusted(SOURCE,raw),'RSS_TRACK_SOURCE_INVALID')
    proof=raw['source_evidence']
    require(raw['id']==vid and proof['atom']==entry and proof['feed_sha256']==feed_sha and
            0<=time.time()-proof['checked_at']<=300,'RSS_TRACK_SOURCE_STALE')
    return raw


def validate(result, entry, feed_sha, job, mode):
    require(result.get('ok') is True and result.get('stage')=='verified','RSS_TRACK_RECEIPT_INVALID')
    raw=verify_watch(result,entry,feed_sha,job,mode)
    tracks=result.get('tracks',[])
    require(len(tracks)==2 and {t['kind'] for t in tracks}=={'audio','video'} and
            all(t['http']==206 and t['checked_bytes']==1024 and re.fullmatch(r'[0-9]+',t['format_id']) for t in tracks),
            'RSS_TRACK_RANGE_INVALID')
    return raw


def public_codec_gap(receipt,row,job):
    """Only consider a fresh public observation with an explicit metadata gap."""
    if not isinstance(receipt,dict):
        return False
    count=receipt.get('format_count')
    index=receipt.get('codec_index')
    if not (receipt.get('ok') is False and receipt.get('initial_status')=='OK'
            and receipt.get('stage')=='plan' and receipt.get('plan_fault')=='codec_metadata_incomplete'
            and receipt.get('codec_field') in ('video','audio','both')
            and type(count) is int and type(index) is int and 0<=index<count<=300
            and receipt.get('human_verification') is False and receipt.get('challenge_prompt') is False
            and receipt.get('http_status') is None and receipt.get('tracks')==[]
            and os.getenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED')=='1'):
        return False
    try:
        verify_watch(receipt,json.loads(row['entry']),row['feed_sha'],job,'public')
    except (HubError,ValueError,KeyError,TypeError,AttributeError,OverflowError,RecursionError):
        return False
    return True


def run(settings,store,job):
    mode=job['payload']['mode'];vid=job['payload']['video_id']
    require(os.getenv('HUB_RSS_TRACK_POLICY')=='chise-v2' and mode in ('public','dedicated') and
            re.fullmatch('[A-Za-z0-9_-]{11}',vid) and job['source_id']==vid+':'+mode and
            not source_paused(settings.root,'youtube',CHISE),'RSS_TRACK_SCOPE_CHANGED')
    route=job['payload'].get('route')
    if route is not None or login_first():
        require(login_first() and route in ('login_first','owner_once') and mode=='dedicated' and
                os.getenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED')=='1','RSS_TRACK_SCOPE_CHANGED')
    def current(db):
        lease=db.execute('SELECT state,lease_owner,lease_until FROM jobs WHERE job_id=?',(job['job_id'],)).fetchone()
        require(lease and lease['state']=='processing' and lease['lease_owner']==job['lease_owner'] and
                lease['lease_until']>time.time(),'RSS_TRACK_LEASE_CHANGED')
        return db.execute('SELECT * FROM replay_rss_candidates_v1 WHERE video_id=?',(vid,)).fetchone()
    with store.transaction() as db:
        row=current(db)
        require(row and json.loads(row['entry'])['channel_id']==CHISE,'RSS_TRACK_CANDIDATE_CHANGED')
        prior=db.execute("SELECT outcome FROM audit WHERE action='rss_dual_track_admitted_v2' AND target=?",(vid,)).fetchone()
        if prior:return json.loads(prior['outcome'])
        interrupted=row['state']=='checking_'+mode
        if interrupted:
            db.execute("UPDATE replay_rss_candidates_v1 SET state='held',error_code='RSS_TRACK_CHECK_INTERRUPTED_REVIEW' WHERE video_id=?",(vid,))
        else:
            require(row['state']=='pending_'+mode,'RSS_TRACK_ATTEMPT_ALREADY_CONSUMED')
            db.execute("UPDATE replay_rss_candidates_v1 SET state=?,error_code=? WHERE video_id=?",
                       ('checking_'+mode,'RSS_TRACK_CHECK_INTERRUPTED_REVIEW',vid))
            db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                       (time.time(),'worker:acquisition','rss_track_check_started_v2',vid,encode({'mode':mode,'job_id':job['job_id']})))
    require(not interrupted,'RSS_TRACK_CHECK_INTERRUPTED_REVIEW')
    error=None;receipt=None;raw=None
    try:
        proc=subprocess.run([sys.executable,'-B','-m','adapters.rss_track_probe_v2',job['job_id'],vid,mode,job['lease_owner']],
                            capture_output=True,timeout=155)
        require(proc.returncode==0 and len(proc.stdout)<=65536,'RSS_TRACK_CHILD_INTERRUPTED')
        receipt=json.loads(proc.stdout)
        require(isinstance(receipt,dict),'RSS_TRACK_RECEIPT_INVALID')
        if not receipt.get('ok'):
            code=receipt.get('error','')
            raise HubError(code if re.fullmatch('[A-Z][A-Z0-9_]{2,96}',code) else 'RSS_TRACK_CHILD_INTERRUPTED',review=True)
        raw=validate(receipt,json.loads(row['entry']),row['feed_sha'],job,mode)
    except HubError as exc:error=exc.code
    except (OSError,subprocess.TimeoutExpired):
        error='RSS_TRACK_CHILD_INTERRUPTED'
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError,RecursionError):
        error='RSS_TRACK_RECEIPT_INVALID'
    gate=AcquisitionAccess(settings,store)
    if route and error:
        if error in ('YOUTUBE_SESSION_ACCOUNT_PIN_MISMATCH','YOUTUBE_SESSION_UNAVAILABLE','YOUTUBE_SESSION_AUTH_EXPIRED'):
            gate.trip('YOUTUBE_SESSION_UNAVAILABLE',job['job_id'])
        elif (error=='YOUTUBE_RSS_PLAYER_UNKNOWN' and isinstance(receipt,dict) and
              receipt.get('initial_status')=='LOGIN_REQUIRED'):
            error='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'
    if mode=='dedicated' and error=='YOUTUBE_RSS_SIGN_IN_REQUIRED':
        error='YOUTUBE_SESSION_AUTH_EXPIRED'
        gate.trip(error,job['job_id'])
    if error in ('YOUTUBE_PLAYER_CHALLENGE','YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED','YOUTUBE_DOWNLOAD_RATE_LIMITED'):
        gate.trip('YOUTUBE_DOWNLOAD_RATE_LIMITED' if error.endswith('RATE_LIMITED') else 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED',job['job_id'])
    with store.transaction() as db:
        now=current(db)
        require(now and now['state']=='checking_'+mode and now['entry']==row['entry'] and now['feed_sha']==row['feed_sha'],
                'RSS_TRACK_CANDIDATE_CHANGED')
        exists=db.execute('SELECT 1 FROM replay_fifo_v4 WHERE source_id=?',(vid,)).fetchone() or db.execute(
            "SELECT 1 FROM publications WHERE source_platform='youtube' AND source_id=?",(vid,)).fetchone()
        note={'job_id':job['job_id'],'source_id':vid,'mode':mode,'error_code':error}
        if error and isinstance(receipt,dict):
            # No raw exception, page text, signed URL, or credential crosses this boundary.
            details={k:receipt[k] for k in ('format_count','av_formats','http_responses','provider_requests','http_status','codec_index')
                     if type(receipt.get(k)) is int and 0 <= receipt[k] <= 10000}
            if receipt.get('codec_field') in ('video','audio','both'):
                details['codec_field']=receipt['codec_field']
            for k in ('initial_status','stage','live_status','plan_fault'):
                value=receipt.get(k)
                if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_]{1,64}',value):
                    details[k]=value
            db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                       (time.time(),'worker:acquisition','rss_track_check_rejected',vid,encode({**note,'details':details})))
        delay=1800
        if exists:state='already_registered'
        elif raw is not None:
            require(not source_paused(settings.root,'youtube',CHISE) and
                    not db.execute('SELECT paused FROM youtube_acquisition_access WHERE singleton=1').fetchone()[0],
                    'RSS_TRACK_SCOPE_CHANGED')
            admit(db,vid,raw);state='ended'
            note.update(tracks=receipt['tracks'],feed_sha256=row['feed_sha'],watch_sha256=raw['source_evidence']['watch_sha256'])
            db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                       (time.time(),'worker:acquisition','rss_dual_track_admitted_v2',vid,encode(note)))
        elif mode=='public' and (error in ('YOUTUBE_RSS_SIGN_IN_REQUIRED','YOUTUBE_RSS_PUBLIC_DETAILS_INCOMPLETE')
                or (error=='YOUTUBE_NATURAL_CODEC_METADATA_INCOMPLETE' and public_codec_gap(receipt,row,job))):
            if (anonymous_only(db,vid) or source_paused(settings.root,'youtube',CHISE) or
                    db.execute('SELECT paused FROM youtube_acquisition_access WHERE singleton=1').fetchone()[0]):
                state='held'
            else:
                state=route_check(db,vid,'dedicated',time.time())
        elif error=='YOUTUBE_RSS_ORDINARY_VIDEO':state='ordinary'
        elif (route=='login_first' and error in PROCESSING_CODES and
              job['attempts']<settings.config['max_attempts'] and isinstance(receipt,dict) and
              receipt.get('dedicated_session_loaded') is True and not receipt.get('human_verification') and
              not receipt.get('challenge_prompt') and receipt.get('http_status') is None and
              receipt.get('initial_status') in ('OK','LIVE_STREAM_OFFLINE') and
              not db.execute('SELECT paused FROM youtube_acquisition_access WHERE singleton=1').fetchone()[0]):
            if error=='YOUTUBE_RSS_NOT_ENDED':
                # RSS timestamp changes wake the wait sooner. Keep long streams
                # from consuming the finite attempt allowance at every feed tick.
                state='waiting_for_end'
                delay=(7200,21600,43200)[min(2,max(0,job['attempts']-1))]
            else:
                state,delay=wait_processing(db,vid,error)
        elif mode=='public' and error in PROCESSING_CODES and job['attempts'] < settings.config['max_attempts']:
            state,delay=wait_processing(db,vid,error)
        else:state='held'
        db.execute('UPDATE replay_rss_candidates_v1 SET state=?,error_code=?,next_check=? WHERE video_id=?',
                   (state,error if state in ('held','waiting_for_processing') else None,time.time()+delay,vid))
    if state=='held':raise HubError(error or 'RSS_TRACK_CHECK_HELD',review=True)
    return {**note,'candidate_state':state}
