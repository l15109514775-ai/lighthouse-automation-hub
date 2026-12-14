"""Public Atom discovery and corroboration using the channel's public watch page."""
from datetime import datetime
import hashlib
import http.client
import json
import re
import time

from adapters.safe_https import open_request
from services.hub.errors import HubError

SOURCE = 'youtube-atom-watch-v1'
API = 'youtube-data-v3-official'
CHISE = 'UCoW8qQy80mKH0RJTKAK-nNA'
MAX_PAGE = 6 * 1024 * 1024


def require(condition, code='YOUTUBE_RSS_EVIDENCE_INVALID'):
    if not condition:
        raise HubError(code, review=True)


def instant(value):
    require(isinstance(value,str))
    try:
        parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
        require(parsed.tzinfo is not None)
        return parsed.timestamp()
    except (ValueError, OverflowError):
        raise HubError('YOUTUBE_RSS_EVIDENCE_INVALID',review=True) from None


def track_durations(player):
    """Keep only duration evidence, never signed playback links."""
    result = {'audio': set(), 'video': set()}
    for fmt in (player.get('streamingData') or {}).get('adaptiveFormats', []):
        kind = str(fmt.get('mimeType', '')).split('/', 1)[0]
        value = fmt.get('approxDurationMs')
        if kind in result and isinstance(value, str) and re.fullmatch('[1-9][0-9]{0,9}', value):
            result[kind].add(int(value))
    return {kind: sorted(values) for kind, values in result.items()}


def verify_duration(proof, video, microformat):
    seconds, display = video['lengthSeconds'], microformat['lengthSeconds']
    require(all(isinstance(v,str) and re.fullmatch('[1-9][0-9]{0,6}',v) for v in (seconds,display)))
    if seconds == display:
        return
    # YouTube also reports rounded playback seconds and a ceiling for the
    # display. Require both track families to corroborate the playback value.
    evidence = proof.get('track_ms', {})
    require(int(display)==int(seconds)+1 and set(evidence)=={'audio','video'} and
            all(isinstance(values,list) and 1<=len(values)<=64 and
                all(type(ms) is int and abs(ms-int(seconds)*1000)<=500 for ms in values)
                for values in evidence.values()), 'YOUTUBE_RSS_DURATION_UNCONFIRMED')


def project(proof):
    """Derive the existing queue's metadata fields from retained source evidence."""
    a=proof['atom']
    v=proof['video']
    m=proof['microformat']
    live=m['liveBroadcastDetails']
    require(proof['version']==SOURCE and all(re.fullmatch('[a-f0-9]{64}',proof[k])
            for k in ('feed_sha256','watch_sha256')))
    require(a['channel_id']==v['channelId']==m['externalChannelId']==CHISE and
            re.fullmatch('[A-Za-z0-9_-]{11}',a['video_id']) and v['videoId']==a['video_id'])
    require(proof['playability']=='OK' and v['isPrivate'] is False and m['isUnlisted'] is False and
            v['isLiveContent'] is True and live['isLiveNow'] is False)
    require(0<instant(live['startTimestamp'])<=instant(live['endTimestamp'])<=proof['checked_at']+30)
    require(instant(a['published_at'])==instant(m['publishDate']), 'YOUTUBE_RSS_PUBLICATION_TIME_CHANGED')
    require(isinstance(v['title'],str) and 0<len(v['title'])<=1000)
    verify_duration(proof,v,m)
    return {'id':v['videoId'],'snippet':{'channelId':CHISE,'title':v['title'],'publishedAt':a['published_at']},
            'status':{'privacyStatus':'public'},'contentDetails':{'duration':'PT'+v['lengthSeconds']+'S'},
            'liveStreamingDetails':{'actualStartTime':live['startTimestamp'],'actualEndTime':live['endTimestamp']},
            'source_evidence':proof}


def trusted(source,raw):
    if source==API:
        return 'source_evidence' not in raw
    if source!=SOURCE:
        return False
    try:
        return project(raw['source_evidence'])==raw
    except (TypeError,KeyError,ValueError,HubError):
        return False


def checked_at(row):
    if row['source_api']==SOURCE:
        return json.loads(row['metadata'])['source_evidence']['checked_at']
    return row['last_api_check']


def player_error(play):
    """Only an ordinary sign-in prompt authorizes switching to the approved session."""
    reason=' '.join(str(play.get('reason','')).casefold().strip('.! ').split())
    if play.get('status')=='LOGIN_REQUIRED' and reason in ('sign in','please sign in','please sign in to continue','sign in to continue','ログインしてください','请先登录','请登录'):
        return 'YOUTUBE_RSS_SIGN_IN_REQUIRED'
    return 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'


