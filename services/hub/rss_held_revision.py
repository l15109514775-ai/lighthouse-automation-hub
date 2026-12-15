"""Update source metadata without granting a retry. Never create or reset queue jobs."""
import json
import re
import time
from adapters.youtube_rss_replay import CHISE, instant
from .db import encode
from .errors import HubError
from .rss_replay_discovery import record, admit


def _held(db,ident):
    row=db.execute("SELECT * FROM replay_rss_candidates_v1 WHERE video_id=? AND state='held' "
                   "AND error_code='YOUTUBE_RSS_PLAYER_UNKNOWN'",(ident,)).fetchone()
    if not row:
        return None
    for table,field in (('replay_fifo_v4','source_id'),('publications','source_id'),
                        ('source_tombstones','source_id'),('youtube_videos','video_id')):
        if db.execute(f'SELECT 1 FROM {table} WHERE {field}=? LIMIT 1',(ident,)).fetchone():
            return None
    if db.execute("SELECT 1 FROM jobs WHERE source_id IN (?,?,?) LIMIT 1",
                  (ident,ident+':public',ident+':dedicated')).fetchone():
        return None
    return row


def refresh_held(db,entry,feed_sha):
    ident=entry['video_id']
    row=_held(db,ident)
    if not row or row['feed_sha']==feed_sha:
        return False
    try:
        old=json.loads(row['entry'])
        if (not re.fullmatch(r'[A-Za-z0-9_-]{11}',ident) or
                not re.fullmatch('[a-f0-9]{64}',feed_sha) or not re.fullmatch('[a-f0-9]{64}',row['feed_sha']) or
                not instant(old['published_at'])<instant(entry['published_at'])<=time.time()
                or any(item['video_id']!=ident or item['channel_id']!=CHISE or
                       item['source_api']!='youtube-official-atom' or item['state']!='unknown' or
                       item['url']!='https://www.youtube.com/watch?v='+ident or
                       not isinstance(item['title'],str) or not 0<len(item['title'])<=1000 or
                       set(item)!={'video_id','channel_id','published_at','source_api','state','url','title'}
                       for item in (old,entry))):
            return False
    except (KeyError,ValueError,TypeError,AttributeError,HubError):
        return False
    changed=db.execute("""UPDATE replay_rss_candidates_v1 SET entry=?,feed_sha=?
        WHERE video_id=? AND state='held' AND error_code=? AND entry=? AND feed_sha=?""",
        (encode(entry),feed_sha,ident,row['error_code'],row['entry'],row['feed_sha'])).rowcount
    if changed!=1:
        raise HubError('RSS_HELD_REVISION_CHANGED',review=True)
    record(db,ident,'rss_held_entry_updated_v1',dict(previous=old,feed_sha=row['feed_sha'],
           new_sha=feed_sha,new_published_at=entry['published_at'],state='held',error_code=row['error_code']))
    return True


def accept_verified_revision(db,ident,probe_id,receipt):
    """Caller holds the original lease and operator approval, and checks the request ledger."""
    from .rss_track_check_v2 import validate
    row=_held(db,ident)
    if not row:
        raise HubError('RSS_HELD_REVISION_CHANGED',review=True)
    revision=db.execute("SELECT outcome FROM audit WHERE target=? AND action='rss_held_entry_updated_v1' "
                        "ORDER BY seq DESC LIMIT 1",(ident,)).fetchone()
    if not revision or json.loads(revision['outcome'])['new_sha']!=row['feed_sha']:
        raise HubError('RSS_HELD_REVISION_REQUIRED',review=True)
    raw=validate(receipt,json.loads(row['entry']),row['feed_sha'],{'job_id':probe_id},'dedicated')
    if (receipt.get('challenge_prompt') is not False or receipt.get('human_verification') is not False
            or receipt.get('initial_status')!='OK' or receipt.get('error') or receipt.get('http_status') is not None
            or db.execute('SELECT paused FROM youtube_acquisition_access WHERE singleton=1').fetchone()[0]
            or db.execute("SELECT paused FROM pipelines WHERE name='video'").fetchone()[0]):
        raise HubError('RSS_HELD_REVISION_NOT_READY',review=True)
    admit(db,ident,raw)
    changed=db.execute("""UPDATE replay_rss_candidates_v1 SET state='ended',error_code=NULL,next_check=?
                    WHERE video_id=? AND state='held' AND error_code=? AND feed_sha=? AND entry=?""",
                    (time.time(),ident,row['error_code'],row['feed_sha'],row['entry'])).rowcount
    if changed!=1:
        raise HubError('RSS_HELD_REVISION_CHANGED',review=True)
    record(db,ident,'rss_dual_track_admitted_v2',dict(source_id=ident,mode='dedicated',probe_id=probe_id,
           feed_sha256=row['feed_sha'],watch_sha256=raw['source_evidence']['watch_sha256'],
           tracks=[{k:t[k] for k in ('kind','format_id','http','checked_bytes')} for t in receipt['tracks']],
           candidate_state='ended'))
