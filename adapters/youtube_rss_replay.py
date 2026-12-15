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
    if play.get('status')=='LOGIN_REQUIRED' and reason in (
            'sign in','please sign in','please sign in to continue','sign in to continue',
            'sign in to watch this video','please sign in to watch this video',
            'ログインしてください','続行するにはログインしてください','请先登录','请登录','请登录后继续','請登入','請先登入'):
        return 'YOUTUBE_RSS_SIGN_IN_REQUIRED'
    return 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'


PLAYER_STATES = frozenset(('OK','LOGIN_REQUIRED','UNPLAYABLE','ERROR','LIVE_STREAM_OFFLINE',
                           'AGE_CHECK_REQUIRED','CONTENT_CHECK_REQUIRED','VIDEO_UNAVAILABLE'))
ACCESS_FAILURES = frozenset(('YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED','YOUTUBE_PLAYER_CHALLENGE','YOUTUBE_RSS_PLAYER_ACCESS_REQUIRED',
                             'YOUTUBE_RSS_WATCH_HTTP_401','YOUTUBE_RSS_WATCH_HTTP_403',
                             'YOUTUBE_RSS_WATCH_HTTP_429','YOUTUBE_DOWNLOAD_RATE_LIMITED'))
ITEM_FAILURES = frozenset(('YOUTUBE_RSS_ITEM_PRIVATE','YOUTUBE_RSS_ITEM_MEMBERS_ONLY',
                           'YOUTUBE_RSS_ITEM_REGION','YOUTUBE_RSS_ITEM_AGE','YOUTUBE_RSS_ITEM_UNAVAILABLE',
                           'YOUTUBE_RSS_ITEM_UNPLAYABLE','YOUTUBE_RSS_PLAYER_UNKNOWN',
                           'YOUTUBE_RSS_NOT_PUBLIC'))


def _player_text(play):
    messages=play.get('messages') or []
    if not isinstance(messages,list):
        messages=[messages]
    text=' '.join(str(item) for item in [play.get('reason',''),*messages,play.get('errorScreen') or ''])
    return ' '.join(text.casefold().replace('’',"'").split())


def _anonymous_recheck_allowed(play):
    """Check the original status before normalization. UNKNOWN can also be a redaction."""
    if play.get('status') not in ('ERROR','UNKNOWN'):
        return False
    text=' '.join(_player_text(play).replace('_',' ').replace('-',' ').split())
    return not any(marker in text for marker in (
        'sign in','signed in','signin','log in','logged in','login','auth','permission','account',
        'access','forbidden','denied','restrict','blocked','verify','verification','consent',
        'confirm','member','age check','country','region','paid','purchase','paywall','subscriber',
        'captcha','challenge','rate limit','security check','automated','human check','unusual traffic',
        'robot','not a bot','401','403','429','登录','登入','登錄','权限','權限','验证','驗證',
        '确认','確認','限制','受限','会员','會員','年齢','年龄','年齡','机器人','機器人',
        'ログイン','認証','権限','制限','ロボット',
    ))


