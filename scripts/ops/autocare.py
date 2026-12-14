"""Host-only enforcement. Read immutable local policy, never accept shell text."""
from contextlib import closing, ExitStack
from datetime import datetime,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import shutil
import tomllib

sys.path.insert(0,str(Path(__file__).resolve().parent))
from maintenance_supervisor import (Journal, derive, run_cycle, safe_read, save, need,
                                     valid_time, Signal, ACTIONS)

APP=Path('/opt/lighthouse-hub')
STATE=Path('/var/lib/lighthouse-maintenance')
LINK=Path('/var/lib/lighthouse-ops-link')
CONFIG=Path('/etc/lighthouse-maintenance')
BIN=Path('/usr/local/lib/lighthouse-maintenance')
OBSERVER=Path('/var/lib/lighthouse-observer-v1/snapshot/status.json')
ROLES={
 'acquisition':('lighthouse-hub-replay-acquisition-worker-1','worker:replay-acquisition-producer'),
 'publication':('lighthouse-publication-replay-publication-worker-1','worker:video-producer-v5'),
 'tweet':('lighthouse-hub-tweet-worker-1','worker:tweet'),
 'system':('lighthouse-hub-system-worker-1','worker:system'),
 'scheduler':('lighthouse-hub-scheduler-1','scheduler'),
}
SERVICE='lighthouse-observer-daemon-v1.service'
ARCHIVE='lighthouse-local-archive.service'


def db():
    path=APP/'data/hub.sqlite3'
    need(path.resolve()==path and path.is_file(),'DATABASE_UNAVAILABLE')
    conn=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=4)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    conn.execute('PRAGMA trusted_schema=OFF')
    return conn


