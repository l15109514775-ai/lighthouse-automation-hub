"""Regression cases for what dot can establish from one read-only snapshot."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from services.hub import observer_mcp_v1 as mcp_reader
from services.hub import observer_snapshot_v1 as collector
from test_observer_snapshot_v1 import NOW, SOURCE, add_job, collect, owned
from test_observer_mcp_v1 import data, snapshot, write_snapshot


def incidents(raw, scope):
    public = mcp_reader.Snapshot.model_validate(raw).model_dump()
    return [item for item in mcp_reader.current_incidents(public) if item['scope'] == scope]


def disk_wait(case):
    db = case['db']
    db.execute("""CREATE TABLE replay_fifo_capacity_v4(candidate_id TEXT, state TEXT, required_free_bytes INTEGER,
        next_check REAL, deadline REAL, polls INTEGER)""")
    db.execute('INSERT INTO replay_fifo_capacity_v4 VALUES(?,?,?,?,?,?)',
               (case['candidate'], 'waiting_resource', 50_505_790_364, NOW+100, NOW+3600, 3))
    db.execute("UPDATE replay_fifo_v4 SET state='waiting_resource', reason='INSUFFICIENT_PEAK_DISK', download_job_id=NULL")


def test_pre_dispatch_space_wait_reaches_real_stdio_even_with_zero_failed_jobs(owned, tmp_path):
    disk_wait(owned)
    raw = collect(owned)
    raw['system']['disk_free_bytes'] = 34_794_033_152
    raw['generated_at'] = time.time()
    path = write_snapshot(tmp_path/'live.json', raw)

    async def exercise():
        params = StdioServerParameters(command=sys.executable, args=['-B', '-m', 'services.hub.observer_mcp_v1'],
            env={**os.environ, 'HUB_OBSERVER_SNAPSHOT': str(path), 'PYTHONPATH': str(Path(__file__).resolve().parents[1])})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                failed = data(await session.call_tool('list_failures', {}))
                assert failed['availability'] == 'current' and failed['matching_in_snapshot'] == 0
                assert failed['failures'] == [] and failed['incident_scope'] == 'current_bounded_snapshot'
                wait, = [i for i in failed['incidents'] if i['scope'] == 'replay']
                assert wait['shortfall_bytes'] == 15_711_757_212 and wait['available_bytes'] == 34_794_033_152
                assert wait['required_free_bytes'] == 50_505_790_364 and wait['checks'] == 3
                assert wait['next_check_at'] == NOW+100 and wait['deadline_at'] == NOW+3600
                assert (wait['category'], wait['disposition']) == ('disk', 'scheduled_recheck')
                details = data(await session.call_tool('get_job_details', {'job_id': owned['planner']}))
                assert details['incidents'] == [wait]
                daily = data(await session.call_tool('get_daily_report', {}))
                assert daily['current_incident_count'] == failed['incident_count']
                view = data(await session.call_tool('list_failures', {'limit': 1}))
                assert len(view['incidents']) == 1 and view['incidents_truncated'] == (failed['incident_count'] > 1)
                raw['generated_at'] -= 300
                write_snapshot(path, raw)
                stale = data(await session.call_tool('list_failures', {}))
                assert stale['availability'] == 'stale' and 'incidents' not in stale
    asyncio.run(exercise())


def test_capacity_recovered_timeout_and_stale_wait_rows(owned):
    disk_wait(owned)
    raw = collect(owned)
    raw['system']['disk_free_bytes'] = 60_483_670_016
    wait, = incidents(raw, 'replay')
    assert wait['shortfall_bytes'] == 0 and wait['disposition'] == 'scheduled_recheck'
    db = owned['db']
    db.execute("UPDATE replay_fifo_capacity_v4 SET state='hold'")
    db.execute("UPDATE replay_fifo_v4 SET state='hold', reason='CAPACITY_WAIT_TIMEOUT'")
    wait, = incidents(collect(owned), 'replay')
    assert wait['disposition'] == 'operator_review' and 'next_check_at' not in wait
    db.execute("UPDATE replay_fifo_v4 SET reason='REPLAY_PART_CHILD_REQUIRES_RECONCILIATION'")
    wait, = incidents(collect(owned), 'replay')
    assert wait['category'] == 'publish_result' and 'required_free_bytes' not in wait
    db.execute("UPDATE replay_fifo_v4 SET state='download_queued', reason=NULL")
    assert not incidents(collect(owned), 'replay')


@pytest.mark.parametrize('reason', ['YOUTUBE_NATURAL_POST_LIVE_NOT_READY', 'YOUTUBE_NATURAL_EXACT_SIZE_NOT_READY'])
def test_readiness_is_a_coordinator_recheck_not_another_download_attempt(owned, reason):
    db = owned['db']
    db.execute("""CREATE TABLE youtube_readiness_waits_v4(parent_job_id TEXT, state TEXT, next_check REAL,
        deadline REAL, observations INTEGER, active_child_id TEXT, record TEXT)""")
    db.execute("ALTER TABLE jobs ADD COLUMN next_run REAL")
    db.execute("""UPDATE jobs SET state='retry_scheduled',stage='waiting_readiness_v4',
        error_code='WAITING_YOUTUBE_READINESS',next_run=? WHERE job_id=?""",(NOW+3660,owned['planner']))
    db.execute("UPDATE replay_fifo_v4 SET state='waiting_readiness',reason=NULL,download_job_id=NULL")
    db.execute('INSERT INTO youtube_readiness_waits_v4 VALUES(?,?,?,?,?,?,?)',
               (owned['planner'],'waiting_readiness',NOW+90,NOW+3600,2,None,json.dumps({'reason':reason})))
    raw = collect(owned)
    wait, = incidents(raw, 'replay')
    assert wait['code'] == reason and wait['next_check_at'] == NOW+90 and wait['category'] == 'readiness'
    assert not incidents(raw, 'job')
    assert 'retry_at' not in next(j for j in raw['jobs'] if j['job_id'] == owned['planner'])


@pytest.mark.parametrize('target,age,signals,category', [
    (SOURCE, 11, ['login', 'challenge'], 'challenge'), (SOURCE, 11, ['login'], 'auth'),
    ('wrongVid001', 11, ['challenge'], 'access'), (SOURCE, 600, ['challenge'], 'access'),
    (SOURCE, 11, [], 'access')])
def test_403_and_manual_acquisition_gate_never_invent_a_challenge(owned, target, age, signals, category):
    db = owned['db']
    code = 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'
    db.execute('CREATE TABLE youtube_acquisition_access(singleton INTEGER,paused INTEGER,error_code TEXT,not_before REAL)')
    db.execute('INSERT INTO youtube_acquisition_access VALUES(1,1,?,?)', (code,NOW+300))
    db.execute("UPDATE jobs SET state='awaiting_review',error_code=? WHERE job_id=?", (code,owned['current']))
    path = owned['progress_file'].with_name('download-result.json')
    path.write_text(json.dumps({'error_code':code,'access_diagnostic':{'version':'youtube-access-diagnostic-v1',
        'target_video_id':target,'returned_video_id':SOURCE,'restriction_categories':signals,
        'irrelevant':'secret-url-must-be-absent'}}), encoding='utf-8')
    os.utime(path, (NOW-age, NOW-age))
    raw = collect(owned)
    job, = incidents(raw, 'job')
    gate, = incidents(raw, 'acquisition')
    assert job['category'] == category and ('platform_evidence' in job) == (category != 'access')
    assert gate['disposition'] == 'manual_resume' and gate['not_before'] == NOW+300
    assert gate['category'] == 'access' and 'secret-url-must-be-absent' not in json.dumps(raw)


@pytest.mark.parametrize('code,state,category,disposition', [
    ('NETWORK_TIMEOUT','publish_unknown','publish_result','reconcile_publication'),
    ('REPLAY_BROWSER_EXISTING_DRAFT_LOOKUP_REQUIRED','awaiting_review','draft','reconcile_publication'),
    ('REPLAY_BROWSER_METADATA_PREPARATION_FAILED','awaiting_review','metadata','operator_review'),
    ('REPLAY_PART_SELECTED_TASK_CHANGED','awaiting_review','draft','reconcile_publication'),
    ('BILIBILI_CONTENT_REJECTED','failed','moderation','operator_review'),
    ('API_RATE_LIMITED','retry_scheduled','rate_limit','scheduled_retry'),
    ('API_BUDGET_EXCEEDED','failed','budget','operator_review'),
    ('YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED','awaiting_review','identity','operator_review'),
    ('SOURCE_SHA256_MISMATCH','failed','integrity','operator_review'),
    ('TRANSLATION_QA_FAILED','awaiting_review','translation','operator_review'),
    ('FUTURE_CODE_77','failed','unknown','operator_review')])
def test_known_and_new_job_errors_preserve_evidence(code, state, category, disposition):
    raw = snapshot(NOW)
    raw['jobs'][0].update(state=state, error_code=code, retry_at=NOW+40 if state=='retry_scheduled' else None)
    issue, = incidents(raw, 'job')
    assert (issue['code'],issue['category'],issue['disposition']) == (code,category,disposition)
    assert ('retry_at' in issue) == (state=='retry_scheduled')


def test_only_current_service_and_backup_problems_appear(owned, tmp_path, monkeypatch):
    sample = snapshot(NOW)['containers']['items'][0]
    long_lived = {**sample,'name':'lighthouse-hub-replay-acquisition-worker-1'}
    ephemeral = {**sample,'name':'lighthouse-p1-cover-resume','state':'exited','health':'unhealthy'}
    broken = {**sample,'name':'lighthouse-hub-api-1','health':'unhealthy'}
    monkeypatch.setattr(collector,'container_status',lambda *_: {'available':True,'checked_at':NOW,'reason':None,
                                                                 'items':[long_lived,ephemeral,broken]})
    backup = tmp_path/'backup.json'
    def set_backup(at,code):
        write_snapshot(backup,{'latest_verified':{'updated_at':NOW-40},'last_error':{'updated_at':at,'error_code':code}})
        return collect(owned,backup=backup)
    raw = set_backup(NOW-60,'CLOUDBASE_BACKUP_OPERATION_INTERRUPTED')
    assert not incidents(raw,'backup')
    assert [i['container'] for i in incidents(raw,'container')] == [broken['name']]
    assert {i['service'] for i in incidents(raw,'service')} == {'worker:replay-acquisition','worker:replay-acquisition-producer'}
    for code,category in [('CLOUDBASE_BACKUP_OPERATION_INTERRUPTED','interrupted'),
                          ('CLOUDBASE_BACKUP_ARCHIVE_SIZE_LIMIT','archive_limit'),
                          ('CLOUDBASE_BACKUP_ANONYMOUS_READ_NOT_DENIED','privacy')]:
        failed, = incidents(set_backup(NOW-20,code),'backup')
        assert failed['category'] == category and failed['last_verified_at'] == NOW-40
    owned['db'].execute('CREATE TABLE replay_fifo_capacity_v4(candidate_id TEXT)')
    assert any(i.get('evidence_table') == 'replay_fifo_capacity_v4' for i in incidents(collect(owned),'monitor'))


def test_manual_cleanup_requires_both_bound_receipts_and_observed_local_file(owned):
    db = owned['db']
    source,parent = owned['current'],owned['planner']
    bvid = 'BV1Test00001'
    path = owned['progress_file'].with_name('original.mp4')
    path.write_bytes(b'abcd')
    asset = {'file':str(path),'bytes':4,'sha256':'1'*64}
    marker = {**asset,'deleted':True,'download_job_id':source,'group_id':parent,'bvid':bvid}
    def set_results(source_marker, parent_marker):
        db.execute("UPDATE jobs SET state='completed',result=? WHERE job_id=?",
                   (json.dumps({'youtube_download_v4':{'source_asset':asset},'owner_confirmed_local_cleanup':source_marker}),source))
        db.execute("UPDATE jobs SET state='completed',result=? WHERE job_id=?",
                   (json.dumps({'owner_confirmed_local_cleanup':parent_marker}),parent))
    db.execute("UPDATE replay_fifo_v4 SET state='completed',publication_job_id=?",(parent,))
    db.execute('INSERT INTO publications(job_id,platform,state,external_id,external_url) VALUES(?,?,?,?,?)',
               (parent,'bilibili','completed',bvid,'https://www.bilibili.com/video/'+bvid))
    set_results(None,None)
    raw = collect(owned)
    assert raw['replays'][0]['local_original'] == {'state':'original_present_without_completion_receipt','bytes':4}
    assert len(incidents(raw,'retention')) == 1
    set_results(marker,marker)
    assert collect(owned)['replays'][0]['local_original']['state'] == 'recorded_but_present'
    path.unlink()
    raw = collect(owned)
    assert raw['replays'][0]['local_original'] == {'state':'manual_cleanup_confirmed','bytes':4,'bvid':bvid}
    assert not incidents(raw,'retention') and '1'*64 not in json.dumps(raw)
    set_results(marker,{**marker,'bytes':5})
    assert collect(owned)['replays'][0]['local_original'] is None


def test_old_periodic_error_is_reachable_beyond_recent_window_and_ties_are_deterministic(owned):
    candidates = [add_job(owned,'x_discovery',platform='scheduler',queue='tweet',created_at=NOW-500)
                  for _ in range(2)]
    writer = owned['db']
    writer.execute("UPDATE jobs SET policy_version='machine-tweet-v4-api-relations' WHERE job_type='x_discovery'")
    for i in range(120):
        add_job(owned,'maintenance',platform='scheduler',queue='system',status='completed',created_at=NOW-200+i)
    raw = collect(owned)
    assert [job['job_id'] for job in raw['failures']] == [max(candidates)]
    assert [item['job_id'] for item in incidents(raw,'job')] == [max(candidates)]
