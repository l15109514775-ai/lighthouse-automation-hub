"""Owned SQLite data only. No live account, service restart or network."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import json,sqlite3,sys,uuid,types
import pytest

from unittest.mock import patch
from services.hub import observer_snapshot_v1 as obs
from services.hub import maintenance_supervisor
from services.hub.maintenance_supervisor import Journal, Signal
import importlib.util
spec=importlib.util.spec_from_file_location('isolated_autocare',Path(__file__).resolve().parents[1]/'scripts/ops/autocare.py')
a=importlib.util.module_from_spec(spec)
modules={'maintenance_supervisor': maintenance_supervisor}
if sys.platform=='win32':
    modules['fcntl']=types.ModuleType('fcntl')
with patch.dict(sys.modules, modules), patch.object(sys, 'path', sys.path.copy()):
    spec.loader.exec_module(a)
a.EXPECTED_ACCOUNT='site_uid:1000000000000000'
NOW=1800000000
j=lambda: str(uuid.uuid4())
encode=json.dumps
POL='machine-tweet-v4-api-relations'
GEN=POL+':source-4'
PIN={'test':'fingerprint'}
ACC='site_uid:1000000000000000'
SOURCE='89000000'
UID='120000001'
URL='https://t.bilibili.com/'+UID
TEMPLATE="""CREATE TABLE jobs(job_id PRIMARY KEY,job_type,source_platform,source_id,queue,policy_version,
state,stage,error_code,created_at,updated_at,result,external_publish_id);
CREATE TABLE publications(platform,source_platform,source_id,account_id,external_id,external_url,state,job_id);
CREATE TABLE api_calls(call_id,job_id,provider,state,started_at);
CREATE TABLE source_http_receipts(call_id,discovery_job_id,method,host,path,params,transport_mode,raw_sha256);
CREATE TABLE x_cost_observations(call_id,state,version,raw_sha256);
CREATE TABLE x_cost_events(call_id,kind,record);
CREATE TABLE x_cost_control(id,version,calibration_id,source_files);
CREATE TABLE x_cost_calibrations(calibration_id,version);
CREATE TABLE source_cursors(key,value);
CREATE TABLE pipelines(name,paused);
INSERT INTO pipelines VALUES('tweet',0);
"""

@pytest.fixture
def case(tmp_path,monkeypatch):
    conn=sqlite3.connect(tmp_path/'sample.db',isolation_level=None)
    conn.row_factory=sqlite3.Row
    conn.executescript(TEMPLATE)
    journal=Journal(tmp_path/'ops.db')
    status={'version':'lighthouse-observer-snapshot-v1','generated_at':NOW,'provider_requests':0,
            'read_only':True,'failures':[],'health':{'database':'ok','status':'ready','stale_services':[]}}
    def facts(*args):
        return dict(unhealthy={key:False for key in a.ROLES},access={'paused':False},space=40_000_000_000,
                    unresolved=[],remote_known=True,jobs=[],jobs_known=False)
    def db():
        c=sqlite3.connect((tmp_path/'sample.db').as_uri()+'?mode=ro',uri=True)
        c.row_factory=sqlite3.Row
        return c
    monkeypatch.setattr(a,'db',db)
    monkeypatch.setattr(a,'read_status',lambda:status)
    monkeypatch.setattr(a,'facts',facts)
    monkeypatch.setattr(a,'_observer_module',lambda:obs)
    monkeypatch.setattr(a,'_tweet_versions',lambda *_:PIN)
    host=object.__new__(a.Host)
    host.policy={}
    host.journal=journal
    def cycle(offset):
        status['generated_at']=NOW+offset
        signals,scope=host.sense(NOW+offset)
        journal.reconcile(signals,scope,NOW+offset,sample_at=host.sample_at)
    yield conn,journal,status,cycle
    conn.close()


def insert(conn,job,kind,platform,source,policy,state,stage,err,stamp,result,external=None):
    conn.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                 (job,kind,platform,source,'tweet',policy,state,stage,err,stamp,stamp+5,encode(result),external))


def register(journal,job):
    journal.reconcile([Signal('job','JOB_REVIEW_REQUIRED','tweet',job)],set(),NOW-120)


def translated(case):
    c,journal,_,_=case
    parent,base,replacement=j(),j(),j()
    record={'machine_model_resolution':{'parent':{'selected_model_job_id':replacement}},
            'machine_web':{'state':'completed','external_publish_id':UID,'external_url':URL},
            'publication':{'state':'completed','external_id':UID,'url':URL}}
    insert(c,parent,'tweet_process','x',SOURCE,GEN,'completed','machine_publication_visible',None,NOW-830,record,UID)
    insert(c,base,'machine_translation_node','machine_model',parent+':parent:v8:revision-1',
           POL,'failed','model_quality_rejected','MACHINE_TRANSLATION_CHECK_FAILED',NOW-900,{})
    insert(c,replacement,'machine_translation_node','machine_model',parent+':parent:v11:revision-1',
           POL,'completed','model_receipts_verified',None,NOW-860,{})
    c.execute('INSERT INTO publications VALUES(?,?,?,?,?,?,?,?)',('bilibili','x',SOURCE,ACC,UID,URL,'completed',parent))
    register(journal,base)
    return parent,base,replacement


def x_case(case):
    c,journal,_,_=case
    version='x-utc-resource-estimate-v1'
    code='X_COST_CALIBRATION_REQUIRED'
    c.execute('INSERT INTO x_cost_control VALUES(1,?,1,?)',(version,encode(PIN)))
    c.execute('INSERT INTO x_cost_calibrations VALUES(1,?)',(version,))
    c.execute("INSERT INTO source_cursors VALUES('x-api:sample','17')")
    jobs=[]
    for i,stamp in enumerate([NOW-1800,NOW-1500,NOW-1200,NOW-400,NOW-50]):
        key=j();jobs.append(key)
        failure=i==1
        record={'source_mode':'x-v2-official','browser_fallback':False,'sources':[
            {'handle':'inactive','state':'owner_paused'},
            {'handle':'sample','state':'blocked' if failure else 'observed','error_code':code if failure else None,
             'catchup_complete':not failure,'source_authority':'x-v2-official','capture_reused':False,
             'parse_blocked_count':0,'rejected_posts':[]}],
            'x_official_capture_progress_v1':{'handles':{'sample':{'complete':True}},'job_policy':GEN}}
        insert(c,key,'x_discovery','scheduler',j(),'v3','failed' if failure else 'completed',
               'x_official_observation' if failure else 'done',code if failure else None,stamp,record)
        if failure:
            register(journal,key)
            continue
        call=j()
        c.execute("INSERT INTO api_calls VALUES(?,?,'x','done',?)",(call,key,stamp+2))
        params={'since_id':'7' if i<3 else '17',
                'start_time':datetime.fromtimestamp(stamp-7200,timezone.utc).isoformat()}
        c.execute("INSERT INTO source_http_receipts VALUES(?,?,'GET','api.x.com','/2/users/123/tweets',?,'default_tls','raw')",
                  (call,key,encode(params)))
        c.execute("INSERT INTO x_cost_observations VALUES(?,'verified',?,'raw')",(call,version))
        c.execute("INSERT INTO x_cost_events VALUES(?,'full_gross_reservation',?)",(call,encode({'source_files':PIN})))
    return jobs


def count(journal):
    with closing(journal.connect()) as db:
        return (db.execute("SELECT count(*) FROM incidents WHERE closed IS NOT NULL").fetchone()[0],
                db.execute("SELECT count(*) FROM events WHERE name='lighthouse.recovered'").fetchone()[0])


def test_two_distinct_samples_leave_business_intact(case):
    c,jr,status,cycle=case
    translated(case)
    x_case(case)
    before=list(c.iterdump())
    cycle(0);cycle(0)
    assert count(jr)==(0,0)
    cycle(60);cycle(120)
    assert count(jr)==(2,2) and list(c.iterdump())==before
    assert not jr.get_ready()


@pytest.mark.parametrize('sql',[
    "DELETE FROM publications",
    "INSERT INTO publications SELECT * FROM publications",
    "UPDATE publications SET account_id='untrusted'",
    "UPDATE publications SET state='unknown'",
    "UPDATE publications SET external_url='https://untrusted.test/1'",
    "UPDATE jobs SET stage='waiting' WHERE stage='model_receipts_verified'",
    "UPDATE jobs SET result='{}' WHERE job_type='tweet_process'",
    "UPDATE jobs SET source_id=replace(source_id,':parent:',':quote:') WHERE state='completed'",
])
def test_unresolved_translation_remains_open(case,sql):
    c,jr,_,cycle=case
    translated(case)
    c.execute(sql)
    cycle(0);cycle(60)
    assert count(jr)==(0,0)


@pytest.mark.parametrize('sql',[
    "UPDATE pipelines SET paused=1",
    "DELETE FROM source_cursors",
    "DELETE FROM x_cost_control",
    "UPDATE x_cost_events SET record='{}'",
    "UPDATE api_calls SET state='unknown'",
    "UPDATE source_http_receipts SET raw_sha256='different'",
    "UPDATE source_http_receipts SET path='/2/users/555/tweets' WHERE discovery_job_id=?",
    "UPDATE source_http_receipts SET params=replace(params,'7','0') WHERE discovery_job_id=?",
    "UPDATE jobs SET state='processing' WHERE created_at=(SELECT MAX(created_at) FROM jobs)",
    "UPDATE jobs SET result=replace(result,'sample','other') WHERE job_id=?",
    "UPDATE jobs SET result=replace(result,'true','false') WHERE job_id=?",
    "UPDATE jobs SET result='not json' WHERE job_id=?",
])
def test_cursor_gap_or_missing_x_evidence_fails_closed(case,sql):
    c,jr,_,cycle=case
    jobs=x_case(case)
    c.execute(sql,(jobs[2],) if '?' in sql else ())
    cycle(0);cycle(60)
    assert count(jr)==(0,0)


def test_missing_or_stale_health_requires_two_new_samples(case):
    c,jr,status,cycle=case
    translated(case)
    cycle(0)
    status['health']['database']='unavailable'
    cycle(60)
    status['health']['database']='ok'
    cycle(120)
    assert count(jr)==(0,0)
    cycle(180)
    assert count(jr)==(1,1)
