"""Single, budgeted owner-authorized access check. Executed inside the production acquisition container."""
import io
import json
import os
import re
import signal
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request as CookieRequest
from xml.etree import ElementTree

import hashlib
from adapters.youtube_rss_replay import CHISE,SOURCE,project,track_durations
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube._video import YoutubeIE as Base
from yt_dlp.networking.common import Request, Response
from adapters import ytdlp_replay as legacy, ytdlp_whole_v4 as whole, ytdlp_highest_v2 as engine
from services.hub.budget import Budget
from services.hub.config import Settings
from services.hub.db import Store
from services.hub.errors import HubError
from services.hub.locks import resource_guard
from services.hub.youtube_access import AcquisitionAccess
from services.hub.youtube_download_v4 import YouTubeWholeReplayPrepare
from services.hub.youtube_natural_plan_v3 import IncompleteCodecMetadata

# One short-lived child process per durable access attempt.
import sys
J,V,MODE,OWNER=sys.argv[1:]
N=1024
state=dict(job_id=J, source_id=V, mode=MODE, stage='admission',provider_requests=0,http_responses=0,tracks=[],ok=False,human_verification=False)

class Halt(BaseException):
    pass

def stop(code):
    raise Halt(code)

def request_kind(url, req, stage, selected):
    host = legacy.destination(url)
    if not host.endswith('.googlevideo.com'):
        if stage in ('audio', 'video'):
            stop('PROBE_TRACK_DESTINATION_CHANGED')
        return 'metadata'
    path = urlsplit(url).path
    if stage in ('audio', 'video') and req.url == selected:
        legacy.destination(url, track=True)
        if req.method == 'GET' and req.headers.get('Range') == f'bytes=0-{N-1}':
            return 'track'
        stop('PROBE_UNEXPECTED_TRACK_REQUEST')
    if stage == 'player' and req.method == 'GET' and not req.headers.get('Range'):
        if re.match(r'^/api/manifest/(hls_playlist|hls_variant)(/|$)', path):
            return 'hls'
        if re.match(r'^/api/manifest/dash(/|$)', path):
            return 'dash'
    stop('PROBE_EARLY_TRACK_REQUEST' if path == '/videoplayback' else 'PROBE_UNEXPECTED_CDN_PATH')

def validate_manifest(kind, mime, data):
    if kind == 'hls':
        if mime in ('application/vnd.apple.mpegurl', 'application/x-mpegurl', 'audio/mpegurl',
                    'audio/x-mpegurl', 'text/plain') and data.removeprefix(b'\xef\xbb\xbf').splitlines()[:1] == [b'#EXTM3U']:
            return
    elif kind == 'dash' and mime in ('application/dash+xml', 'text/xml', 'application/xml'):
        if b'<!DOCTYPE' not in data.upper() and b'<!ENTITY' not in data.upper():
            try:
                if ElementTree.fromstring(data).tag in ('MPD', '{urn:mpeg:dash:schema:mpd:2011}MPD'):
                    return
            except ElementTree.ParseError:
                pass
    stop('PROBE_MANIFEST_UNVERIFIED')

