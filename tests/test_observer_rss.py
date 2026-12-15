"""Offline RSS mode, typed MCP projection, stale evidence and duplicate guards."""
import json
import time

import pytest

from services.hub import observer_mcp_v1 as reader, observer_snapshot_v1 as collector
from test_observer_snapshot_v1 import owned, collect, add_job, bind_translation, NOW

CHANNEL='UC'+'x'*22
SOURCE='ownedABC123'


def enable(owned, monkeypatch):
    path=owned['root']/'rss-monitor.json'
    path.write_text(json.dumps({'version':'observer-rss-v1','channel_id':CHANNEL,'interval_seconds':1800}))
    monkeypatch.setattr(collector,'RSS_POLICY',path)
    original=collector.read_json
    def local_read(path, maximum, **kw):
        return original(path,maximum)
    monkeypatch.setattr(collector,'read_json',local_read)
    db=owned['db']
    db.executescript("""
        CREATE TABLE replay_rss_candidates_v1(video_id TEXT PRIMARY KEY,entry TEXT,state TEXT,error_code TEXT,next_check REAL);
        CREATE TABLE source_polls(source_key TEXT PRIMARY KEY,checked_at REAL,last_success_at REAL,error_code TEXT,next_check_at REAL);
        CREATE TABLE schedules(name TEXT PRIMARY KEY,next_due REAL);
        CREATE TABLE events(seq INTEGER PRIMARY KEY,name TEXT,occurred_at REAL,data TEXT);
        CREATE TABLE youtube_acquisition_access(singleton INTEGER PRIMARY KEY,paused INTEGER,error_code TEXT,not_before REAL);
        INSERT INTO youtube_acquisition_access VALUES(1,0,NULL,0);
    """)
    db.execute('INSERT INTO source_polls VALUES(?,?,?,?,?)',('youtube-feed:'+CHANNEL,NOW-15,NOW-15,None,0))
    db.execute("INSERT INTO schedules VALUES('youtube_feed',?)",(NOW+300,))
    return db


@pytest.mark.parametrize('suffix,disposition',[('PENDING','scheduled_recheck'),('RUNNING','observe')])
def test_anonymous_recheck_is_waiting_not_an_operator_hold(owned,monkeypatch,suffix,disposition):
    db=enable(owned,monkeypatch)
    code='YOUTUBE_RSS_ANONYMOUS_RECHECK_'+suffix
    db.execute('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',(SOURCE,'{}','retry',code,NOW+60))
    raw=collect(owned)
    assert raw['youtube_rss']['held_count']==0
    item=next(i for i in reader.current_incidents(raw) if i['scope']=='rss_candidate')
    assert (item['code'],item['disposition'],item['severity'])==(code,disposition,'waiting')
    assert item['next_check_at']==NOW+60 and '匿名复查' in item['summary']


def test_per_item_hold_does_not_describe_a_global_stop(owned,monkeypatch):
    db=enable(owned,monkeypatch)
    db.execute('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',
               (SOURCE,'{}','held','YOUTUBE_RSS_ITEM_PRIVATE',NOW))
    raw=collect(owned)
    issues=reader.current_incidents(raw)
    item=next(i for i in issues if i['scope']=='rss_candidate')
    assert '私密' in item['summary'] and '只挂起当前视频' in item['summary']
    assert not any(i['scope']=='acquisition' for i in issues)


def test_tick_is_not_a_success_receipt_and_held_time_is_not_due_time(owned,monkeypatch):
    db=enable(owned,monkeypatch)
    db.execute("UPDATE source_polls SET checked_at=?,last_success_at=?,error_code='YOUTUBE_FEED_SERVER_ERROR',next_check_at=?",
               (NOW-3600,NOW-6000,NOW+7200))
    db.execute('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',(SOURCE,'secret-value-never-export','held','YOUTUBE_RSS_EVIDENCE_INVALID',NOW+15))
    db.execute("INSERT INTO events VALUES(1,'review.required',?,?)",(NOW-720,json.dumps({'source_id':SOURCE,'code':'YOUTUBE_RSS_EVIDENCE_INVALID'})))
    add_job(owned,'youtube_feed',platform='scheduler',queue='system',status='completed')
    retired=add_job(owned,'youtube_discovery',platform='scheduler',queue='system')
    raw=collect(owned)
    assert any(j['job_id']==retired and j['is_historical'] for j in raw['jobs'])
    assert not raw['failures'] and 'secret-value-never-export' not in json.dumps(raw)
    rss=raw['youtube_rss']
    assert rss['status']=='deferred' and rss['last_success_at']==NOW-6000 and rss['held_count']==1
    assert rss['next_check_at']==NOW+7200 and rss['next_tick_at']==NOW+300
    item,=rss['items']
    assert item['last_evidence_at']==NOW-720 and item['next_check_at'] is None
    issues=reader.current_incidents(reader.Snapshot.model_validate(raw).model_dump())
    assert len([i for i in issues if i['scope']=='rss_candidate' and i['severity']=='blocked'])==1
    assert any(i['scope']=='youtube_rss' and i['last_success_at']==NOW-6000 for i in issues)


