"""Bounded RSS candidates retained across polling and restarts."""
import os
import uuid
import json
import time

from adapters.youtube_rss_replay import CHISE, SOURCE, instant, observe, gate_code, PLAYER_STATES
from .db import encode
from .errors import HubError

PROCESSING_CODES = frozenset({
    'YOUTUBE_NATURAL_POST_LIVE_NOT_READY', 'YOUTUBE_RSS_NOT_ENDED',
    'YOUTUBE_RSS_PUBLICATION_TIME_CHANGED', 'YOUTUBE_RSS_DURATION_UNCONFIRMED',
})
WAITING = ('pending','waiting_for_end','upcoming','retry','waiting_for_processing')


def record(db, ident, action, data):
    db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
               (time.time(),'worker:rss',action,ident,encode(data)))


def refresh_entry(db, entry, feed_sha):
    ident=entry['video_id']
    row=db.execute('SELECT * FROM replay_rss_candidates_v1 WHERE video_id=?',(ident,)).fetchone()
    if not row or row['state'] not in WAITING:
        return
    previous=json.loads(row['entry'])
    if (previous['channel_id']!=CHISE or previous['video_id']!=ident or entry['channel_id']!=CHISE
            or instant(entry['published_at'])<=instant(previous['published_at'])):
        return
    record(db,ident,'rss_entry_updated',{'previous':previous,'feed_sha':row['feed_sha'],'new_sha':feed_sha})
    db.execute('UPDATE replay_rss_candidates_v1 SET entry=?,feed_sha=? WHERE video_id=?',
               (encode(entry),feed_sha,ident))


def wait_processing(db, ident, code):
    attempts=db.execute("SELECT count(*) FROM audit WHERE target=? AND action='rss_wait_processing'",(ident,)).fetchone()[0]
    if attempts>=6:
        return 'held',0
    delay=min(1800*(2**attempts),14400)
    record(db,ident,'rss_wait_processing',{'code':code,'delay':delay,'observation':attempts+1})
    return 'waiting_for_processing',delay


def admit(db,ident,raw):
    s=raw['snippet'];live=raw['liveStreamingDetails'];t=raw['source_evidence']['checked_at']
    changed=db.execute("""INSERT INTO youtube_videos(video_id,channel_id,title,published_at,url,state,first_seen_at,
        last_seen_at,source_api,metadata,duration,actual_start,actual_end)
        VALUES(?,?,?,?,?,'ended',?,?,?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET
        state='ended',title=excluded.title,published_at=excluded.published_at,last_seen_at=excluded.last_seen_at,
        source_api=excluded.source_api,metadata=excluded.metadata,duration=excluded.duration,
        actual_start=excluded.actual_start,actual_end=excluded.actual_end,last_api_check=NULL
        WHERE youtube_videos.channel_id=excluded.channel_id AND youtube_videos.state!='ended'""",
        (ident,CHISE,s['title'],s['publishedAt'],'https://www.youtube.com/watch?v='+ident,t,t,SOURCE,
         encode(raw),raw['contentDetails']['duration'],live['actualStartTime'],live['actualEndTime'])).rowcount
    if changed!=1:raise HubError('RSS_EXISTING_SOURCE_REQUIRES_RECONCILIATION',review=True)


def route_check(db,ident,mode,now,*,max_attempts=4):
    if db.execute("SELECT 1 FROM publications WHERE source_platform='youtube' AND source_id=?",(ident,)).fetchone():
        return 'already_registered'
    if mode=='public':
        prior=db.execute("""SELECT * FROM jobs WHERE job_type='rss_track_check_v2'
            AND source_platform='maintenance' AND policy_version='replay-fifo-v4' AND source_id=?""",
            (ident+':public',)).fetchone()
        if prior:
            # Re-use an ended observation only if the previous public check
            # proved processing. Never consume a second dedicated attempt.
            outcome=json.loads(prior['result'])
            if (prior['state']!='completed' or prior['lease_owner'] or
                    outcome.get('candidate_state')!='waiting_for_processing' or
                    outcome.get('error_code') not in PROCESSING_CODES or prior['attempts']>=max_attempts):
                return 'held'
            record(db,ident,'rss_public_check_resumed',{'previous':outcome,'attempts':prior['attempts']})
            db.execute("""UPDATE jobs SET state='pending',stage='rss_recheck_due',error_code=NULL,
                updated_at=?,next_run=? WHERE job_id=?""",(now,now,prior['job_id']))
            return 'pending_public'
    job_id=str(uuid.uuid4())
    added=db.execute("INSERT OR IGNORE INTO jobs(job_id,source_platform,source_id,job_type,queue,state,created_at,updated_at,policy_version,payload) VALUES(?,'maintenance',?,'rss_track_check_v2','video','pending',?,?,'replay-fifo-v4',?)",
               (job_id,ident+':'+mode,now,now,encode({'mode':mode,'video_id':ident}))).rowcount
    if not added:return 'held'
    return 'pending_'+mode