def command(argv,deadline=15,stdin=None):
    proc=subprocess.run(argv,capture_output=True,input=stdin,timeout=deadline,
                        env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','HOME':'/root','LANG':'C.UTF-8'})
    need(proc.returncode==0,'FIXED_OPERATION_FAILED')
    return proc.stdout.decode('utf-8').strip()


def container(role):
    name=ROLES[role][0]
    raw=command(['docker','inspect','--format',
        '{{.Id}} {{.Image}} {{.State.Status}} {{.State.StartedAt}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{.State.Pid}} {{index .Config.Labels "com.docker.compose.config-hash"}}',name])
    ident,image,status,started,health,count,pid,label=raw.split()
    need(re.fullmatch('[0-9a-f]{64}',ident) and re.fullmatch('sha256:[0-9a-f]{64}',image),'INVALID_IMAGE')
    return dict(id=ident,image=image,status=status,started=datetime.fromisoformat(started.replace('Z','+00:00')).timestamp(),
                health=health,count=int(count),pid=int(pid),config=label)


def read_status():
    try:return json.loads(safe_read(OBSERVER,2097152))
    except (ValueError,OSError,RecursionError):return None


def live_policy():
    policy=json.loads(safe_read(CONFIG/'policy.json',32768,0))
    need(policy.get('version')==1 and set(policy['roles'])==set(ROLES),'BAD_POLICY')
    return policy


def approved_check(dbh,now,access,policy):
    path=CONFIG/'youtube-once.json'
    if not path.exists() or not access['paused'] or access['error_code']!='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED':
        return None,None
    req=json.loads(safe_read(path,2048,0))
    if (set(req)!={'revision','video_id','feed_sha','approval_id','expires_at','cooldown_seconds','probe_sha256'}
            or req['revision']!=access['revision'] or req['probe_sha256']!=policy['probe_sha256']
            or not valid_time(req['expires_at']) or now>=req['expires_at']
            or req['cooldown_seconds']<3600):
        return None,None
    row=dbh.execute("SELECT state,feed_sha,error_code FROM replay_rss_candidates_v1 WHERE video_id=?",
                    (req['video_id'],)).fetchone()
    if not row or (row['state'],row['feed_sha'],row['error_code'])!=('held',req['feed_sha'],access['error_code']):
        return None,None
    cfg=json.loads(safe_read(APP/'config/replay-fifo-policy-v4.json',32768))
    today=datetime.fromtimestamp(now,ZoneInfo(cfg['dispatch_timezone']))
    used=dbh.execute('SELECT count(*) FROM replay_fifo_dispatches_v4 WHERE local_day=?',
                     (today.date().isoformat(),)).fetchone()[0]
    due=max(access['updated_at']+req['cooldown_seconds'],access['not_before'],access['next_job_at'])
    if used>=cfg['max_download_dispatches_per_day']:
        due=max(due,(today+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    return req,due


def worker_issue(role,now,conn):
    stamp=conn.execute('SELECT at FROM heartbeats WHERE name=?',(ROLES[role][1],)).fetchone()
    if not stamp or not valid_time(stamp[0]) or stamp[0]>now+5:
        return None
    return now-stamp[0]>240


def facts(conn,now,policy):
    result={'space':shutil.disk_usage(APP).free,'unhealthy':{role:worker_issue(role,now,conn) for role in ROLES}}
    access=dict(conn.execute('SELECT * FROM youtube_acquisition_access WHERE singleton=1').fetchone())
    result['access']=access
    result['approval'],result['due']=approved_check(conn,now,access,policy)
    result['overdue']=bool(conn.execute("SELECT 1 FROM jobs WHERE state='processing' AND lease_until<? LIMIT 1",(now-90,)).fetchone())
    result['unresolved']=[r[0] for r in conn.execute("""SELECT job_id FROM publications
             WHERE state IN ('dispatching','unknown') AND updated_at<? ORDER BY updated_at DESC LIMIT 100""",(now-300,))]
    result['remote_known']=len(result['unresolved'])<100
    result['jobs']=[tuple(r) for r in conn.execute("""SELECT job_id,queue,state,error_code FROM jobs
            WHERE queue IN ('tweet','video','system') AND state IN ('failed','auth_expired','awaiting_review')
            AND updated_at>=? AND job_type NOT IN ('youtube_live_monitor','youtube_discovery')
            AND job_type NOT LIKE '%_history_%' ORDER BY updated_at DESC LIMIT 100""",(now-86400,))]
    result['jobs_known']=False
    return result


def lock(stack,key):
    path=APP/'data/locks'/key/'observer.lock'
    need(path.resolve()==path and path.is_file(),'LOCK_MISSING')
    handle=stack.enter_context(path.open('rb'))
    fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)


def image_guard(role,policy):
    d=container(role)
    expected=policy['roles'][role]
    need(d['image']==expected['image'] and d['config']==expected['config'] and
         d['status']=='running' and d['pid']>1,'DEPLOYMENT_CHANGED')
    return d


class Host:
    def __init__(self):
        self.policy=live_policy()

    def sense(self,now):
        with closing(db()) as conn:
            conn.execute('BEGIN')
            data=facts(conn,now,self.policy)
            snapshot=read_status()
            # Only jobs still flagged current in the signed-in observer's bounded
            # view may be escalated. A full ledger check below resolves old IDs.
            self.sample_at=None
            if isinstance(snapshot,dict) and snapshot.get('read_only'):
                ids={v.get('job_id') for v in snapshot.get('failures',[]) if isinstance(v,dict)
                     and v.get('is_current') and not v.get('is_historical') and isinstance(v.get('job_id'),str)}
                data['jobs']=[j for j in data['jobs'] if j[0] in ids]
            signals,scope=derive(snapshot,now,data)
            if 'youtube' in scope or 'disk' in scope:
                self.sample_at=snapshot['generated_at']
            if 'workers' in scope:
                # Check individual unresolved job identities against the ledger,
                # even after they fall outside the last-day snapshot.
                with closing(self.journal.connect()) as ledger:
                    for v in ledger.execute("""SELECT i.key,b.job_id FROM incidents i JOIN job_binding b ON b.key=i.key
                                WHERE closed IS NULL AND category='job'"""):
                        receipt=conn.execute("SELECT state FROM jobs WHERE job_id=?",(v[1],)).fetchone()
                        if receipt and receipt[0]=='completed':scope.add(v[0])
            return signals,scope

    def allowed(self,signal):
        return (self.policy.get('enabled') is True and signal.action in self.policy['enabled_actions']
                and not (CONFIG/'pause').exists())

    def idle(self,conn):
        need(not conn.execute("""SELECT 1 FROM jobs WHERE state='processing' OR lease_owner IS NOT NULL
                                OR lease_until IS NOT NULL OR state='publish_unknown' LIMIT 1""").fetchone(),'ACTIVE_WORK')
        need(not conn.execute("SELECT 1 FROM publications WHERE state IN ('dispatching','unknown') LIMIT 1").fetchone(),'UNKNOWN_WRITE')
        need(not conn.execute("SELECT 1 FROM pipelines WHERE paused<>0 LIMIT 1").fetchone(),'OWNER_PAUSED')

    def restart(self,role):
        with ExitStack() as locks:
            keys={'acquisition':('video','moderation','heavy','replay-multipart-producer-v4','replay-fifo-dispatch-v4'),
                  'publication':('video','moderation','heavy','bilibili-video-profile','replay-multipart-producer-v4'),
                  'scheduler':('video','system','tweet'),'system':('system',),'tweet':('tweet',)}[role]
            for key in keys:lock(locks,key)
            with closing(db()) as conn:
                self.idle(conn)
                need(worker_issue(role,time.time(),conn),'FAULT_CHANGED')
                need(not conn.execute("SELECT 1 FROM youtube_acquisition_access WHERE paused=1").fetchone(),'SOURCE_PAUSED')
                d=image_guard(role,self.policy)
                need(time.time()-d['started']>360 and d['count']==0,'STARTUP_OR_RESTART_LOOP')
                if role in ('acquisition','publication'):
                    need(d['health']=='unhealthy','HEALTHY_OR_NO_EVIDENCE')
                else:
                    need(d['health'] in ('none','unhealthy'),'HEALTHY_OR_NO_EVIDENCE')
                command(['docker','restart','--time','30',d['id']],70)
        return 'verifying','RESTART_SENT'

    def youtube(self,mode="execute",expected=None):
        with closing(db()) as conn:
            access=dict(conn.execute('SELECT * FROM youtube_acquisition_access WHERE singleton=1').fetchone())
            approval,due=approved_check(conn,time.time(),access,self.policy)
            need(approval and (mode=='check' or time.time()>=due),'NO_VALID_PROBE_APPROVAL')
            if mode!='check':
                self.idle(conn)
                need(expected and expected.action=='check_youtube' and
                     expected.resource=='gate-'+str(access['revision']) and
                     expected.code==access['error_code'],'GATE_CHANGED')
        d=image_guard('acquisition',self.policy)
        need(d['health']=='healthy','SERVICE_UNHEALTHY')
        script=safe_read(BIN/'ops_youtube.py',65536,0)
        need(hashlib.sha256(script).hexdigest()==self.policy['module_sha256'],'MODULE_DRIFT')
        # Never serialize cookies or the Docker environment. A fixed trusted
        # module validates the dedicated profile inside the production worker.
        prefix='request='+repr({**approval,'mode':mode})+'\n'
        body=prefix+script.decode()+'\nprint(json.dumps(main(request)))\n'
        raw=command(['docker','exec','-i',d['id'],'python','-B','-'],220,body.encode())
        value=json.loads(raw.splitlines()[-1])
        if mode=='check':
            need(value.get('consumed') is False and value.get('provider_requests')==0,'UNEXPECTED_CHECK')
            return {k:value[k] for k in ('ok','code','consumed','resumed','provider_requests','next_eligible_at') if k in value}
        if value.get('ok') is True and value.get('resumed') is True and value.get('consumed') is True:
            need(value['revision']==access['revision']+1,'REVISION_DRIFT')
            return 'verifying','OPS_YT_VERIFIED'
        code=value.get('code')
        known={'OPS_YT_ALREADY_CONSUMED','YOUTUBE_SESSION_AUTH_EXPIRED','YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED',
               'YOUTUBE_DOWNLOAD_RATE_LIMITED','YOUTUBE_PLAYER_CHALLENGE','DISK_LOW','OPS_YT_DAILY_FULL'}
        return 'escalated',code if code in known else 'OPS_YT_CHECK_STOPPED'

    def recover(self,s):
        try:
            need(self.allowed(s) and live_policy()==self.policy,'DISABLED')
            if s.action=='restart_observer':
                fresh=read_status()
                if fresh and valid_time(fresh.get('generated_at')) and 0<=time.time()-fresh['generated_at']<=120:
                    return 'verifying','ALREADY_FRESH'
                need(command(['systemctl','show',SERVICE,'-p','ActiveState','--value'])=='active','NOT_ACTIVE')
                command(['systemctl','restart',SERVICE],45)
                return 'verifying','RESTART_SENT'
            if s.action=='archive_verified':
                with closing(db()) as conn:self.idle(conn)
                need(16_400_000_000<shutil.disk_usage(APP).free<24_000_000_000,'NO_SAFE_WORKSPACE')
                script=Path('/usr/local/lib/lighthouse-local-archive/rotate.py')
                need(hashlib.sha256(safe_read(script,150000,0)).hexdigest()==self.policy['archive_sha256'],'ARCHIVE_CHANGED')
                command(['systemctl','start','--no-block',ARCHIVE])
                return 'verifying','ARCHIVE_REQUESTED'
            if s.action=='check_youtube':return self.youtube(expected=s)
            role=next(k for k in ROLES if ACTIONS[k]==s.action and k==s.resource)
            return self.restart(role)
        except (BlockingIOError,ValueError):
            return 'escalated','ACTION_PRECONDITION_BLOCKED'


def main():
    os.umask(0o077)
    need(os.geteuid()==0 and __debug__,'HOST_ONLY')
    fd=os.open(STATE,os.O_DIRECTORY|os.O_RDONLY|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        host=Host()
        host.journal=Journal(STATE/'operations.sqlite3')
        if sys.argv[1:]==['--youtube-check']:
            print(json.dumps(host.youtube('check')));return
        need(sys.argv[1:] in ([],['--observe-only']),'INVALID_MODE')
        result=run_cycle(host.journal,host,LINK/'inbox',LINK/'public/status.json',auto='--observe-only' not in sys.argv)
        print(json.dumps({'open':len(result['incidents']),'version':1,'observed':result['generated_at']}))
    finally:
        os.close(fd)


if __name__=='__main__':
    main()
