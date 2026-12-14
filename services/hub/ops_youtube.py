"""One preapproved, dedicated-account check for an anonymous RSS watch rejection.

Only a trusted host maintenance process may call main(request) in a fresh
acquisition process. It verifies the owner's authorization and supplies the
immutable scope. This module has no scheduler, public RPC or CLI. No call to
the transport is made by default. A reservation survives crashes indefinitely.
"""
from datetime import datetime, timedelta
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time
import uuid
from zoneinfo import ZoneInfo

from adapters import ytdlp_replay as legacy
from adapters.youtube_rss_replay import CHISE, instant
from services.hub.config import Settings
from services.hub.db import Store, encode
from services.hub.errors import HubError
from services.hub.locks import resource_guard
from services.hub.replay_fifo_v4 import ReplayFIFOV4
from services.hub.rss_replay_discovery import PROCESSING_CODES, admit
from services.hub.rss_track_check_v2 import validate
from services.hub.source_controls import source_paused
from services.hub.youtube_access import AcquisitionAccess
from services.hub.youtube_download_v4 import YouTubeWholeReplayPrepare


REASON = 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'
RESERVED = 'rss_maintenance_probe_reserved_v1'
FINISHED = 'rss_maintenance_probe_result_v1'
PROVIDER = 'youtube_download_http'
LIMIT = 24
TIMEOUT = 120
FIELDS = {'mode','video_id','revision','feed_sha','cooldown_seconds',
          'approval_id','expires_at','probe_sha256'}


def require(condition, code):
    if not condition:
        raise HubError(code, review=True)


def _request(request):
    require(type(request) is dict and set(request) in (FIELDS,FIELDS|{'prior_disk_probe_id'}),
            'OPS_YT_APPROVAL_REQUIRED')
    req = request.copy()
    if 'prior_disk_probe_id' in req:
        require(isinstance(req['prior_disk_probe_id'],str) and
                re.fullmatch('[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}',
                             req['prior_disk_probe_id']), 'OPS_YT_APPROVAL_REQUIRED')
    require(req['mode'] in ('check','execute') and
            isinstance(req['video_id'],str) and re.fullmatch('[a-zA-Z0-9_-]{11}',req['video_id']) and
            type(req['revision']) is int and req['revision'] > 0 and
            type(req['cooldown_seconds']) is int and 3600 <= req['cooldown_seconds'] <= 86400 and
            all(isinstance(req[k],str) and re.fullmatch('[a-f0-9]{64}',req[k])
                for k in ('feed_sha','probe_sha256')), 'OPS_YT_INVALID_SCOPE')
    try:
        approval = uuid.UUID(req['approval_id'])
    except (TypeError,ValueError,AttributeError):
        approval = None
    require(approval and approval.int and str(approval) == req['approval_id'], 'OPS_YT_APPROVAL_REQUIRED')
    expiry = req['expires_at']
    require(type(expiry) in (int,float) and math.isfinite(expiry) and
            0 < expiry - time.time() <= 48 * 3600, 'OPS_YT_APPROVAL_EXPIRED')
    return req


def _runtime_allowed(settings):
    return (sys.platform == 'linux' and os.geteuid() == 10001 and __debug__ and
            settings.root == Path('/opt/lighthouse-hub'))


def _context(settings, req):
    require(_runtime_allowed(settings) and
            os.getenv('HUB_RSS_TRACK_POLICY') == 'chise-v2' and
            os.getenv('HUB_YOUTUBE_ACCOUNT_PIN_REQUIRED') == '1', 'OPS_YT_DEPLOYMENT_CHANGED')
    profile = settings.root / 'data/browser-profiles/youtube'
    require(not os.path.lexists(profile/'SingletonLock') and
            legacy._session_profile_readonly(profile) and
            legacy._pinned_browser_slot(settings,profile).name == 'Profile 1',
            'OPS_YT_PROFILE_UNAVAILABLE')
    probe = settings.root / 'adapters/rss_track_probe_v2.py'
    require(probe.resolve() == probe and probe.is_file() and
            hashlib.sha256(probe.read_bytes()).hexdigest() == req['probe_sha256'], 'OPS_YT_PROBE_CHANGED')


def _audit(db, action, video, note):
    db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
               (time.time(),'maintenance',action,video,encode(note)))