def player_decision(play):
    """Classify without returning page text. Never switch identities on ambiguous prompts."""
    if not isinstance(play,dict):
        return 'YOUTUBE_RSS_PLAYER_UNKNOWN'
    status=play.get('status')
    text=_player_text(play)
    def contains(*phrases):
        return any(phrase in text for phrase in phrases)
    if contains('captcha','not a bot','robot','bot check','verify you are human','verify that you are human',
                "confirm you're human",'unusual traffic','automated queries','机器人','機器人','ロボット',
                '不審なトラフィック','异常流量','人机验证'):
        return 'YOUTUBE_PLAYER_CHALLENGE'
    if contains('too many requests','rate limit','请求过于频繁','リクエストが多すぎ'):
        return 'YOUTUBE_DOWNLOAD_RATE_LIMITED'
    if contains('access denied','access blocked','access restricted','account suspended','account has been disabled',
                'verify your identity','confirm your identity','account is suspended',
                "verify it's you","confirm it's you",'unusual activity','无法访问此服务','验证您的身份','本人確認'):
        return 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'
    if status=='AGE_CHECK_REQUIRED' or contains('confirm your age','age-restricted','age restricted',
                                               '年龄限制','年齡限制','年齢制限'):
        return 'YOUTUBE_RSS_ITEM_AGE'
    if contains('private video','video is private','私人视频','私享视频','私人影片','非公開動画'):
        return 'YOUTUBE_RSS_ITEM_PRIVATE'
    if contains('members-only','members only','channel members','会员专享','會員專屬','メンバー限定'):
        return 'YOUTUBE_RSS_ITEM_MEMBERS_ONLY'
    if contains('in your country','in your region','所在的国家','所在地区','お住まいの国'):
        return 'YOUTUBE_RSS_ITEM_REGION'
    if contains('video unavailable','video is unavailable','video has been removed','copyright',
                '此视频不可用','该视频已被移除','動画は利用できません','著作権'):
        return 'YOUTUBE_RSS_ITEM_UNAVAILABLE'
    if status=='LOGIN_REQUIRED':
        if player_error(play)=='YOUTUBE_RSS_SIGN_IN_REQUIRED':
            return 'YOUTUBE_RSS_SIGN_IN_REQUIRED'
        return 'YOUTUBE_RSS_PLAYER_UNKNOWN'
    if status in ('UNPLAYABLE','VIDEO_UNAVAILABLE','CONTENT_CHECK_REQUIRED'):
        return 'YOUTUBE_RSS_ITEM_UNPLAYABLE'
    return 'YOUTUBE_RSS_PLAYER_UNKNOWN'


def gate_code(code):
    if code not in ACCESS_FAILURES:
        return None
    if code in ('YOUTUBE_RSS_WATCH_HTTP_429','YOUTUBE_DOWNLOAD_RATE_LIMITED'):
        return 'YOUTUBE_DOWNLOAD_RATE_LIMITED'
    return 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'


def observe(atom,feed_sha,*,session_headers=None):
    ident=atom['video_id']
    require(atom['channel_id']==CHISE and re.fullmatch('[A-Za-z0-9_-]{11}',ident))
    conn=None
    try:
        conn,response=open_request('https://www.youtube.com/watch?v='+ident,['www.youtube.com'],headers=session_headers)
        if response.status!=200:
            error=HubError('YOUTUBE_RSS_WATCH_HTTP_'+str(response.status),review=True)
            if response.status==429:
                error.retry_after=response.getheader('Retry-After') if hasattr(response,'getheader') else None
            raise error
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
            error=HubError(player_decision(data['playabilityStatus']),review=True)
            error.player_status=status if isinstance(status,str) and status in PLAYER_STATES else 'UNKNOWN'
            if error.code=='YOUTUBE_RSS_PLAYER_UNKNOWN':
                error.anonymous_recheck_allowed=_anonymous_recheck_allowed(data['playabilityStatus'])
            raise error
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
            if exc.code=='YOUTUBE_RSS_SIGN_IN_REQUIRED':
                gate.trip('YOUTUBE_SESSION_AUTH_EXPIRED',None)
            elif gate_code(exc.code):
                gate.trip(gate_code(exc.code),None,retry_after=exc.retry_after or None)
            raise
        else:
            budget.finish(call,'done')
    else:
        try:
            state,updated=observe(p['atom'],p['feed_sha256'])
        except HubError as exc:
            if os.environ.get('HUB_RSS_TRACK_POLICY')=='chise-v2' and gate_code(exc.code):
                from services.hub.youtube_access import AcquisitionAccess
                AcquisitionAccess(Settings.load(),store).trip(gate_code(exc.code),None,retry_after=exc.retry_after or None)
            raise
    require(state=='ended','YOUTUBE_RSS_REPLAY_NO_LONGER_VERIFIED')
    return updated
