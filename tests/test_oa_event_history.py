"""Shanghai event history must never provide a live observation or recovery."""
import asyncio
from copy import deepcopy
import json

import pytest

from scripts.ops.oa_health import CLEANUP_PHASES, summarize
from services.hub import maintenance_supervisor as sup, observer_mcp_v1 as mcp
from test_maintenance_supervisor import evidence, journal
from test_oa_monitor_observer import T, event, observed, read, sample
from test_observer_mcp_v1 import SECRET, snapshot, write_snapshot


def delivery(tag='cleanup_failed', pair=('ok','failed')):
    cleanup = dict(event(tag,T-100), retention=pair[0], objects=pair[1])
    return dict(sample(events=[event('cycle',T-280), cleanup]), transport='oa-event-v1')


def test_legacy_and_event_live_checks_have_identical_alerts(monkeypatch,tmp_path):
    doc = delivery()
    raw = observed(monkeypatch,doc)
    del doc['transport']
    original = observed(monkeypatch,doc)
    assert raw['checks']==original['checks']
    assert all(set(item)=={'state','failed_slots','sampled_at','last_observed_at','last_failure_at'}
               for item in raw['checks'].values())
    view, issues = read(tmp_path,raw)
    old, old_issues = read(tmp_path,original)
    assert view.pop('history')==raw['history']
    assert view==old and issues==old_issues and [i['code'] for i in issues]==['OA_RETENTION_FAILED']
    for transport in (None, SECRET, 'oa-event-v2'):
        doc['transport']=transport
        assert observed(monkeypatch,doc,T+901)=={'availability':'stale','as_of':T}


@pytest.mark.parametrize('tag,pair', [(tag,pair) for tag, pairs in CLEANUP_PHASES.items() for pair in sorted(pairs)])
def test_history_after_sample_expiry_retains_only_original_evidence(monkeypatch,tmp_path,tag,pair):
    doc = delivery(tag,pair)
    doc['private']=SECRET
    doc['checks']['cleanup'].update(next_expected_at=SECRET, context=SECRET)
    current = observed(monkeypatch,doc,T+900)
    expired = observed(monkeypatch,doc,T+901)
    assert current['availability']=='current' and expired['availability']=='stale'
    assert 'checks' not in expired and SECRET not in json.dumps(expired)
    history = expired['history']
    assert current['history']==history and history['clock']==T and history['transport']=='oa-event-v1'
    assert history['subtitle']==dict(sampled_at=T,last_observed_at=T-280,last_failure_at=None,
                                     period_seconds=14400,next_expected_at=T+14400-290)
    cleanup = history['cleanup']
    assert cleanup['last_pass']==dict(at=T-100,retention=pair[0],objects=pair[1])
    assert cleanup['period_seconds']==43200 and cleanup['next_expected_at']==T+43200-240
    assert 'status' not in history and 'current_failure' not in cleanup
    for raw, generated, now in ((current,T+900,T+901),(expired,T+86400,T+86400)):
        view, issues = read(tmp_path,raw,generated,now)
        assert not issues and view['status']=='unknown' and view['availability']=='stale'
        assert view['history']==history and 'checks' not in view


def test_independent_expired_lane_keeps_its_clock(monkeypatch,tmp_path):
    raw = summarize([{'clock':T,'cycles':[T-280]},
                     {'clock':T-920,'records':[event('cleanup_failed',T-950)]}], now=T)
    view, issues = read(tmp_path,observed(monkeypatch,dict(raw,transport='oa-event-v1')))
    assert view['checks']['cleanup']['state']=='sample_stale' and not issues
    assert view['history']['clock']==T and view['history']['cleanup']['sampled_at']==T-920
    assert view['history']['cleanup']['last_failure_at']==T-950
    assert view['history']['cleanup']['next_expected_at']==T-240


