"""Only temporary SQLite ledgers, owned status files and simulated host actions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

from services.hub import maintenance_supervisor as sup

NOW = 1_800_000_000.0
FAULT = sup.Signal('workers','STALE_WORKER','video','acquisition','restart_acquisition')
REMOTE = sup.Signal('remote','PUBLISH_UNKNOWN','moderation','private-job','existing_flow')
NATIVE_READ = sup.safe_read


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args,**kwargs):
        pytest.fail('unexpected host command or network call')
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(subprocess,'run',forbidden)
    if os.name!='posix':
        # The non-POSIX tests exercise orchestration. Real fsync and link defenses
        # are tested separately on the target OS.
        monkeypatch.setattr(sup,'save',lambda path,data,mode=0: path.write_text(json.dumps(data)))
        monkeypatch.setattr(sup,'safe_read',lambda path,limit,owner=None: path.read_bytes())


@pytest.fixture
def journal(tmp_path):
    return sup.Journal(tmp_path.resolve()/'local.sqlite3')


def rows(journal,query,args=()):
    with closing(journal.connect()) as db:
        return [dict(item) for item in db.execute(query,args)]


def ready(journal,signals=(FAULT,),begin=NOW):
    for delta in (0,60,120):
        journal.reconcile(signals,{s.category for s in signals},begin+delta)
    return journal.get_ready()


def evidence(now=NOW):
    snap={'version':'lighthouse-observer-snapshot-v1','read_only':True,'provider_requests':0,
          'generated_at':now,'backup':{'status':'verified'},'youtube_rss':{'status':'fresh'},
          'failures':[],'health':{'database':'ok','status':'ready','stale_services':[]}}
    info={'space':40_000_000_000,'unhealthy':{name:False for name in sup.ACTIONS if name!='observer'},
          'access':{'paused':0,'revision':9,'error_code':None},
          'unresolved':[],'remote_known':True,'jobs':[],'jobs_known':True,'overdue':False}
    return snap,info


class SimulatedHost:
    def __init__(self,*signals):
        self.signals=signals
        self.observed={s.category for s in signals}
        self.calls=[]
        self.enabled=True
        self.next_signals=None
        self.fault=None

    def sense(self,now):
        if self.next_signals is not None:
            value=self.signals
            self.signals=self.next_signals
            self.next_signals=None
            return value,self.observed
        return self.signals,self.observed

    def allowed(self,signal):
        return self.enabled

    def recover(self,signal):
        self.calls.append(signal)
        if self.fault:
            raise self.fault
        return 'verifying','RESTART_SENT'


def tick(journal,adapter,now,auto=True):
    inbox=journal.path.parent/'inbox'
    inbox.mkdir(exist_ok=True)
    return sup.run_cycle(journal,adapter,inbox,journal.path.parent/'report.json',now,auto=auto)


def test_one_fixed_action_then_independent_verification(journal):
    host=SimulatedHost(FAULT)
    for delta in (0,60):
        assert tick(journal,host,NOW+delta)['incidents'][0]['state']=='observing'
        assert not host.calls
    result=tick(journal,host,NOW+120)
    assert result['incidents'][0]['state']=='verifying' and not result['incidents'][0]['requestable']
    assert host.calls==[FAULT]
    assert tick(journal,host,NOW+180)['incidents']
    assert tick(journal,host,NOW+430)['incidents'][0]['state']=='escalated'
    assert len(host.calls)==1
    host.signals=()
    assert tick(journal,host,NOW+490)['incidents']
    done=tick(journal,host,NOW+550)
    assert not done['incidents']
    assert [e['name'] for e in done['events']].count('lighthouse.recovered')==1
    assert len(rows(journal,"SELECT * FROM audit WHERE reason='CLAIMED'"))==1


def test_racing_claims_reserve_exactly_once(journal):
    item,=ready(journal)
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers=list(pool.map(lambda _:journal.claim(item,NOW+121),range(4)))
    assert sum(answers)==1
    assert not journal.get_ready()
    assert len(rows(journal,"SELECT * FROM audit WHERE reason='CLAIMED'"))==1


def test_crash_between_reservation_and_answer_never_replays(journal):
    host=SimulatedHost(FAULT)
    ready(journal)
    host.fault=SystemExit(70)
    with pytest.raises(SystemExit):
        tick(journal,host,NOW+180)
    assert rows(journal,"SELECT state FROM incidents")==[{'state':'running'}]
    reopened=sup.Journal(journal.path)
    host.fault=None
    for delta in (240,300,360,420,600,86401):
        output=tick(reopened,host,NOW+delta)
        assert output['incidents'][0]['state']=='unknown'
        assert not output['incidents'][0]['requestable']
    assert len(host.calls)==1


def test_timeout_is_opaque_and_final(journal):
    host=SimulatedHost(FAULT)
    ready(journal)
    host.fault=TimeoutError('sensitive-URL-must-not-appear')
    report=tick(journal,host,NOW+180)
    assert report['incidents'][0]['state']=='unknown'
    assert 'sensitive-URL' not in json.dumps(report)
    assert 'sensitive-URL' not in json.dumps(rows(journal,'SELECT * FROM audit'))
    tick(journal,host,NOW+240)
    assert len(host.calls)==1


@pytest.mark.parametrize('condition',['disabled','read_only','recovered','action_changed','later_due'])
def test_revalidate_at_claim_time(journal,condition):
    host=SimulatedHost(FAULT)
    ready(journal)
    if condition=='disabled':host.enabled=False
    if condition=='recovered':host.next_signals=()
    if condition=='action_changed':host.next_signals=(sup.Signal('workers',FAULT.code,'video','acquisition'),)
    if condition=='later_due':host.next_signals=(sup.Signal('workers',FAULT.code,'video','acquisition',FAULT.action,NOW+7200),)
    tick(journal,host,NOW+180,auto=condition!='read_only')
    assert not host.calls and not rows(journal,"SELECT * FROM incidents WHERE attempted IS NOT NULL")


def test_budget_exhaustion_and_single_action_per_cycle(journal):
    signals=[sup.Signal('workers','STALE_WORKER','system',role,action) for role,action in sup.ACTIONS.items()]
    host=SimulatedHost(*signals)
    for delta in (0,60,120,180,240,300,360,420):
        count=len(host.calls)
        tick(journal,host,NOW+delta)
        assert len(host.calls)-count<=1
    assert len(host.calls)==4 and len({s.action for s in host.calls})==4
    assert len(rows(journal,"SELECT * FROM incidents WHERE state='deferred' AND due>?",(NOW+420,)))==len(signals)-4


@pytest.mark.parametrize('action,span',[('restart_acquisition',21600),('check_youtube',86400),('archive_verified',86400)])
def test_repeat_fault_cannot_bypass_cooldown_via_new_incident(journal,action,span):
    signal=sup.Signal('workers','STALE_WORKER','video','a',action)
    first,=ready(journal,[signal])
    assert journal.claim(first,NOW+120)
    journal.answer(first,NOW+121,'verifying','ACTION_SENT')
    for delta in (180,240):
        journal.reconcile([],{'workers'},NOW+delta)
    new,=ready(journal,[signal],NOW+span-180)
    assert new['id']!=first['id']
    assert not journal.claim(new,NOW+span-60)
    assert not journal.get_ready()


def test_duplicate_or_out_of_order_inbox_does_not_authorize_action(journal):
    host=SimulatedHost(FAULT)
    output=tick(journal,host,NOW)
    key=output['incidents'][0]['incident_id']
    for timestamp in (NOW-1,NOW+12,float('nan'),None,True):
        assert not journal.request(key,timestamp,NOW)
    assert not journal.request(key,NOW,NOW+301)
    assert not journal.request('0'*32,NOW,NOW)
    assert journal.request(key,NOW,NOW)
    assert not journal.request(key,NOW,NOW)
    assert not journal.get_ready() and not host.calls
    assert not tick(journal,host,NOW+60)['incidents'][0]['state']=='running'
    assert not host.calls
    tick(journal,host,NOW+120)
    assert not journal.request(key,NOW+125,NOW+125)
    assert len(host.calls)==1


@pytest.mark.parametrize('change',[{'action':'restart_observer'},{'job_id':'invented'},
    {'incident_id':'0'*32},{'created_at':NOW-3600},{'args':'sensitive-command'}, {'created_at':'now'}])
def test_reject_untrusted_trigger_input(journal,change):
    key=ready(journal)[0]['id']
    inbox=journal.path.parent/'inbox'
    inbox.mkdir()
    body={'incident_id':key,'created_at':NOW+120,**change}
    (inbox/(key+'.json')).write_text(json.dumps(body))
    sup.receive(inbox,journal,NOW+120)
    assert rows(journal,'SELECT * FROM requests')==[]
    assert 'sensitive-command' not in json.dumps(journal.public(NOW+120))


@pytest.mark.parametrize('delta',[-200,1,float('inf'),None])
def test_missing_or_stale_sensor_never_closes_remote_fault(journal,delta):
    snap,info=evidence(NOW)
    if delta is None:snap=None
    else:snap['generated_at']=NOW+delta
    journal.reconcile([REMOTE],{'remote'},NOW-120)
    for moment in (NOW,NOW+60):
        if snap is not None and delta==1:snap['generated_at']=moment+1
        signals,scope=sup.derive(snap,moment,info)
        assert not any(s.action not in ('restart_observer','notify_only') for s in signals)
        journal.reconcile(signals,scope,moment)
    current=journal.public(NOW+60)['incidents']
    assert any(r['code']=='PUBLISH_UNKNOWN' for r in current)
    assert not any(r['state']=='recovered' for r in current)


def test_missing_evidence_and_truncated_publications_do_not_resolve(journal):
    journal.reconcile([REMOTE],{'remote'},NOW)
    for delta in (60,120,180):
        snap,info=evidence(NOW+delta)
        info['remote_known']=False
        signals,scope=sup.derive(snap,NOW+delta,info)
        journal.reconcile(signals,scope,NOW+delta)
    incident,=journal.public(NOW+180)['incidents']
    assert incident['code']=='PUBLISH_UNKNOWN' and not incident['requestable']
    assert not journal.request(incident['incident_id'],NOW+180,NOW+180)
    assert not journal.get_ready() and 'private-job' not in json.dumps(journal.public(NOW+180))


@pytest.mark.parametrize('err',['YOUTUBE_PLAYER_CHALLENGE','YOUTUBE_DOWNLOAD_RATE_LIMITED',
                                'YOUTUBE_SESSION_AUTH_EXPIRED','SENSITIVE_PROVIDER_ERROR'])
def test_no_authorization_for_rate_session_or_challenge(err):
    snap,info=evidence()
    info.update(access=dict(paused=1,error_code=err,revision=9),approval={'approved':True})
    signals,_=sup.derive(snap,NOW,info)
    assert len(signals)==1 and signals[0].action=='notify_only'
    assert 'SENSITIVE' not in signals[0].code


def test_unauthorized_youtube_pause_stays_notify_only(journal):
    snap,info=evidence()
    info['access']=dict(paused=1,revision=9,error_code='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED')
    signals,_=sup.derive(snap,NOW,info)
    assert len(signals)==1 and signals[0].action=='notify_only'
    assert ready(journal,signals)==[]
    assert not journal.public(NOW+120)['incidents'][0]['requestable']


def test_repeated_sensor_poll_and_gap_are_not_new_recovery_samples(journal):
    journal.reconcile([FAULT],{'workers'},NOW)
    for delta in (0,5,15,19):
        journal.reconcile([FAULT],{'workers'},NOW+delta)
    assert rows(journal,'SELECT samples FROM incidents')==[{'samples':1}]
    journal.reconcile([FAULT],{'workers'},NOW+60)
    journal.reconcile([FAULT],{'workers'},NOW+400)
    assert not journal.get_ready()
    for delta in (460,460,470,473):
        journal.reconcile([],{'workers'},NOW+delta)
    assert journal.public(NOW+480)['incidents']
    journal.reconcile([],set(),NOW+500)
    journal.reconcile([],{'workers'},NOW+560)
    assert journal.public(NOW+560)['incidents']
    journal.reconcile([],{'workers'},NOW+880)
    assert journal.public(NOW+880)['incidents']
    journal.reconcile([],{'workers'},NOW+940)
    assert not journal.public(NOW+940)['incidents']


def test_repeated_snapshot_cannot_supply_recovery_evidence(journal):
    journal.reconcile([FAULT],{'workers'},NOW,sample_at=NOW)
    journal.reconcile([],{'workers'},NOW+60,sample_at=NOW+60)
    assert not journal.reconcile([],{'workers'},NOW+120,sample_at=NOW+60)
    assert journal.public(NOW+120)['incidents']
    assert journal.reconcile([],{'workers'},NOW+130,sample_at=NOW+125)
    assert not journal.public(NOW+130)['incidents']


def test_escalation_after_claim_notifies_once_and_is_never_a_new_grant(journal):
    item,=ready(journal)
    assert journal.claim(item,NOW+120)
    journal.answer(item,NOW+121,'escalated','OPS_YT_CHECK_STOPPED')
    for delta in (180,240,300):
        journal.reconcile([FAULT],{'workers'},NOW+delta)
    report=journal.public(NOW+301)
    ticket,=report['incidents']
    notices=[e for e in report['events'] if e['code']=='MAINTENANCE_REVIEW_REQUIRED']
    assert len(notices)==1 and notices[0]['incident_id']==ticket['attention_id']!=item['id']
    assert not ticket['requestable'] and not journal.request(ticket['attention_id'],NOW+301,NOW+301)
    assert not journal.get_ready()


def test_a_request_cannot_be_issued_again_after_host_accepts(journal):
    journal.reconcile([FAULT],{'workers'},NOW)
    item,=journal.public(NOW)['incidents']
    assert item['requestable']
    assert journal.request(item['incident_id'],NOW,NOW)
    assert not journal.public(NOW)['incidents'][0]['requestable']


def test_missed_heartbeat_is_not_evidence_of_recovery(journal):
    journal.reconcile([FAULT],{'workers'},NOW)
    for delta in (60,120,180):
        snap,info=evidence(NOW+delta)
        info['unhealthy']['acquisition']=None
        alerts,scope=sup.derive(snap,NOW+delta,info)
        journal.reconcile(alerts,scope,NOW+delta)
    assert any(i['code']==FAULT.code for i in journal.public(NOW+180)['incidents'])


def test_job_alarms_never_imply_permission_to_run_maintenance(journal):
    snap,info=evidence()
    sensitive='not-allowed-here'
    info.update(jobs=[(sensitive,'video','awaiting_review','UPSTREAM_PRIVATE_DETAIL')],jobs_known=False)
    alerts,scope=sup.derive(snap,NOW,info)
    assert len(alerts)==1 and alerts[0].action=='notify_only'
    journal.reconcile(alerts,scope,NOW)
    raw=json.dumps(journal.public(NOW))
    assert 'UPSTREAM_PRIVATE_DETAIL' not in raw and sensitive not in raw
    for delta in (60,120):
        journal.reconcile([],scope,NOW+delta)
    assert journal.public(NOW+120)['incidents']
    for delta in (180,240):
        journal.reconcile([],{alerts[0].key},NOW+delta)
    assert not journal.public(NOW+240)['incidents']


def test_trigger_prioritizes_only_with_matching_active_id(journal):
    other=sup.Signal('workers',FAULT.code,'video','publication','restart_publication')
    ready(journal,[FAULT,other])
    id_by_role={row['action']:row['id'] for row in journal.get_ready()}
    ident=id_by_role[other.action]
    inbox=journal.path.parent/'inbox'
    inbox.mkdir()
    request=inbox/(ident+'.json')
    request.write_text(json.dumps({'incident_id':ident,'created_at':NOW+120}))
    sup.receive(inbox,journal,NOW+120)
    assert not request.exists()
    assert journal.get_ready()[0]['id']==ident
    assert not journal.request(ident,NOW+120,NOW+120)
    assert len(rows(journal,'SELECT * FROM requests'))==1
    assert not any(r['attempted'] for r in journal.get_ready())


def test_unsafe_control_and_invalid_audit_do_not_partially_commit(journal):
    damaged=sup.Signal('workers','STALE_WORKER','video','acquisition','shell')
    with pytest.raises(ValueError):
        journal.reconcile([FAULT,damaged],{'workers'},NOW)
    assert not rows(journal,'SELECT * FROM audit') and not rows(journal,'SELECT * FROM incidents')
    item,=ready(journal)
    assert journal.claim(item,NOW+120)
    with pytest.raises(ValueError):
        journal.answer(item,NOW+121,'verifying','private text')
    assert rows(journal,'SELECT state FROM incidents')==[{'state':'running'}]


@pytest.fixture()
def platform(tmp_path,monkeypatch,journal):
    """Load the real host adapter with private directories and no OS actions."""
    root=tmp_path.resolve()
    source=Path(__file__).resolve().parents[1]/'scripts/ops/autocare.py'
    monkeypatch.setitem(sys.modules,'maintenance_supervisor',sup)
    if os.name!='posix':
        monkeypatch.setitem(sys.modules,'fcntl',SimpleNamespace())
    spec=importlib.util.spec_from_file_location('simulated_autocare',source)
    host=importlib.util.module_from_spec(spec)
    path=sys.path[:]
    try:spec.loader.exec_module(host)
    finally:sys.path[:]=path
    for name in ('APP','BIN','CONFIG','STATE','LINK'):
        p=root/name.lower()
        p.mkdir()
        monkeypatch.setattr(host,name,p)
    monkeypatch.setattr(host,'OBSERVER',root/'status.json')
    app=host.APP
    (app/'config').mkdir()
    (app/'data').mkdir()
    dbpath=app/'data/hub.sqlite3'
    now=NOW
    with closing(sqlite3.connect(dbpath)) as conn:
        conn.executescript("""
          CREATE TABLE jobs(job_id TEXT,queue TEXT,job_type TEXT,state TEXT,lease_owner TEXT,lease_until REAL,
                            error_code TEXT,updated_at REAL);
          CREATE TABLE publications(job_id TEXT,state TEXT,updated_at REAL);
          CREATE TABLE pipelines(name TEXT,paused INTEGER);
          CREATE TABLE heartbeats(name TEXT,at REAL);
          CREATE TABLE youtube_acquisition_access(singleton INTEGER,paused INTEGER,revision INTEGER,error_code TEXT,
                  updated_at REAL,not_before REAL,next_job_at REAL);
          CREATE TABLE replay_rss_candidates_v1(video_id TEXT,state TEXT,feed_sha TEXT,error_code TEXT);
          CREATE TABLE replay_fifo_dispatches_v4(local_day TEXT);
          INSERT INTO pipelines VALUES('video',0);
        """)
        conn.executemany('INSERT INTO heartbeats VALUES(?,?)',[
            (label,now-400 if role=='acquisition' else now)
            for role,(_,label) in host.ROLES.items()])
        conn.execute('INSERT INTO youtube_acquisition_access VALUES(1,0,9,NULL,?,0,0)',(now-4100,))
        conn.commit()
    def mutate(sql,params=()):
        with closing(sqlite3.connect(dbpath)) as conn:
            conn.execute(sql,params)
            conn.commit()
    payload=b'# intentional test fixture, no executable'
    (host.BIN/'ops_youtube.py').write_bytes(payload)
    policy={'enabled':True,'enabled_actions':sorted(sup.CONTROL),'version':1,
            'roles':{r:{'image':'sha256:'+'a'*64,'config':'b'*64} for r in host.ROLES},
            'module_sha256':hashlib.sha256(payload).hexdigest(),'probe_sha256':'d'*64}
    deployment={'id':'1'*64,'image':'sha256:'+'a'*64,'config':'b'*64,'started':NOW-1000,
                'health':'unhealthy','status':'running','count':0,'pid':200}
    commands=[]
    locks=[]
    def issue(argv,deadline=15,stdin=None):
        commands.append((argv,deadline,stdin))
        if argv[:2]==['docker','exec']:
            return json.dumps(dict(ok=True,consumed=True,resumed=True,revision=10))
        return ''
    monkeypatch.setattr(host,'command',issue)
    monkeypatch.setattr(host,'container',lambda _:deployment)
    monkeypatch.setattr(host,'lock',lambda stack,key:locks.append(key))
    monkeypatch.setattr(host,'live_policy',lambda:policy)
    monkeypatch.setattr(host,'time',SimpleNamespace(time=lambda:NOW))
    monkeypatch.setattr(host,'shutil',SimpleNamespace(disk_usage=lambda _:SimpleNamespace(free=40_000_000_000)))
    def limited(path,limit,owner=None):
        assert path.resolve().is_relative_to(root)
        return path.read_bytes()
    monkeypatch.setattr(host,'safe_read',limited)
    adapter=host.Host()
    adapter.journal=journal
    return SimpleNamespace(adapter=adapter,host=host,mutate=mutate,commands=commands,locks=locks,
                           policy=policy,deployment=deployment)


def test_restart_is_pinned_to_exact_deployment_and_lock_set(platform):
    h=platform
    assert h.adapter.recover(FAULT)==('verifying','RESTART_SENT')
    assert len(h.commands)==1
    assert h.commands[0][0]==['docker','restart','--time','30',h.deployment['id']]
    assert {'video','moderation','heavy','replay-multipart-producer-v4','replay-fifo-dispatch-v4'}<=set(h.locks)


@pytest.mark.parametrize('blocker',[
    'active','processing_no_lease','stale_lease','publication_unknown','dispatching','publish_unknown',
    'paused','source_paused','recovered','clock_skew','missing','changed_config','changed_image',
    'startup','restarting','healthy','disabled','role_not_allowed','pause_file','busy'])
def test_worker_restart_refuses_live_work_or_untrusted_target(platform,blocker,monkeypatch):
    h=platform
    if blocker in ('active','processing_no_lease','stale_lease','publish_unknown'):
        state={'stale_lease':'failed','publish_unknown':'publish_unknown'}.get(blocker,'processing')
        owner='busy' if blocker in ('active','stale_lease') else None
        h.mutate("INSERT INTO jobs VALUES('job','video','owned',?,?,?,NULL,?)",
                 (state,owner,NOW+180 if owner else None,NOW))
    if blocker in ('publication_unknown','dispatching'):
        h.mutate("INSERT INTO publications VALUES('child',?,?)",('unknown' if blocker=='publication_unknown' else 'dispatching',NOW))
    if blocker=='paused':h.mutate("UPDATE pipelines SET paused=1")
    if blocker=='source_paused':h.mutate("UPDATE youtube_acquisition_access SET paused=1")
    if blocker in ('recovered','clock_skew'):
        h.mutate("UPDATE heartbeats SET at=?",(NOW+500 if blocker=='clock_skew' else NOW,))
    if blocker=='missing':h.mutate('DELETE FROM heartbeats')
    if blocker=='changed_config':h.deployment['config']='another'
    if blocker=='changed_image':h.deployment['image']='another'
    if blocker=='startup':h.deployment['started']=NOW-65
    if blocker=='restarting':h.deployment['count']=3
    if blocker=='healthy':h.deployment['health']='healthy'
    if blocker=='disabled':h.policy['enabled']=False
    if blocker=='role_not_allowed':h.policy['enabled_actions']=[]
    if blocker=='pause_file':(h.host.CONFIG/'pause').touch()
    if blocker=='busy':
        def busy(*args):raise BlockingIOError()
        monkeypatch.setattr(h.host,'lock',busy)
    assert h.adapter.recover(FAULT)[0]=='escalated'
    assert not h.commands


def approved_probe(h):
    cfg=h.host.CONFIG/'youtube-once.json'
    req=dict(video_id='ownedTEST01',revision=9,feed_sha='e'*64,approval_id=str(uuid.uuid4()),
             expires_at=NOW+7200,cooldown_seconds=3600,probe_sha256=h.policy['probe_sha256'])
    cfg.write_text(json.dumps(req))
    (h.host.APP/'config/replay-fifo-policy-v4.json').write_text(json.dumps(dict(
        dispatch_timezone='Asia/Shanghai',max_download_dispatches_per_day=4)))
    h.mutate("UPDATE youtube_acquisition_access SET paused=1,error_code='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'")
    h.mutate("INSERT INTO replay_rss_candidates_v1 VALUES(?,'held',?,'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED')",
             (req['video_id'],req['feed_sha']))
    h.deployment['health']='healthy'
    return cfg,req,sup.Signal('youtube','YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED','video','gate-9','check_youtube')


@pytest.mark.parametrize('fault',['expired','missing','revision','feed','cooldown','window','old_gate',
                                 'unexpected_key','changed_script','inflight','remote','limited'])
def test_probe_must_have_matching_gate_approval_and_idle_host(platform,fault):
    h=platform
    cfg,req,signal=approved_probe(h)
    if fault=='expired':req['expires_at']=NOW
    if fault=='revision':req['revision']=10
    if fault=='feed':req['feed_sha']='f'*64
    if fault=='cooldown':req['cooldown_seconds']=20
    if fault=='window':req['cooldown_seconds']=4200
    if fault=='unexpected_key':req['command']='ignored'
    if fault=='old_gate':signal=sup.Signal('youtube',signal.code,'video','gate-8','check_youtube')
    if fault=='changed_script':(h.host.BIN/'ops_youtube.py').write_bytes(b'changed')
    if fault=='remote':h.mutate("INSERT INTO publications VALUES('x','unknown',?)",(NOW,))
    if fault=='inflight':
        h.mutate("INSERT INTO jobs VALUES ('job','video','owned','processing','busy',?,NULL,?)",(NOW+30,NOW))
    if fault=='limited':
        today=h.host.datetime.fromtimestamp(NOW,h.host.ZoneInfo('Asia/Shanghai')).date().isoformat()
        for _ in range(4):h.mutate('INSERT INTO replay_fifo_dispatches_v4 VALUES(?)',(today,))
    cfg.write_text(json.dumps(req))
    if fault=='missing':cfg.unlink()
    assert h.adapter.recover(signal)[0]=='escalated' and not h.commands


def test_supervisor_uses_exact_preapproved_probe_only(platform):
    h=platform
    _,_,signal=approved_probe(h)
    assert h.adapter.recover(signal)==('verifying','OPS_YT_VERIFIED')
    assert len(h.commands)==1
    argv,_,body=h.commands[0]
    assert argv==['docker','exec','-i',h.deployment['id'],'python','-B','-']
    assert b"'mode': 'execute'" in body and b'cookie' not in body.lower()


def test_failed_job_must_be_seen_as_current_before_a_durable_recovery(platform):
    h=platform
    job=str(uuid.uuid4())
    h.mutate("UPDATE heartbeats SET at=?",(NOW,))
    h.mutate("INSERT INTO jobs VALUES (?,'video','youtube_replay_download_v4','awaiting_review',NULL,NULL,?,?)",
             (job,'YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED',NOW))
    root=h.host.OBSERVER
    snap,_=evidence()
    snap['failures']=[dict(job_id=job,is_current=True,is_historical=False)]
    root.write_text(json.dumps(snap))
    alerts,scope=h.adapter.sense(NOW)
    assert any(a.category=='job' and a.resource==job for a in alerts)
    h.adapter.journal.reconcile(alerts,scope,NOW)
    snap['failures']=[]
    for delta in (60,120,180,240):
        if delta==180:h.mutate("UPDATE jobs SET state='completed' WHERE job_id=?",(job,))
        snap['generated_at']=NOW+delta
        root.write_text(json.dumps(snap))
        alerts,scope=h.adapter.sense(NOW+delta)
        h.adapter.journal.reconcile(alerts,scope,NOW+delta)
        incidents=h.adapter.journal.public(NOW+delta)['incidents']
        assert any(i['code']=='YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED' for i in incidents)==(delta<240)


def test_missing_hash_or_invalid_approval_rejected_before_driver(platform,monkeypatch):
    h=platform
    _,_,signal=approved_probe(h)
    before=h.policy.copy()
    monkeypatch.setattr(h.host,'live_policy',lambda:{**before,'enabled':False})
    assert h.adapter.recover(signal)[0]=='escalated' and not h.commands


@pytest.mark.parametrize('state',['active','paused','unknown'])
def test_running_archive_never_displaces_existing_jobs(platform,state):
    h=platform
    if state=='active':h.mutate("INSERT INTO jobs VALUES ('a','video','owned','processing','reserved',?,NULL,?)",(NOW+300,NOW))
    if state=='paused':h.mutate('UPDATE pipelines SET paused=1')
    if state=='unknown':h.mutate("INSERT INTO publications VALUES('unconfirmed','unknown',?)",(NOW,))
    assert h.adapter.recover(sup.Signal('disk','DISK_LOW','system','volume','archive_verified'))[0]=='escalated'
    assert not h.commands


@pytest.mark.parametrize('space',[0,16_400_000_000,24_000_000_000,50_000_000_000])
def test_archive_only_within_approved_band(platform,monkeypatch,space):
    h=platform
    monkeypatch.setattr(h.host.shutil,'disk_usage',lambda _:SimpleNamespace(free=space))
    assert h.adapter.recover(sup.Signal('disk','DISK_LOW','system','volume','archive_verified'))[0]=='escalated'
    assert not h.commands


def test_youtube_check_never_consumes_permission(platform,monkeypatch):
    h=platform
    approved_probe(h)
    def check(argv,deadline,stdin):
        assert b"'mode': 'check'" in stdin
        return json.dumps(dict(ok=False,code='OPS_YT_DAILY_FULL',consumed=True,resumed=False,provider_requests=1))
    monkeypatch.setattr(h.host,'command',check)
    with pytest.raises(ValueError):
        h.adapter.youtube('check')


@pytest.mark.parametrize('request_error',['untrusted_owner','hardlink','oversize','directory'])
def test_file_reader_rejects_unsafe_inbox_before_open(tmp_path,request_error):
    p=tmp_path.resolve()/'marker'
    p.write_text('synthetic')
    owner=p.lstat().st_uid
    if request_error=='untrusted_owner':owner+=1
    if request_error=='hardlink':os.link(p,p.with_suffix('.other'))
    if request_error=='oversize':p.write_bytes(b'0'*513)
    if request_error=='directory':p=tmp_path.resolve()
    with pytest.raises(ValueError):
        NATIVE_READ(p,512,owner=owner)


def test_duplicate_claim_and_stale_output_cannot_overwrite_completion(journal):
    item,=ready(journal)
    assert journal.claim(item,NOW+120)
    journal.answer(item,NOW+130,'verifying','RESTART_SENT')
    assert not journal.claim(item,NOW+131)
    with pytest.raises(ValueError):
        journal.answer(item,NOW+135,'unknown','LATE_ANSWER')
    assert rows(journal,'SELECT state,outcome FROM incidents')==[dict(state='verifying',outcome='RESTART_SENT')]


@pytest.mark.parametrize('change',[{'provider_requests':1},{'read_only':False},
                                 {'version':'wrong'},{'generated_at':'yesterday'}])
def test_bad_snapshot_cannot_arm_worker_restarts(change):
    snap,info=evidence()
    snap.update(change)
    info['unhealthy']['acquisition']=True
    signals,observed=sup.derive(snap,NOW,info)
    assert observed=={'observer'}
    assert not any(s.action=='restart_acquisition' for s in signals)


def test_no_response_or_ambiguous_remote_check_does_not_open_gate(platform,monkeypatch):
    h=platform
    _,_,incident=approved_probe(h)
    def unavailable(argv,deadline,data):
        return json.dumps(dict(ok=True,consumed=False,resumed=False,code='INTERNAL_SENSITIVE_DETAIL'))
    monkeypatch.setattr(h.host,'command',unavailable)
    result=h.adapter.recover(incident)
    assert result[0]=='escalated' and 'SENSITIVE' not in result[1]
    with closing(h.host.db()) as db:
        assert db.execute('SELECT paused FROM youtube_acquisition_access').fetchone()[0]==1