def classified(error):
    code = getattr(error, 'code', '')
    return code if isinstance(code, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{2,96}', code) else 'PROBE_INTERNAL_' + type(error).__name__.upper()[:48]

def verify_gate():
    g=gate.status()
    rows=store.query("select * from replay_rss_candidates_v1 where video_id=?",(V,))
    job=store.get(J)
    if (not job or job['state']!='processing' or job['lease_owner']!=OWNER or (job['lease_until'] or 0)<=time.time()
            or job['source_id']!=V+':'+MODE or job['job_type']!='rss_track_check_v2' or job['policy_version']!='replay-fifo-v4'
            or len(rows)!=1 or rows[0]['state']!='checking_'+MODE or g['paused'] or g['not_before']>time.time()):
        stop('PROBE_ADMISSION_CHANGED')
    if store.query('select 1 from replay_fifo_v4 where source_id=?',(V,)) or store.query("select 1 from publications where source_platform='youtube' and source_id=?",(V,)):stop('RECONCILE_EXISTING_REPLAY')
    from services.hub.source_controls import source_paused
    if source_paused(settings.root,'youtube',CHISE):stop('SOURCE_OWNER_PAUSED')

def guard_player(reply, label, client=None):
    if not reply:return
    play=reply.get('playabilityStatus') or {}
    if play.get('status')=='LIVE_STREAM_OFFLINE':stop('YOUTUBE_RSS_NOT_ENDED')
    if play.get('status') and play['status']!='OK':
        from adapters.youtube_rss_replay import player_error
        stop(player_error(play))
    try:
        engine.clear_stream_player_guard(reply)
    except HubError as e:
        diag = engine.access_response_diagnostic(label, V, reply, client=client, request_index=state['provider_requests'])
        state['diagnostic'] = {k: diag[k] for k in ('phase','playability_status','restriction_categories')}
        state['human_verification'] = 'challenge' in diag['restriction_categories']
        stop(e.code)
    stream=(reply or {}).get('streamingData') or {}
    state.setdefault('replies',[]).append({'phase':label,'client':client,'status':((reply or {}).get('playabilityStatus') or {}).get('status'),'formats':len(stream.get('formats') or []),'adaptive':len(stream.get('adaptiveFormats') or []),'hls':bool(stream.get('hlsManifestUrl'))})
    play = (reply or {}).get('playabilityStatus') or {}
    if play.get('status') and play['status'] != 'OK':
        stop('YOUTUBE_PLAYER_NOT_PLAYABLE')

class YoutubeIE(Base):
    def _extract_player_responses(self, clients, video_id, webpage, webpage_client, webpage_ytcfg, is_premium_subscriber):
        if video_id != V:
            stop('PROBE_SOURCE_IDENTITY_CHANGED')
        if webpage:
            initial=self._search_json(self._YT_INITIAL_PLAYER_RESPONSE_RE, webpage, 'initial player response', video_id, fatal=False)
            guard_player(initial, 'initial', webpage_client)
        return super()._extract_player_responses(clients, video_id, webpage, webpage_client, webpage_ytcfg, is_premium_subscriber)

    def _extract_player_response(self, *args, **kwargs):
        reply = super()._extract_player_response(*args, **kwargs)
        guard_player(reply, 'client', args[0] if args else kwargs.get('client'))
        return reply

    @staticmethod
    def _is_agegated(response):
        if Base._is_agegated(response):
            stop('YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED')
        return False

class Bounded(YoutubeDL):
    def urlopen(self, req):
        req = Request(req) if isinstance(req, str) else req
        if (not isinstance(req,Request) or req.method not in ('GET','HEAD','POST') or any(req.proxies.values())
                or req.extensions.get('impersonate') or (req.data is not None and
                (not isinstance(req.data, bytes) or len(req.data) > 1048576))):
            stop('PROBE_REQUEST_OUT_OF_SCOPE')
        url=req.url; origin=legacy.destination(url)
        for hop in range(4):
            host=legacy.destination(url)
            kind=request_kind(url,req,state['stage'],self.allowed_track)
            media=kind=='track'
            verify_gate()
            if state['provider_requests'] >= 24:stop('PROBE_REQUEST_LIMIT')
            gate.before_request(media=media,check=verify_gate)
            headers=legacy.scoped_headers(self.params.get('http_headers'),req.headers,url,
                                          authenticated=MODE=="dedicated",jar=self.cookiejar,original_host=origin)
            call=budget.reserve(engine.PROVIDER,J);state['provider_requests']+=1
            conn=resp=None
            try:
                conn,resp=engine.open_request(url,[host],method=req.method,headers=headers,body=req.data)
                state['http_responses']+=1
                status=resp.status
                if status in (401,403,429):
                    state['http_status']=status
                    gate.response(status,resp.getheader('Retry-After'),J)
                    stop('YOUTUBE_DOWNLOAD_RATE_LIMITED' if status==429 else 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED')
                if status in (301,302,303,307,308):
                    if req.method not in ('HEAD','GET') or hop==3:stop('YOUTUBE_DOWNLOAD_REDIRECT_REJECTED')
                    url=urljoin(url,resp.getheader('Location',''));legacy.destination(url)
                    if urlsplit(url).hostname in ('accounts.google.com','consent.youtube.com'):stop('YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED')
                    budget.finish(call,'done');continue
                if not 200<=status<300:
                    state['http_status']=status;stop('YOUTUBE_PROBE_HTTP_ERROR')
                if host=='www.youtube.com':
                    self.cookiejar.extract_cookies(resp, CookieRequest(url))
                    for ck in list(self.cookiejar):
                        if ck.domain not in legacy.COOKIE_DOMAINS:self.cookiejar.clear(ck.domain,ck.path,ck.name)
                mime=resp.getheader('Content-Type','').split(';')[0].lower()
                if resp.getheader('Content-Encoding','identity').lower() not in ('','identity'):
                    stop('YOUTUBE_DOWNLOAD_CONTENT_ENCODING_REJECTED')
                if media:
                    if not mime.startswith(state['stage']+'/') or status!=206:stop('PROBE_MEDIA_RANGE_UNVERIFIED')
                elif kind=='metadata' and mime.startswith(('video/','audio/')):stop('PROBE_UNEXPECTED_MEDIA_BODY')
                cap=N if media else 1_048_576 if kind in ('hls','dash') else 8_388_608
                data=resp.read(cap+1)
                if len(data)>cap:stop('PROBE_RESPONSE_LIMIT')
                if kind in ('hls','dash'):
                    validate_manifest(kind,mime,data)
                if host=='www.youtube.com' and urlsplit(url).path=='/watch' and kind=='metadata':
                    page=data.decode('utf8');mark=re.search(r'var ytInitialPlayerResponse\s*=\s*',page)
                    if not mark:stop('YOUTUBE_RSS_PLAYER_MISSING')
                    reply=json.JSONDecoder().raw_decode(page[mark.end():])[0]
                    play=reply.get('playabilityStatus') or {}
                    state['initial_status']=play.get('status')
                    reason=str(play.get('reason','')).lower()
                    state['challenge_prompt']=any(w in reason for w in ('not a bot','confirm you','robot','captcha'))
                    if state['challenge_prompt']:state['human_verification']=True;stop('YOUTUBE_PLAYER_CHALLENGE')
                    if play.get('status')=='LIVE_STREAM_OFFLINE':stop('YOUTUBE_RSS_NOT_ENDED')
                    if play.get('status')!='OK':
                        from adapters.youtube_rss_replay import player_error
                        stop(player_error(play))
                    guard_player(reply,'watch')
                    if play.get('status')!='OK':stop('YOUTUBE_RSS_PLAYER_ACCESS_REQUIRED')
                    v=reply['videoDetails'];m=reply['microformat']['playerMicroformatRenderer'];candidate=store.query("select entry,feed_sha from replay_rss_candidates_v1 where video_id=?",(V,))[0]
                    if v.get('isLiveContent') is False:stop('YOUTUBE_RSS_ORDINARY_VIDEO')
                    if (m.get('liveBroadcastDetails') or {}).get('isLiveNow') is True or not (m.get('liveBroadcastDetails') or {}).get('endTimestamp'):stop('YOUTUBE_RSS_NOT_ENDED')
                    state['verified_watch']=project({'version':SOURCE,'track_ms':track_durations(reply),'atom':json.loads(candidate['entry']),'feed_sha256':candidate['feed_sha'],'checked_at':time.time(),
                        'watch_sha256':hashlib.sha256(data).hexdigest(),'playability':play['status'],
                        'video':{k:v[k] for k in ('videoId','channelId','title','lengthSeconds','isPrivate','isLiveContent')},
                        'microformat':{k:m[k] for k in ('externalChannelId','publishDate','lengthSeconds','isUnlisted','liveBroadcastDetails')}})
                result=Response(io.BytesIO(data),url,dict(resp.getheaders()),status=status)
                budget.finish(call,'done');return result
            except Halt as ex:
                budget.finish(call,'error',str(ex));raise
            except BaseException as ex:
                code=classified(ex);budget.finish(call,'error',code);stop(code)
            finally:
                if resp:resp.close()
                if conn:conn.close()
        stop('PROBE_REDIRECT_LIMIT')

def probe():
    verify_gate(); pol=service.policy()
    assert os.environ.get('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED')=='1'
    b={'authenticated_session':True,'session_profile':'youtube','session_authorization_sha256':pol['_sha256'],'policy_sha256':pol['_sha256'],
       'planning_policy':pol['_planning'],'channel_id':CHISE,'transport_budget':{'provider':engine.PROVIDER,'daily_requests':pol['daily_http_requests'],'monthly_requests':pol['monthly_http_requests'],'history_reset':False}}
    if MODE=='dedicated' and legacy._pinned_browser_slot(settings,settings.root/'data/browser-profiles/youtube').name!='Profile 1':
        stop('YOUTUBE_SESSION_ACCOUNT_PIN_MISMATCH')
    global budget
    budget=Budget(store, whole.budget_limits(b))
    jar=legacy.load_youtube_session(settings,b) if MODE=='dedicated' else None;state['stage']='player';state['dedicated_session_loaded']=jar is not None
    opts=dict(ignore_no_formats_error=True,quiet=True,logger=legacy.SilentCookieLog(),cachedir=False,noplaylist=True,proxy='',usenetrc=False,
              cookiefile=None, cookiesfrombrowser=None,geo_bypass=False,xff='never',nocheckcertificate=False,
              retries=0,extractor_retries=0,fragment_retries=0,socket_timeout=13,skip_unavailable_fragments=False,
              remote_components=[],js_runtimes={'node':{'path':'/usr/local/bin/node'}},mark_watched=False,check_formats=False,
              impersonate=None,allowed_extractors=['youtube'],
              extractor_args={'youtube':{'player_client':list(Base._DEFAULT_AUTHED_CLIENTS if jar is not None else Base._DEFAULT_CLIENTS)}})
    with Bounded(opts,auto_init=False) as y:
        if jar is not None:y.cookiejar=jar
        y.allowed_track=None;y.add_info_extractor(YoutubeIE())
        info=y.extract_info('https://www.youtube.com/watch?v='+V,download=False,ie_key=YoutubeIE.ie_key())
        if info.get('id')!=V or info.get('channel_id')!=b['channel_id']:stop('YOUTUBE_DOWNLOAD_IDENTITY_CHANGED')
        state['stage']='plan'
        fs=info.get('formats') or []
        state['format_count']=len(fs)
        state['live_status']=info.get('live_status')
        state['av_formats']=sum(f.get('vcodec') not in (None,'none') or f.get('acodec') not in (None,'none') for f in fs)
        state['protocols']=sorted({str(f.get('protocol')) for f in fs})[:20]
        if not state.get('verified_watch'):stop('PROBE_NO_WATCH_EVIDENCE')
        b['official_raw']=state['verified_watch']
        try:
            plan=whole.plan_from_info(info,b)
        except IncompleteCodecMetadata as exc:
            state.update(plan_fault='codec_metadata_incomplete',codec_field=exc.codec_field,
                         codec_index=exc.codec_index)
            raise
        except HubError as exc:
            if exc.code=='YOUTUBE_NATURAL_SOURCE_PLAN_INVALID':
                import traceback
                frames=traceback.extract_tb((exc.__context__ or exc).__traceback__)
                line=next((f.lineno for f in reversed(frames) if f.name=='_source_plan'),None)
                state['plan_fault']='source_plan_line_'+str(line) if line else 'unknown'
            raise
        selected=plan['source_plan_basis']['selected_formats']
        state['source_bytes']=plan['whole_budget']['source_tracks_bytes']
        state['required_free_bytes']=plan['whole_budget']['required_free_bytes']
        state['duration']=plan['duration']
        if len(selected)!=2:stop('YOUTUBE_WHOLE_EXACT_TRACK_REQUIRED')
        for f in selected:
            matches=[fmt for fmt in info['formats'] if fmt.get('format_id')==f['format_id']]
            if len(matches)!=1:stop('YOUTUBE_WHOLE_EXACT_TRACK_REQUIRED')
            fmt=matches[0];engine.require_clear_selected_formats([fmt])
            kind='audio' if fmt.get('vcodec')=='none' else 'video' if fmt.get('acodec')=='none' else None
            if not kind or any(t['kind']==kind for t in state['tracks']):stop('PROBE_TRACK_TYPE_UNVERIFIED')
            if fmt.get('protocol')!='https':stop('PROBE_TRACK_PROTOCOL_UNVERIFIED')
            url=fmt['url'];legacy.destination(url,track=True);y.allowed_track=url;state['stage']=kind
            with y.urlopen(Request(url,headers={**(fmt.get('http_headers') or {}),'Range':f'bytes=0-{N-1}'})) as response:
                features=engine.range_response_diagnostic(f'bytes=0-{N-1}',response.status,response.headers.get('Content-Range'),
                    response.headers.get('Content-Type'),response.headers.get('Content-Length'),f,True)
                data=response.read(N+1)
                if features.get('rejection_reason') or len(data)!=N:stop('PROBE_MEDIA_RANGE_UNVERIFIED')
                if not (data[4:8] in (b'ftyp',b'styp',b'moov') or data[:4]==bytes.fromhex('1a45dfa3')):
                    stop('PROBE_MEDIA_CONTAINER_UNVERIFIED')
                state['tracks'].append({'kind':kind,'format_id':f['format_id'],'checked_bytes':len(data),'http':206})
        state.update(ok=True,stage='verified')

def main():
    global settings,store,gate,service
    try:
        signal.signal(signal.SIGALRM,lambda *args:stop('PROBE_TIMEOUT'));signal.alarm(140)
        settings=Settings.load();store=Store(settings.db_path);gate=AcquisitionAccess(settings,store)
        service=YouTubeWholeReplayPrepare(settings,store)
        probe()  # The parent Worker holds the video lock and renews the lease.
    except Halt as e:
        state['error']=str(e)
        if state['error'] in ('YOUTUBE_PLAYER_CHALLENGE','YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'):
            gate.trip('YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED',J)
    except BaseException as e:
        import traceback
        state['error']=classified(e)
        state['signals']=[v for v in ('unavailable','not available','requested format','private','members-only','not a bot','sign in','no video formats','premiere','offline','live event','timed out','signature','cookie','not currently live') if v in str(e).lower()]
        state['diagnostic_frames']=[(os.path.basename(f.filename),f.name,f.lineno) for f in traceback.extract_tb(e.__traceback__)[-4:]]
    finally:signal.alarm(0)
    print(json.dumps(state,sort_keys=True),flush=True)

if __name__=='__main__':
    main()