def _safe_error(error):
    # Never reflect arbitrary platform text or a transport exception.
    code = error.code if isinstance(error,HubError) else None
    if isinstance(code,str) and re.fullmatch(r'(OPS_YT|YOUTUBE|RSS_TRACK|API_BUDGET|PROBE)_[A-Z0-9_]{1,80}',code):
        return code
    if code in ('HEAVY_RESOURCE_BUSY','DISK_LOW'):
        return code
    return 'OPS_YT_STOPPED'


class _Pacing(AcquisitionAccess):
    """Honor native request pacing without enabling normal queue admission."""

    def __init__(self, attempt):
        super().__init__(attempt.settings,attempt.store)
        self.attempt = attempt

    def before_request(self, *, media, check):
        check()
        now = self.clock()
        gate = self.status()
        gap = self.config['media_interval_seconds' if media else 'metadata_interval_seconds']
        due = max(gate['not_before'],gate['next_request_at'],0 if media else gate['next_metadata_at'])
        require(due-now <= 45,'OPS_YT_PACING_WAIT')
        self.sleep(max(1.0,gap,due-now+0.01))
        check()
        with self.store.transaction() as db:
            gate = self.attempt.guard(db)
            now = self.clock()
            require(now >= max(gate['not_before'],gate['next_request_at'],
                               0 if media else gate['next_metadata_at']), 'OPS_YT_PACING_CHANGED')
            changed = db.execute("""UPDATE youtube_acquisition_access SET next_request_at=?,next_metadata_at=?
                WHERE singleton=1 AND paused=1 AND revision=? AND error_code=?""",
                (now+self.config['media_interval_seconds'],
                 gate['next_metadata_at'] if media else now+self.config['metadata_interval_seconds'],
                 gate['revision'],REASON))
            require(changed.rowcount == 1,'OPS_YT_GATE_CHANGED')

    def response(self, status, retry_after, job_id):
        # The normal gate is already closed. Persist even an absent Retry-After
        # on 429 so the existing cooldown cannot silently disappear.
        super().response(status, '0' if status == 429 and retry_after is None else retry_after, job_id)


def _probe(attempt):
    """One invocation of the pinned, budgeted transport. No full media download."""
    name = 'adapters.rss_track_probe_v2'
    require(name not in sys.modules, 'OPS_YT_FRESH_PROCESS_REQUIRED')
    argv = sys.argv
    try:
        sys.argv = [name,attempt.probe_id,attempt.video,'dedicated',RESERVED]
        transport = importlib.import_module(name)
    finally:
        sys.argv = argv
    require(Path(transport.__file__) == attempt.settings.root/'adapters/rss_track_probe_v2.py'
            and (transport.J,transport.V,transport.MODE,transport.N) ==
            (attempt.probe_id,attempt.video,'dedicated',1024), 'OPS_YT_PROBE_CHANGED')
    transport.settings, transport.store = attempt.settings, attempt.store
    transport.service = attempt.service
    transport.gate = _Pacing(attempt)
    transport.verify_gate = attempt.check
    previous = signal.signal(signal.SIGALRM,lambda *_:transport.stop('PROBE_TIMEOUT'))
    try:
        signal.alarm(TIMEOUT)
        transport.probe()
    except transport.Halt as exc:
        raise HubError(str(exc),review=True) from None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM,previous)
    return transport.state