@pytest.mark.parametrize('change', [
    {'at':True}, {'at':T+1}, {'at':T-101}, {'retention':SECRET}, {'retention':'failed'},
    {'objects':'verified'}, {'objects':[SECRET]}, {'raw':SECRET},
])
def test_bad_phase_or_time_is_excluded_at_both_boundaries(monkeypatch,tmp_path,change):
    doc = delivery()
    raw = observed(monkeypatch,doc)
    doc['checks']['cleanup']['last_pass'].update(change)
    collected = observed(monkeypatch,doc)
    assert 'cleanup' not in collected['history'] and SECRET not in json.dumps(collected)
    raw['history']['cleanup']['last_pass'].update(change)
    view, issues = read(tmp_path,raw)
    assert 'cleanup' not in view['history'] and 'subtitle' in view['history']
    assert SECRET not in json.dumps(view) and [i['code'] for i in issues]==['OA_RETENTION_FAILED']


def test_malformed_optional_history_cannot_hide_live_incidents(monkeypatch,tmp_path):
    raw = observed(monkeypatch,delivery())
    for invalid in (SECRET, None, dict(raw['history'],clock=T+1), dict(raw['history'],transport=SECRET)):
        view, issues = read(tmp_path,dict(raw,history=invalid))
        assert 'history' not in view and len(issues)==1 and SECRET not in str(view)
        assert 'history' not in mcp.oa_view(dict(raw,history=invalid),T,T)
    bad = deepcopy(raw)
    bad['history']['subtitle']['sampled_at']=T-300
    bad['history']['cleanup']['next_expected_at']=T+1
    view, issues = read(tmp_path,bad)
    assert 'history' not in view and len(issues)==1


@pytest.mark.parametrize('change',[{'state':SECRET}, {'period_seconds':1}, {'sampled_at':True},
                                    {'last_observed_at':T+1}, {'failed_slots':False}])
def test_stale_malformed_lane_does_not_affect_other_history(monkeypatch,change):
    doc = delivery()
    doc['checks']['subtitle'].update(change)
    raw = observed(monkeypatch,doc,T+901)
    assert raw['availability']=='stale' and 'checks' not in raw
    assert set(raw['history'])=={'transport','clock','cleanup'} and SECRET not in json.dumps(raw)


def test_expired_newer_success_cannot_recover_or_open_another_incident(journal,monkeypatch):
    past = observed(monkeypatch,delivery())
    other = dict(sample(T+60,events=[event('cleanup_succeeded',T+30),event('cycle_failed',T+40)]),
                 transport='oa-event-v1')
    for now in (T,T+1000,T+1060):
        raw, facts = evidence(now)
        raw['oa_health'] = past if now==T else observed(monkeypatch,other,now)
        if now>T:
            assert raw['oa_health']['history']['cleanup']['last_observed_at']==T+30
        alerts, scope = sup.derive(raw, now, facts)
        journal.reconcile(alerts, scope, now, sample_at=now)
        body = journal.public(now)
        assert len(body['incidents'])==1
        assert [(e['name'],e['code']) for e in body['events']]==[('lighthouse.incident','OA_RETENTION_FAILED')]


def test_both_read_tools_report_expired_history_separately(tmp_path,monkeypatch):
    data = dict(snapshot(T+1900),oa_health=observed(monkeypatch,delivery(),T+1900))
    path = write_snapshot(tmp_path/'view.json',data)
    reader = mcp.SnapshotReader(path,clock=lambda:T+1900)
    monkeypatch.setattr(mcp,'SnapshotReader',lambda p:reader)
    server = mcp.create_server(path)
    async def query():
        for name in ('get_system_status','list_failures'):
            value = await server.call_tool(name,{})
            result = value[1] if isinstance(value,tuple) else json.loads(value[0].text)
            assert result['oa_health']['availability']=='stale' and result['oa_health']['status']=='unknown'
            assert result['oa_health']['history']==data['oa_health']['history']
            assert not any(i['scope']=='oa_health' for i in result['incidents'])
    asyncio.run(query())