def observe(atom,feed_sha,*,session_headers=None):
    ident=atom['video_id']
    require(atom['channel_id']==CHISE and re.fullmatch('[A-Za-z0-9_-]{11}',ident))
    conn=None
    try:
        conn,response=open_request('https://www.youtube.com/watch?v='+ident,['www.youtube.com'],headers=session_headers)
        require(response.status==200,'YOUTUBE_RSS_WATCH_HTTP_'+str(response.status))
        page=response.read(MAX_PAGE+1)
        require(len(page)<=MAX_PAGE)
        text=page.decode('utf8')
        marker=re.search(r'var ytInitialPlayerResponse\s*=\s*',text)
        require(marker,'YOUTUBE_RSS_PLAYER_MISSING')
        data=json.JSONDecoder().raw_decode(text[marker.end():])[0]
        status=data['playabilityStatus']['status']
        if status=='LIVE_STREAM_OFFLINE':
            return 'upcoming',None
        if status!='OK':
            raise HubError(player_error(data.get('playabilityStatus',{})), review=True)
        v=data['videoDetails']
        m=data['microformat']['playerMicroformatRenderer']
        require(v['videoId']==ident and v['channelId']==m['externalChannelId']==CHISE)
        if v.get('isLiveContent') is False and not m.get('liveBroadcastDetails'):
            return 'ordinary',None
        live=m.get('liveBroadcastDetails') or {}
        if live.get('isLiveNow') is True or not live.get('endTimestamp'):
            return 'waiting_for_end',None
        require(v.get('isPrivate') is False and m.get('isUnlisted') is False,'YOUTUBE_RSS_NOT_PUBLIC')
        if not all(v.get(k) for k in ('title','lengthSeconds')) or not all(m.get(k) for k in ('lengthSeconds','publishDate')):
            raise HubError('YOUTUBE_RSS_PUBLIC_DETAILS_INCOMPLETE',review=True)
        proof={'version':SOURCE,'atom':atom,'feed_sha256':feed_sha,'checked_at':time.time(),
               'watch_sha256':hashlib.sha256(page).hexdigest(),'playability':status,
               'video':{k:v[k] for k in ('videoId','channelId','title','lengthSeconds','isPrivate','isLiveContent')},
               'microformat':{k:m[k] for k in ('externalChannelId','publishDate','lengthSeconds','isUnlisted','liveBroadcastDetails')}}
        proof['track_ms']=track_durations(data)
        return 'ended',project(proof)
    except (OSError,http.client.HTTPException):
        raise HubError('YOUTUBE_RSS_WATCH_NETWORK_ERROR',retryable=True) from None
    except (KeyError,TypeError,ValueError):
        raise HubError('YOUTUBE_RSS_EVIDENCE_INVALID',review=True) from None
    finally:
        if conn:conn.close()


def refresh(raw):
    require(trusted(SOURCE,raw))
    p=raw['source_evidence']
    import os
    vid=raw['id']
    dedicated=False
    if os.environ.get('HUB_RSS_TRACK_POLICY')=='chise-v2':
        from services.hub.config import Settings
        from services.hub.db import Store
        store=Store(Settings.load().db_path)
        dedicated=bool(store.query("SELECT 1 FROM audit WHERE target=? AND action='rss_dual_track_admitted_v2' AND json_extract(outcome,'$.mode')='dedicated' LIMIT 1",(vid,)))
    if dedicated or os.environ.get('HUB_RSS_DEDICATED_REFRESH_ID')==vid:
        from services.hub.config import Settings
        from services.hub.db import Store
        from services.hub.budget import Budget
        from services.hub.youtube_access import AcquisitionAccess
        from services.hub.youtube_download_v4 import YouTubeWholeReplayPrepare
        from adapters import ytdlp_replay as legacy, ytdlp_whole_v4 as whole
        from services.hub.source_controls import source_paused
        cfg=Settings.load();store=Store(cfg.db_path)
        require(os.environ.get('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED')=='1' and not source_paused(cfg.root,'youtube',CHISE))
        require(dedicated or len(store.query("SELECT seq FROM audit WHERE target=? AND action='verified_owner_rss_dedicated_tracks'",(vid,)))==1)
        gate=AcquisitionAccess(cfg,store);pol=YouTubeWholeReplayPrepare(cfg,store).policy()
        binding={'session_profile':'youtube','authenticated_session':True,'session_authorization_sha256':pol['_sha256'],'policy_sha256':pol['_sha256'],
                 'transport_budget':{'provider':legacy.PROVIDER,'daily_requests':pol['daily_http_requests'],'monthly_requests':pol['monthly_http_requests'],'history_reset':False}}
        require(legacy._pinned_browser_slot(cfg,cfg.root/'data/browser-profiles/youtube').name=='Profile 1')
        jar=legacy.load_youtube_session(cfg,binding)
        headers=legacy.scoped_headers({}, {}, 'https://www.youtube.com/watch?v='+vid,authenticated=True,jar=jar,original_host='www.youtube.com')
        gate.before_request(media=False,check=lambda:require(not gate.status()['paused']))
        budget=Budget(store,whole.budget_limits(binding));call=budget.reserve(legacy.PROVIDER)
        try:
            state,updated=observe(p['atom'],p['feed_sha256'],session_headers=headers)
        except HubError as exc:
            budget.finish(call,'error',exc.code)
            if exc.code in ('YOUTUBE_RSS_SIGN_IN_REQUIRED','YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED','YOUTUBE_RSS_PLAYER_ACCESS_REQUIRED','YOUTUBE_RSS_WATCH_HTTP_401','YOUTUBE_RSS_WATCH_HTTP_403','YOUTUBE_RSS_WATCH_HTTP_429'):
                gate.trip('YOUTUBE_DOWNLOAD_RATE_LIMITED' if exc.code.endswith('_429') else 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED',None)
            raise
        else:
            budget.finish(call,'done')
    else:
        state,updated=observe(p['atom'],p['feed_sha256'])
    require(state=='ended','YOUTUBE_RSS_REPLAY_NO_LONGER_VERIFIED')
    return updated
