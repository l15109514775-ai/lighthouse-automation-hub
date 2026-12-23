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
# Set this from the existing owner-approved host policy, never from a job.
# Unconfigured installations conservatively keep translated alerts open.
EXPECTED_ACCOUNT = os.environ.get('HUB_CONFIRMED_TWEET_ACCOUNT', '')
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


# Only add positive evidence for the supervisor's normal two-sample check.
# This path never enqueues jobs, mutates the hub DB or expands maintenance actions.
def _observer_module():
    import importlib.util
    path=Path('/opt/lighthouse-observer-v1/observer_snapshot_v1.py')
    need(path.resolve()==path and path.is_file(),'OBSERVER_PATH')
    for item in (path,*path.parents):
        st=item.stat()
        need(st.st_uid==0 and not st.st_mode & 0o022,'OBSERVER_OWNER')
    spec=importlib.util.spec_from_file_location('lighthouse_trusted_observer',path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tweet_versions(policy):
    # Read the running worker's four fixed pins. No Health field is required.
    output=command(['docker','inspect','--format',
        '{{.Image}} {{.State.Status}} {{.State.Pid}} {{index .Config.Labels "com.docker.compose.config-hash"}}',
        ROLES['tweet'][0]])
    image,status,pid,label=output.split()
    expected=policy['roles']['tweet']
    need(status=='running' and image==expected['image'] and label==expected['config']
         and re.fullmatch('[1-9][0-9]*',pid),'DEPLOYMENT_CHANGED')
    base=Path('/proc')/pid/'root/opt/lighthouse-hub'
    names=('services/hub/x_cost_ledger.py','services/hub/budget.py','adapters/http.py',
           'scheduler/migrations/017_x_utc_cost_ledger.sql')
    hashes={}
    for name in names:
        path=base/name
        need(not path.is_symlink() and path.is_file() and 0<path.stat().st_size<=1048576,'X_SOURCE_UNAVAILABLE')
        hashes[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _translated(conn,job,observer):
    if (job['stage']!='model_quality_rejected' or job['error_code']!='MACHINE_TRANSLATION_CHECK_FAILED'
            or not observer.published_translation_successor(conn,job,{'publications'})):
        return False
    # Narrower than the view: require a direct replacement in the same
    # generation. Edited posts need a separate reconciliation policy.
    parent=observer.TRANSLATION_SOURCE.fullmatch(job['source_id']).group('parent')
    aliases=conn.execute("""SELECT j.source_id,j.external_publish_id,substr(j.result,1,2097153),
            p.account_id,p.external_id,p.external_url,p.state,p.source_id,p.job_id,j.policy_version
        FROM jobs j JOIN publications p ON p.platform='bilibili' AND p.source_platform='x'
             AND (p.job_id=j.job_id OR p.source_id=j.source_id)
        WHERE j.job_id=? AND j.job_type='tweet_process' AND j.source_platform='x' AND j.queue='tweet'
             AND j.stage='machine_publication_visible' AND j.state='completed' AND j.error_code IS NULL
        LIMIT 2""",(parent,)).fetchall()
    if len(aliases)!=1:
        return False
    source,external,result,account,ident,url,state,pid,jid,policy=aliases[0]
    if (len(result)>2097152 or state!='completed' or pid!=source or jid!=parent or
            not EXPECTED_ACCOUNT or account!=EXPECTED_ACCOUNT or ident!=external or
            policy.split(':',1)[0]!=job['policy_version'] or
            not re.fullmatch('[0-9]{5,25}',ident or '')):
        return False
    doc=json.loads(result)
    receipt=doc['publication']
    web=doc['machine_web']
    return (receipt['state']==web['state']=='completed' and
            receipt['external_id']==web['external_publish_id']==ident and
            receipt['url']==web['external_url']==url)


def _timeline(conn,job,handle,generation,hashes):
    if (job['state']!='completed' or job['stage']!='done' or job['error_code'] is not None
            or len(job['result'])>2097152):
        return None
    result=json.loads(job['result'])
    progress=result['x_official_capture_progress_v1']
    if (result['source_mode']!='x-v2-official' or result['browser_fallback'] is not False or
            progress['job_policy']!=generation or set(progress['handles'])!={handle} or
            progress['handles'][handle]['complete'] is not True or
            progress['handles'][handle].get('continuation_token')):
        return None
    source,=[v for v in result['sources'] if v['state']!='owner_paused']
    if (source['handle']!=handle or source['state']!='observed' or source['catchup_complete'] is not True
            or source['source_authority']!='x-v2-official' or source.get('capture_reused') is not False
            or source['parse_blocked_count']!=0 or source.get('rejected_posts')):
        return None
    # Require an actual successful, calibrated official timeline read.
    receipts=conn.execute("""SELECT a.state,r.method,r.host,r.path,r.params,r.transport_mode,
                o.state,o.version,e.record,r.raw_sha256,o.raw_sha256
           FROM api_calls a LEFT JOIN source_http_receipts r
                ON r.call_id=a.call_id AND r.discovery_job_id=a.job_id
           LEFT JOIN x_cost_observations o ON o.call_id=a.call_id
           LEFT JOIN x_cost_events e ON e.call_id=a.call_id AND e.kind='full_gross_reservation'
           WHERE a.job_id=? AND a.provider='x' AND a.started_at>=?
           LIMIT 33""",(job['job_id'],job['created_at'])).fetchall()
    if not 1<=len(receipts)<=32:
        return None
    reads=[]
    for status,method,host,path,params,transport,verified,version,event,raw,observed in receipts:
        if (status!='done' or method!='GET' or host!='api.x.com' or transport!='default_tls'
                or verified!='verified' or version!='x-utc-resource-estimate-v1' or not raw or raw!=observed
                or json.loads(event)['source_files']!=hashes):
            return None
        if re.fullmatch('/2/users/[0-9]{1,30}/tweets',path):
            values=json.loads(params)
            if not values.get('pagination_token'):
                reads.append((path,values))
    if len(reads)!=1:
        return None
    path,values=reads[0]
    if not re.fullmatch('[0-9]{1,30}',values.get('since_id','')):
        return None
    return path,values


def _calibration_recovered(conn,job,now,policy):
    if (job['source_platform']!='scheduler' or job['error_code']!='X_COST_CALIBRATION_REQUIRED'
            or job['stage']!='x_official_observation' or len(job['result'])>2097152
            or not conn.execute("SELECT 1 FROM pipelines WHERE name='tweet' AND paused=0").fetchone()
            or conn.execute("SELECT 1 FROM api_calls WHERE job_id=? AND provider='x' LIMIT 1",
                            (job['job_id'],)).fetchone()):
        return False
    blocked=json.loads(job['result'])
    if blocked['source_mode']!='x-v2-official' or blocked['browser_fallback'] is not False:
        return False
    failed,=[v for v in blocked['sources'] if v['state']!='owner_paused']
    if failed['state']!='blocked' or failed['error_code']!=job['error_code']:
        return False
    handle=failed['handle']
    generation=blocked['x_official_capture_progress_v1']['job_policy']
    control=conn.execute("""SELECT c.source_files FROM x_cost_control c
        JOIN x_cost_calibrations b ON c.calibration_id=b.calibration_id AND c.version=b.version
        WHERE c.id=1 AND c.version='x-utc-resource-estimate-v1'""").fetchone()
    if not control:
        return False
    hashes=_tweet_versions(policy)
    if json.loads(control[0])!=hashes:
        return False
    query="""SELECT job_id,state,stage,error_code,created_at,updated_at,
             substr(result,1,2097153) result FROM jobs WHERE source_platform='scheduler'
             AND job_type='x_discovery' AND queue='tweet' AND policy_version=? AND """
    args=(job['policy_version'],job['created_at'])
    previous=conn.execute(query+'created_at<? ORDER BY created_at DESC LIMIT 1',args).fetchone()
    first=conn.execute(query+"created_at>? AND state='completed' ORDER BY created_at LIMIT 1",args).fetchone()
    latest=conn.execute(query+'created_at>? ORDER BY created_at DESC LIMIT 2',args).fetchall()
    if (not previous or not first or len(latest)!=2 or not 0<=now-latest[0]['updated_at']<=900
            or latest[1]['updated_at']>=latest[0]['created_at'] or latest[0]['created_at']-latest[1]['created_at']>900):
        return False
    views=[_timeline(conn,row,handle,generation,hashes) for row in (previous,first,*latest)]
    if not all(views) or len({v[0] for v in views})!=1:
        return False
    before,catchup,new,old=[v[1] for v in views]
    cursor=conn.execute('SELECT value FROM source_cursors WHERE key=?',('x-api:'+handle,)).fetchone()
    since=datetime.fromisoformat(catchup['start_time'].replace('Z','+00:00'))
    return (cursor and re.fullmatch('[0-9]{1,30}',cursor[0]) and since.tzinfo is not None
            and since.timestamp()<=previous['created_at']
            and before['since_id']==catchup['since_id']
            and int(cursor[0])>=int(new['since_id'])>=int(old['since_id'])>=int(catchup['since_id']))


def _confirmed_jobs(conn, ledger, snapshot, policy, now):
    healthy=snapshot.get('health') or {}
    if (not isinstance(healthy,dict) or healthy.get('database')!='ok' or healthy.get('status')!='ready'
            or healthy.get('stale_services')!=[] or snapshot.get('unreadable_evidence_tables',[])!=[]):
        return set()
    found=set()
    observer=None
    for key,ident in ledger.execute("""SELECT i.key,b.job_id FROM incidents i
             JOIN job_binding b ON b.key=i.key WHERE i.closed IS NULL AND i.category='job'
             AND i.state='escalated' AND i.action='notify_only' AND i.queue='tweet'
             AND i.code='JOB_REVIEW_REQUIRED'"""):
        try:
            if key!=Signal('job','JOB_REVIEW_REQUIRED','tweet',ident).key:
                continue
            job=conn.execute("""SELECT job_id,job_type,source_platform,source_id,queue,
                    policy_version,state,stage,error_code,created_at,substr(result,1,2097153) result
                    FROM jobs WHERE job_id=? AND queue='tweet' AND state='failed'""",(ident,)).fetchone()
            if not job:
                continue
            if job['job_type']=='machine_translation_node':
                if observer is None:
                    observer=_observer_module()
                ok=_translated(conn,job,observer)
            elif job['job_type']=='x_discovery':
                ok=_calibration_recovered(conn,job,now,policy)
            else:
                continue
            if ok:
                found.add(key)
        except (ValueError,KeyError,TypeError,AttributeError,IndexError,OverflowError,RecursionError,
                sqlite3.Error,ImportError,SyntaxError,OSError,subprocess.SubprocessError):
            # Evidence unavailable. Do not clear this incident or block other checks.
            continue
    return found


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
                    if not data['unhealthy']['tweet']:
                        scope.update(_confirmed_jobs(conn,ledger,snapshot,self.policy,now))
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