def test_candidate_bounds_and_normal_wait(owned,monkeypatch):
    db=enable(owned,monkeypatch)
    rows=[(f'ownedABC{n:03d}','never-publish','waiting_for_end',None,NOW+60) for n in range(100)]
    db.executemany('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',rows)
    db.execute('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',(SOURCE,'never-publish','held','YOUTUBE_NATURAL_POST_LIVE_NOT_READY',NOW-1))
    job=add_job(owned,'rss_track_check_v2',source=SOURCE+':public',platform='maintenance',status='awaiting_review')
    db.execute("UPDATE jobs SET error_code='YOUTUBE_NATURAL_POST_LIVE_NOT_READY' WHERE job_id=?",(job,))
    raw=collect(owned);rss=raw['youtube_rss']
    assert rss['status']=='fresh' and rss['waiting_count']==100 and rss['held_count']==1 and rss['items_truncated']
    assert len(rss['items'])==32 and rss['items'][0]['job_id']==job and rss['items'][0]['last_evidence_at']==NOW-1
    issues=reader.current_incidents(reader.Snapshot.model_validate(raw).model_dump())
    assert len([i for i in issues if i['scope']=='rss_candidate'])==1
    assert 'never-publish' not in json.dumps(issues)
    db.execute("UPDATE replay_rss_candidates_v1 SET state='waiting_for_processing' WHERE video_id=?",(SOURCE,))
    db.execute("UPDATE replay_rss_candidates_v1 SET state='ended' WHERE video_id<>?",(SOURCE,))
    incidents=reader.current_incidents(collect(owned))
    assert any(i['scope']=='rss_candidate' and i['severity']=='waiting' for i in incidents)
    db.execute("UPDATE replay_rss_candidates_v1 SET state='ended'")
    assert not any(i['scope']=='rss_candidate' for i in reader.current_incidents(collect(owned)))


def test_snapshot_stale_and_explicit_pause(owned,monkeypatch,tmp_path):
    db=enable(owned,monkeypatch)
    db.execute("UPDATE youtube_acquisition_access SET paused=1,error_code='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'")
    db.execute("UPDATE source_polls SET last_success_at=?",(NOW-99999,))
    raw=collect(owned)
    assert raw['youtube_rss']['status']=='paused'
    assert not [i for i in reader.current_incidents(raw) if i['scope']=='youtube_rss']
    db.execute('UPDATE youtube_acquisition_access SET paused=0,error_code=NULL')
    raw=collect(owned)
    assert raw['youtube_rss']['status']=='stale'
    raw['youtube_rss']['credentials']='secret-value-never-export'
    path=tmp_path/'status.json';path.write_text(json.dumps(raw))
    assert reader.SnapshotReader(path,clock=lambda:NOW+121).load()[1] is None
    value=reader.SnapshotReader(path,clock=lambda:NOW).load()[1]
    assert 'secret-value-never-export' not in json.dumps(value)


def test_root_failure_and_v8_resolution_require_proof(owned):
    parent,base,corrected=bind_translation(owned)
    db=owned['db']
    db.execute("UPDATE jobs SET source_id=? WHERE job_id=?",(parent+':post:v8',base))
    db.execute("UPDATE jobs SET source_id=? WHERE job_id=?",(parent+':post:v8:revision-1',corrected))
    db.execute("UPDATE jobs SET policy_version='machine-tweet-v4-api-relations:source-4',result=? WHERE job_id=?",
               (json.dumps({'machine_model_resolution':{'post':{'selected_model_job_id':corrected}}}),parent))
    raw=collect(owned)
    assert not raw['failures']
    db.execute("UPDATE jobs SET state='failed' WHERE job_id=?",(parent,))
    assert {j['job_id'] for j in collect(owned)['failures']}=={parent,base}
    db.execute("UPDATE jobs SET state='completed' WHERE job_id=?",(parent,))
    db.execute("UPDATE publications SET state='unknown'")
    assert {j['job_id'] for j in collect(owned)['failures']}=={base}


def test_bad_candidate_evidence_does_not_expose_payloads(owned,monkeypatch):
    db=enable(owned,monkeypatch)
    db.execute('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',('unsafe?token=bad','secretvalue','held','Token=secret',NOW))
    db.execute('INSERT INTO replay_rss_candidates_v1 VALUES(?,?,?,?,?)',(SOURCE,'secretvalue','held','Token=secret',NOW))
    raw=collect(owned)
    rss=raw['youtube_rss']
    assert rss['items_truncated'] and rss['items'][0]['error_code'] is None
    assert 'secret' not in json.dumps(rss)
    db.execute('DROP TABLE replay_rss_candidates_v1')
    assert not collect(owned)['youtube_rss']['counts_available']


def test_rotating_evidence_uses_file_read_time_and_keeps_wal_start(owned,monkeypatch):
    clock=[NOW]
    def evidence(path,*args,**kwargs):
        if path.name=='host-status.json':
            clock[0]=NOW+18
            return {'checked_at':NOW+12,'containers':[]}
        if path.name=='backup.json':
            clock[0]=NOW+22
            return {'latest_verified':{'updated_at':NOW+20}}
        raise OSError()
    monkeypatch.setattr(collector.time,'time',lambda:clock[0])
    monkeypatch.setattr(collector,'read_json',evidence)
    backup=owned['root']/'backup.json'
    result=collector.collect_snapshot(owned['root'],owned['database'],backup=backup)
    assert result['containers']['available'] and result['generated_at']==NOW
    assert result['backup']['last_verified_age_seconds']==2
    assert collector.container_status(backup.parent/'host-status.json',NOW+193)['reason']=='stale_snapshot'
    frozen=collect(owned,backup=backup)
    assert frozen['containers']['reason']=='stale_snapshot'
    assert frozen['backup']['status']=='unknown'


@pytest.mark.parametrize('collision',['wrong_source','ambiguous'])
def test_mismatch_or_multiple_revisions_do_not_hide_failure(owned,collision):
    parent,base,revision=bind_translation(owned)
    db=owned['db']
    if collision=='wrong_source':
        db.execute("UPDATE jobs SET source_platform='other' WHERE job_id=?",(revision,))
    else:
        import uuid
        row=db.execute('SELECT * FROM jobs WHERE job_id=?',(revision,)).fetchone()
        db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(str(uuid.uuid4()),*row[1:]))
    assert base in {item['job_id'] for item in collect(owned)['failures']}