class _Attempt:
    def __init__(self,settings,store,req):
        self.settings, self.store, self.req = settings, store, req
        self.video = req['video_id']
        self.revision = req['revision']
        # api_calls.job_id can bind an audited operation without fabricating a job.
        self.probe_id = str(uuid.uuid5(uuid.UUID(req['approval_id']),f'{self.video}:{self.revision}'))
        self.service = YouTubeWholeReplayPrepare(settings,store)
        self.policy = ReplayFIFOV4(settings,store).policy()
        self.download = self.service.policy()
        require(self.policy['planning_policy_sha256'] == self.download['planning_policy_sha256'],
                'OPS_YT_POLICY_CHANGED')
        self.reservation = None
        self.entry = None
        self.started = None
        self.next_eligible = None
        self.capacity_failure = None

    def check_floor(self):
        free = shutil.disk_usage(self.settings.root/'media').free
        if free <= 16_106_127_360:
            self.capacity_failure = dict(stage='access_guard',required_free_bytes=16_106_127_361,
                                         available_bytes=free,shortfall_bytes=16_106_127_361-free)
            raise HubError('DISK_LOW',review=True)

    def plan_space(self,state):
        # Admission proves access, never permission to start a transfer.
        # FIFO recomputes the complete plan and rechecks free space at dispatch.
        required=state.get('required_free_bytes')
        require(type(required) is int and 16_106_127_360 <= required < 2**63,
                'OPS_YT_INVALID_CAPACITY')
        free=shutil.disk_usage(self.settings.root/'media').free
        observation=dict(stage='verified_tracks_plan',required_free_bytes=required,
                         available_bytes=free,shortfall_bytes=max(0,required-free))
        if required>free:
            # Fail closed on a malformed or partial receipt. Only a fully
            # budgeted pair of tracks may wait for disk space in normal FIFO.
            size=state.get('source_bytes')
            seconds=state.get('duration')
            policy=self.download['_planning']
            require(type(size) is int and 0<size<required and
                    type(seconds) in (int,float) and 0<seconds<=policy['max_part_seconds']*policy['max_parts']
                    and math.isfinite(seconds),
                    'OPS_YT_INVALID_CAPACITY')
            from .replay_multipart_v4 import _assemble
            from .youtube_highest_plan_v2 import OUTPUT_ALLOWANCE_BYTES
            basis=dict(video_id=self.video,channel_id=CHISE,source_bytes=size,
                       planned_output_max_bytes=size+OUTPUT_ALLOWANCE_BYTES,duration=seconds,
                       source_actual_start_time=state['verified_watch']['liveStreamingDetails']['actualStartTime'],
                       source_actual_end_time=state['verified_watch']['liveStreamingDetails']['actualEndTime'])
            require(_assemble(basis,policy)['whole_budget']['required_free_bytes']==required,
                    'OPS_YT_INVALID_CAPACITY')
        return observation

    def _prior_disk_result(self,db,prior):
        """Operator only. Match one expired grant and one terminal, accounted failure."""
        reason='OPS_YT_PRIOR_EVIDENCE'
        require(len(prior)>=2 and prior[0][0]==RESERVED and prior[1][0]==FINISHED
                and all(r[1]==self.video and r[3]=='maintenance' for r in prior[:2]),reason)
        old,end=(json.loads(r[2]) for r in prior[:2])
        ident=self.req['prior_disk_probe_id']
        require(old['probe_id']==end['probe_id']==ident and self.probe_id!=ident
                and old['approval_id']!=self.req['approval_id'] and old['mode']=='dedicated'
                and old['revision']==self.revision and old['feed_sha']==self.req['feed_sha']
                and old['probe_sha256']==self.req['probe_sha256']
                and old['started']<=prior[0][4]<=prior[1][4]<old['expires_at']<=time.time()
                # Legacy reservations kept the expiry but omitted the cooldown.
                # A new grant must still satisfy the full current cooldown.
                and time.time()-prior[1][4]>=max(self.req['cooldown_seconds'],old.get('cooldown_seconds',3600))
                and end['code']=='DISK_LOW' and end['consumed'] is True
                and end['ok'] is False and end['resumed'] is False,reason)
        calls=db.execute('SELECT * FROM api_calls WHERE job_id=?',(ident,)).fetchall()
        require(3<=len(calls)<=LIMIT and len(calls)==end['provider_requests'] and
                all(c['provider']==PROVIDER and c['state']=='done' and c['units']==1
                    and c['error_code'] is None and c['cost_usd']==0 and
                    old['started']<=c['started_at']<=c['finished_at']<=prior[1][4] for c in calls),reason)

    def _unique(self,db):
        prior = db.execute("""SELECT action, target, outcome,principal,at FROM audit WHERE action IN (?,?)
            AND (target=? OR json_extract(outcome,'$.approval_id')=?
                 OR (action='rss_maintenance_probe_reserved_v1' AND json_extract(outcome,'$.revision')=?))
            ORDER BY seq LIMIT 4""",
            (RESERVED,FINISHED,self.video,self.req['approval_id'],self.revision)).fetchall()
        if 'prior_disk_probe_id' in self.req:
            self._prior_disk_result(db,prior)
            prior=prior[2:]
        if self.reservation is None:
            require(not prior and not db.execute('SELECT 1 FROM api_calls WHERE job_id=?',
                    (self.probe_id,)).fetchone(),'OPS_YT_ALREADY_CONSUMED')
        else:
            require(len(prior)==1 and tuple(prior[0])[:3]==(RESERVED,self.video,encode(self.reservation)),
                    'OPS_YT_RESERVATION_CHANGED')

    def _origin(self,db,gate):
        """The public watch failure precedes any track job. Never infer it from a null MCP job alone."""
        at = gate['updated_at']
        pause = db.execute("""SELECT at,outcome FROM audit WHERE principal='system:youtube-access'
            AND action='pause_acquisition' AND target='youtube_download_http' ORDER BY seq DESC LIMIT 1""").fetchone()
        require(pause and tuple(pause)==(at,REASON), 'OPS_YT_PAUSE_UNBOUND')
        stalled = db.execute("""SELECT data FROM events WHERE name='pipeline.stalled' AND occurred_at BETWEEN ? AND ?
            AND json_extract(data,'$.provider')=?""",(at,at+30,PROVIDER)).fetchall()
        require(len(stalled)==1 and json.loads(stalled[0][0])==dict(queue='video',provider=PROVIDER,
                code=REASON,job_id=None,manual_resume_required=True),'OPS_YT_PAUSE_UNBOUND')
        reviews = db.execute("""SELECT occurred_at,data FROM events WHERE name='review.required'
                AND json_extract(data,'$.source_id')=? ORDER BY seq DESC LIMIT 3""",(self.video,)).fetchall()
        allowed=RESERVED
        if 'prior_disk_probe_id' in self.req:
            require(len(reviews)==2 and reviews[0][0]>reviews[1][0] and
                    json.loads(reviews[0][1])=={'source_id':self.video,'code':'DISK_LOW'},
                    'OPS_YT_PRIOR_EVIDENCE')
            reviews=reviews[1:]
            allowed=FINISHED
        require(len(reviews)==1 and at <= reviews[0][0] <= at+30 and
                json.loads(reviews[0][1]) == {'source_id':self.video,'code':REASON},'OPS_YT_PUBLIC_ORIGIN_REQUIRED')
        require(not db.execute("""SELECT 1 FROM audit WHERE target=? AND action NOT IN
            ('rss_entry_updated','rss_wait_processing',?,?) LIMIT 1""",(self.video,RESERVED,allowed)).fetchone(),
            'OPS_YT_PRIOR_EVIDENCE')
        for outcome, in db.execute("SELECT outcome FROM audit WHERE target=? AND action='rss_wait_processing'",
                                   (self.video,)):
            require(json.loads(outcome)['code'] in PROCESSING_CODES, 'OPS_YT_PRIOR_EVIDENCE')

    def guard(self,db):
        now = time.time()
        self._unique(db)
        require(now < self.req['expires_at'], 'OPS_YT_APPROVAL_EXPIRED')
        require(not source_paused(self.settings.root,'youtube',CHISE),'OPS_YT_SOURCE_PAUSED')
        gate = AcquisitionAccess.row(db)
        require(gate['paused']==1 and gate['revision']==self.revision and gate['error_code']==REASON,
                'OPS_YT_GATE_CHANGED')
        self._origin(db,gate)
        # Unrelated items explicitly held by the discovery classifier do not
        # invalidate a scoped approval. Other pauses and active checks still do.
        from adapters.youtube_rss_replay import ITEM_FAILURES
        codes=sorted(ITEM_FAILURES)
        marks=','.join('?' for _ in codes)
        rows = db.execute(f"""SELECT * FROM replay_rss_candidates_v1 WHERE
                (state='held' AND (video_id=? OR error_code IS NULL OR error_code NOT IN ({marks})))
                OR state='pending' OR state LIKE 'checking_%' OR state LIKE 'pending_%' LIMIT 2""",
                (self.video,*codes)).fetchall()
        require(len(rows)==1 and rows[0]['video_id']==self.video and rows[0]['state']=='held'
                and rows[0]['error_code']==REASON and rows[0]['feed_sha']==self.req['feed_sha'],
                'OPS_YT_CANDIDATE_CHANGED')
        entry = json.loads(rows[0]['entry'])
        require(entry['video_id']==self.video and entry['channel_id']==CHISE and
                instant(self.policy['source_not_before'])<=instant(entry['published_at'])<=now
                and (self.entry is None or self.entry==entry),'OPS_YT_SOURCE_CHANGED')
        self.entry = entry
        require(db.execute("SELECT paused FROM pipelines WHERE name='video'").fetchone()[0]==0,
                'OPS_YT_PIPELINE_PAUSED')
        require(not db.execute("""SELECT 1 FROM jobs WHERE (queue IN ('video','moderation') AND state IN
            ('pending','processing','retry_scheduled','publish_unknown')) OR
            source_id IN (?,?,?) OR (job_type='rss_track_check_v2' AND json_extract(payload,'$.video_id')=?)
            LIMIT 1""",(self.video,self.video+':public',self.video+':dedicated',self.video)).fetchone(),
            'OPS_YT_CONFLICT')
        for table,key in [('youtube_videos','video_id'),('source_tombstones','source_id'),
                          ('publications','source_id'),('replay_fifo_v4','source_id')]:
            require(not db.execute(f'SELECT 1 FROM {table} WHERE {key}=?',(self.video,)).fetchone(),
                    'OPS_YT_CONFLICT')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='replay_part_groups_v5'").fetchone():
            require(not db.execute("SELECT 1 FROM replay_part_groups_v5 WHERE source_id=?",
                                   (self.video,)).fetchone(),'OPS_YT_CONFLICT')
        local = datetime.fromtimestamp(now,ZoneInfo(self.policy['dispatch_timezone']))
        used = db.execute("SELECT count(*) FROM replay_fifo_dispatches_v4 WHERE local_day=?",
                          (local.date().isoformat(),)).fetchone()[0]
        due = max(gate['updated_at']+self.req['cooldown_seconds'],gate['not_before'],gate['next_job_at'])
        if used>=self.policy['max_download_dispatches_per_day']:
            tomorrow = (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
            self.next_eligible = max(tomorrow.timestamp(),due)
            raise HubError('OPS_YT_DAILY_FULL',review=True)
        if now<due:
            self.next_eligible = due
            raise HubError('OPS_YT_COOLDOWN',review=True)
        require(not self.started or 0 <= now-self.started <= TIMEOUT+10, 'OPS_YT_WINDOW_CLOSED')
        self.check_floor()
        return gate

    def check(self):
        with self.store.read_transaction() as db:
            self.guard(db)

    def reserve(self):
        now = time.time()
        note = dict(approval_id=self.req['approval_id'],revision=self.revision,probe_id=self.probe_id,
                    feed_sha=self.req['feed_sha'],expires_at=self.req['expires_at'],mode='dedicated',
                    probe_sha256=self.req['probe_sha256'],started=now,cooldown_seconds=self.req['cooldown_seconds'])
        if 'prior_disk_probe_id' in self.req:
            note['prior_disk_probe_id']=self.req['prior_disk_probe_id']
        with self.store.transaction() as db:
            self.guard(db)
            require(now+TIMEOUT+10 < self.req['expires_at'],'OPS_YT_WINDOW_CLOSED')
            _audit(db,RESERVED,self.video,note)
        self.reservation,self.started = note,now

    def accept(self,state):
        require(state.get('initial_status')=='OK' and state.get('human_verification') is False
                and state.get('challenge_prompt') is False and not state.get('error')
                and state.get('http_status') is None,'OPS_YT_NOT_PLAYABLE')
        raw = validate(state,self.entry,self.req['feed_sha'],{'job_id':self.probe_id},'dedicated')
        evidence=raw['source_evidence']
        require(self.started<=evidence['checked_at'] and
                instant(raw['liveStreamingDetails']['actualStartTime'])>=instant(self.policy['source_not_before']),
                'OPS_YT_STALE_EVIDENCE')
        tracks=[{k:t[k] for k in ('kind','format_id','http','checked_bytes')} for t in state['tracks']]
        require(len({t['format_id'] for t in tracks})==2 and
                all(len(t['format_id'])<=8 for t in tracks),'OPS_YT_TRACKS_INVALID')
        count=state['provider_requests']
        require(type(count) is int and 3<=count<=LIMIT and count==state['http_responses'],
                'OPS_YT_INCOMPLETE_HTTP')
        capacity=self.plan_space(state)
        _context(self.settings,self.req)
        require(self.policy==ReplayFIFOV4(self.settings,self.store).policy() and
                self.download==self.service.policy(),'OPS_YT_POLICY_CHANGED')
        result={'ok':True,'resumed':True,'code':'OPS_YT_VERIFIED','video_id':self.video,
                'revision':self.revision+1,'consumed':True,'provider_requests':count,'tracks':tracks,
                'capacity':capacity}
        with self.store.transaction() as db:
            self.guard(db)
            calls=db.execute('SELECT * FROM api_calls WHERE job_id=?',(self.probe_id,)).fetchall()
            now=time.time()
            require(len(calls)==count and all(c['provider']==PROVIDER and c['state']=='done'
                    and c['units']==1 and c['cost_usd']==0 and c['error_code'] is None
                    and self.started<=c['started_at']<=c['finished_at']<=now for c in calls),
                    'OPS_YT_HTTP_LEDGER')
            admit(db,self.video,raw)
            _audit(db,'rss_dual_track_admitted_v2',self.video,dict(source_id=self.video,
                   mode='dedicated',feed_sha256=self.req['feed_sha'],watch_sha256=evidence['watch_sha256'],
                   tracks=tracks,candidate_state='ended',probe_id=self.probe_id))
            changed=db.execute("""UPDATE replay_rss_candidates_v1 SET state='ended',error_code=NULL,next_check=?
                    WHERE video_id=? AND state='held' AND error_code=? AND feed_sha=?""",
                    (now,self.video,REASON,self.req['feed_sha']))
            require(changed.rowcount==1,'OPS_YT_CANDIDATE_CHANGED')
            # AcquisitionAccess.resume owns a separate transaction. Use the
            # same CAS here so the verified row and the gate commit together.
            opened=db.execute("""UPDATE youtube_acquisition_access SET paused=0,error_code=NULL,
                    revision=revision+1,updated_at=? WHERE singleton=1 AND paused=1 AND revision=?
                    AND error_code=? AND not_before<=?""",(now,self.revision,REASON,now))
            require(opened.rowcount==1,'OPS_YT_GATE_CHANGED')
            _audit(db,'resume_acquisition',PROVIDER,dict(source_id=self.video,
                   probe_id=self.probe_id,revision=self.revision+1,attempts_unchanged=True))
            _audit(db,FINISHED,self.video,dict(result,probe_id=self.probe_id))
        return result


def main(request):
    """Return a redacted receipt. Host ACL and one-shot approval are required."""
    attempt=None
    try:
        req=_request(request)
        settings=Settings.load()
        _context(settings,req)
        require(settings.db_path.is_file() and settings.db_path.resolve()==settings.db_path,'OPS_YT_DATABASE')
        store=Store(settings.db_path)
        attempt=_Attempt(settings,store,req)
        attempt.check()
        if req['mode']=='check':
            return dict(ok=True,code='OPS_YT_READY',consumed=False,resumed=False,provider_requests=0)
        with resource_guard(*(settings.root/'data/locks'/n for n in
                              ('video','moderation','heavy','rss-owner-one-shot'))):
            attempt.reserve()
            state=_probe(attempt)
            with resource_guard(settings.root/'data/locks/replay-multipart-producer-v4'):
                return attempt.accept(state)
    except Exception as exc:
        code=_safe_error(exc)
        consumed=bool(attempt and attempt.reservation)
        result=dict(ok=False,code=code,consumed=consumed,resumed=False,provider_requests=0)
        if code=='DISK_LOW' and attempt and attempt.capacity_failure:
            result['capacity']=attempt.capacity_failure
        if code=='OPS_YT_ALREADY_CONSUMED':
            result['consumed']=True
        if attempt and attempt.next_eligible:
            result['next_eligible_at']=attempt.next_eligible
        if consumed:
            # Never log raw player messages, account data or signed URLs.
            state=getattr(sys.modules.get('adapters.rss_track_probe_v2'),'state',{})
            if isinstance(state,dict) and state.get('job_id')==attempt.probe_id:
                from adapters.youtube_rss_replay import PLAYER_STATES
                if state.get('stage') in ('admission','player','plan','video','audio','verified'):
                    result['stage']=state['stage']
                if isinstance(state.get('initial_status'),str) and state['initial_status'] in PLAYER_STATES:
                    result['initial_status']=state['initial_status']
                for key in ('human_verification','challenge_prompt'):
                    if type(state.get(key)) is bool:
                        result[key]=state[key]
                if type(state.get('http_status')) is int and 100<=state['http_status']<=599:
                    result['http_status']=state['http_status']
            try:
                with attempt.store.transaction() as db:
                    result['provider_requests']=db.execute('SELECT count(*) FROM api_calls WHERE job_id=?',
                            (attempt.probe_id,)).fetchone()[0]
                    _audit(db,FINISHED,attempt.video,dict(result,probe_id=attempt.probe_id))
                    attempt.store._event(db,'review.required',{'source_id':attempt.video,'code':code})
            except Exception:
                result.update(code='OPS_YT_CHECK_AUDIT',provider_requests=None)
        return result