def collect(store, feed, since, *, max_attempts=4):
    if feed['channel_id']!=CHISE:
        raise HubError('YOUTUBE_CHANNEL_IDENTITY_MISMATCH',review=True)
    qualified=os.getenv('HUB_RSS_TRACK_POLICY')=='chise-v2'
    if qualified and store.query('SELECT paused FROM youtube_acquisition_access WHERE singleton=1')[0]['paused']:
        return {'access_paused':1}
    now=time.time()
    with store.transaction() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS replay_rss_candidates_v1(
            video_id TEXT PRIMARY KEY, entry TEXT NOT NULL, feed_sha TEXT NOT NULL,
            state TEXT NOT NULL, next_check REAL NOT NULL, error_code TEXT)''')
        for entry in feed['videos']:
            if entry['channel_id']!=CHISE:
                raise HubError('YOUTUBE_CHANNEL_IDENTITY_MISMATCH',review=True)
            if instant(entry['published_at'])<since:
                continue
            refresh_entry(db,entry,feed['feed_sha256'])
            db.execute("""INSERT OR IGNORE INTO replay_rss_candidates_v1 SELECT ?,?,?,'pending',0,NULL
                WHERE NOT EXISTS(SELECT 1 FROM replay_fifo_v4 WHERE source_id=?)""",
                (entry['video_id'],encode(entry),feed['feed_sha256'],entry['video_id']))
    rows=store.query("""SELECT * FROM replay_rss_candidates_v1 WHERE state IN
        ('pending','waiting_for_end','upcoming','retry','waiting_for_processing') AND next_check<=?
        ORDER BY next_check,video_id LIMIT 4""",(now,))
    counts={}
    for candidate in rows:
        if qualified and store.query('SELECT paused FROM youtube_acquisition_access WHERE singleton=1')[0]['paused']:
            counts['access_paused']=1
            break
        ident=candidate['video_id']
        error=None
        player_status=None
        retry_after=None
        try:
            state,raw=observe(json.loads(candidate['entry']),candidate['feed_sha'])
        except HubError as exc:
            error=exc.code
            player_status=getattr(exc,'player_status',None)
            retry_after=exc.retry_after or None
            state='retry' if exc.retryable else 'held'
            raw=None
        watch_error=error
        restricted=gate_code(error) if qualified else None
        if restricted:
            from .youtube_access import AcquisitionAccess
            from .config import Settings
            gate=AcquisitionAccess(Settings.load(),store)
            gate.trip(restricted,None,retry_after=retry_after)
        with store.transaction() as db:
            current=db.execute('SELECT * FROM replay_rss_candidates_v1 WHERE video_id=?',(ident,)).fetchone()
            if not current or any(current[k]!=candidate[k] for k in ('state','next_check','entry','feed_sha')):
                continue
            delay=1800
            if db.execute('SELECT 1 FROM replay_fifo_v4 WHERE source_id=?',(ident,)).fetchone():
                state='already_registered'
            elif restricted:
                state='held'
            elif error in PROCESSING_CODES or state=='retry':
                state,delay=wait_processing(db,ident,error)
            elif qualified and (raw or error in ('YOUTUBE_RSS_SIGN_IN_REQUIRED','YOUTUBE_RSS_PUBLIC_DETAILS_INCOMPLETE')):
                state=route_check(db,ident,'public' if raw else 'dedicated',time.time(),max_attempts=max_attempts)
                error='RSS_CHECK_ALREADY_CONSUMED' if state=='held' else None
            elif raw:
                admit(db,ident,raw)
            if watch_error:
                status=player_status if isinstance(player_status,str) and player_status in PLAYER_STATES else 'UNKNOWN' if player_status else None
                record(db,ident,'rss_watch_decision_v1',dict(stage='anonymous_watch',player_status=status,
                    code=watch_error,decision=state,
                    scope='acquisition' if restricted else 'candidate',gate=restricted,
                    feed_sha=candidate['feed_sha']))
            db.execute('UPDATE replay_rss_candidates_v1 SET state=?,next_check=?,error_code=? WHERE video_id=?',
                       (state,time.time()+delay,error,ident))
        if error and state=='held':
            store.event('review.required',{'source_id':ident,'code':error},dedup_key='rss-watch:'+ident+':'+error)
        counts[state]=counts.get(state,0)+1
        if restricted:
            break
    return counts
