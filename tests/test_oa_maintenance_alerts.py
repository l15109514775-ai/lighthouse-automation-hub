"""Raw observer signals through the existing host journal and a mock event transport."""
import json

import pytest

from scripts.ops.oa_health import summarize
from services.hub import maintenance_supervisor as sup, ops_events, ops_gateway
from test_maintenance_supervisor import evidence, journal, NOW, platform
from test_oa_monitor_observer import event, observed, sample
from test_oa_tokyo_observer import signal, T, MIDNIGHT
from test_ops_events import case, NAME, RESOLVED, SECRET, prohibit_external_requests, request, signed


def poll(journal, now, **sections):
    raw, facts = evidence(now)
    raw.update(sections)
    alerts, scope = sup.derive(raw, now, facts)
    assert all(a.action=='notify_only' and a.queue=='system' for a in alerts)
    journal.reconcile(alerts, scope, now, sample_at=raw['generated_at'])
    assert not journal.get_ready()
    return journal.public(now)


def shanghai(monkeypatch, at, *events):
    return observed(monkeypatch, sample(at, events=list(events)), at)


def test_host_senses_raw_worker_signal_without_authorizing_repair(platform, journal):
    platform.mutate("UPDATE heartbeats SET at=?", (NOW,))
    for delta in (0,60,120):
        now = NOW+delta
        raw, _ = evidence(now)
        raw['oa_tokyo'] = {'dynamic':signal('dynamic','auth_failed','AUTH',int(NOW))}
        platform.host.OBSERVER.write_text(json.dumps(raw))
        alerts, scope = platform.adapter.sense(now)
        assert platform.adapter.sample_at==now and len(alerts)==1
        assert not platform.adapter.allowed(alerts[0])
        journal.reconcile(alerts, scope, now, sample_at=platform.adapter.sample_at)
    assert not journal.get_ready() and not platform.commands
    assert [v['code'] for v in journal.public(now)['events']]==['OA_TOKYO_DYNAMIC_AUTH_FAILED']


@pytest.mark.parametrize('service,expected', [
    ('active','OA_POLL_OVERDUE'), ('inactive','OA_POLL_INACTIVE'),
])
def test_recent_service_and_overdue_observations(monkeypatch, journal, service, expected):
    summary = summarize([{'clock':T, 'cycles':[T-14400], 'service':'ActiveState='+service}], now=T)
    sh = observed(monkeypatch, summary, T)
    assert not poll(journal, T, oa_health=dict(sh, as_of=T-901))['events']
    body = poll(journal, T+60, oa_health=sh)
    assert [v['code'] for v in body['events']]==[expected] and expected in ops_events.DEFAULT_CODES


def test_journal_unavailable_blocks_only_subtitle_recovery(monkeypatch, journal):
    sh = shanghai(monkeypatch, T, event('cycle_failed',T), event('cleanup_failed',T))
    poll(journal, T, oa_health=sh)
    report = sample(T+50, events=[event('cycle',T+40), event('cleanup_succeeded',T+45)])
    report['code']='OA_JOURNAL_UNAVAILABLE'
    sh = observed(monkeypatch, report, T+50)
    for delta in (60,120):
        body = poll(journal, T+delta, oa_health=sh)
    assert [v['code'] for v in body['incidents']]==['OA_SUBTITLE_FAILED']
    assert [v['code'] for v in body['events'] if v['name']==RESOLVED]==['OA_RETENTION_FAILED']


def test_oa_signal_cannot_be_promoted_to_any_control_action(journal):
    for action in sup.CONTROL:
        forged = sup.Signal('oa:draft','OA_TOKYO_DRAFT_FAILED','system','draft',action)
        with pytest.raises(ValueError, match='BAD_SIGNAL'):
            journal.reconcile([forged],set(),T,sample_at=T)
    assert not journal.public(T)['events']


def test_five_channels_remain_separate_and_cannot_request_actions(journal, monkeypatch):
    sh = shanghai(monkeypatch, T, event('cycle_failed', T-300), event('cleanup_failed', T-30))
    tokyo = {'draft':signal(), 'dynamic':signal('dynamic','auth_failed','AUTH'),
             'review':signal('review','unresolved','RECEIPT')}
    for delta in (0, 60, 120):
        body = poll(journal, T+delta, oa_health=sh, oa_tokyo=tokyo)
        assert len(body['incidents'])==len(body['events'])==5
        assert all(i['state']=='escalated' and not i['requestable'] for i in body['incidents'])
    codes = {i['code']:i['incident_id'] for i in body['incidents']}
    assert set(codes)=={'OA_SUBTITLE_FAILED','OA_RETENTION_FAILED','OA_TOKYO_DRAFT_FAILED',
                        'OA_TOKYO_DYNAMIC_AUTH_FAILED','OA_TOKYO_REVIEW_UNRESOLVED'}
    assert all(not journal.request(i,T+120,T+120) for i in codes.values())
    sh = shanghai(monkeypatch, T+180, event('cleanup_succeeded', T+170))
    tokyo = {'draft':signal('draft','succeeded','NONE',T+160)}
    for delta in (180,240):
        body = poll(journal, T+delta, oa_health=sh, oa_tokyo=tokyo)
    closed = {i['incident_id'] for i in body['events'] if i['name']==RESOLVED}
    assert closed=={codes['OA_RETENTION_FAILED'],codes['OA_TOKYO_DRAFT_FAILED']}
    assert len(body['incidents'])==3


def test_old_success_unknown_and_read_errors_never_close_alarms(journal, monkeypatch):
    sh = shanghai(monkeypatch, T, event('cycle_failed',T), event('cleanup_failed',T))
    initial = poll(journal, T, oa_health=sh, oa_tokyo={'draft':signal()})
    journal = sup.Journal(journal.path)
    for delta in (60,120):
        sh = shanghai(monkeypatch, T+delta, event('cycle',T-30), event('cleanup_succeeded',T-40))
        old = signal('draft','succeeded','NONE',T-20)
        poll(journal, T+delta, oa_health=sh, oa_tokyo={'draft':old})
    for delta in (180,240):
        poll(journal, T+delta, oa_health={'availability':'unavailable'})
    for delta in (300,360):
        sh = shanghai(monkeypatch, T+delta, event('cycle',T+280), event('cleanup_succeeded',T+280))
        for item in sh['checks'].values():
            item['state']='unverified'
        poll(journal, T+delta, oa_health=sh, oa_tokyo={'draft':signal(state='running',code='NONE',at=T+290)})
    for delta in (0,60):
        body = poll(journal, MIDNIGHT+delta, oa_health=sh, oa_tokyo={'draft':signal('draft','succeeded','NONE',T+500)})
    assert body['events']==initial['events'] and len(body['incidents'])==3


def test_new_failure_then_missing_sample_resets_pending_recovery(journal):
    poll(journal, T, oa_tokyo={'draft':signal()})
    ok = signal('draft','succeeded','NONE',T+30)
    poll(journal, T+60, oa_tokyo={'draft':ok})
    poll(journal, T+120, oa_tokyo={'draft':signal(at=T+100)})
    for delta in (180,240):
        assert poll(journal, T+delta, oa_tokyo={'draft':ok})['incidents']
    ok = signal('draft','succeeded','NONE',T+270)
    for delta in (300,300):
        assert poll(journal,T+delta,oa_tokyo={'draft':ok})['incidents']
    poll(journal, T+360)
    assert poll(journal,T+420,oa_tokyo={'draft':ok})['incidents']
    assert not poll(journal,T+480,oa_tokyo={'draft':ok})['incidents']


@pytest.mark.parametrize('lane,limit', [('draft',5400),('dynamic',900),('review',900)])
def test_approved_codes_only_and_overdue_is_observation(journal, lane, limit):
    item = dict(signal(lane,'running','NONE'), started_at=T-limit)
    assert not poll(journal,T,oa_tokyo={lane:item})['events']
    incident, = poll(journal,T+60,oa_tokyo={lane:item})['incidents']
    assert incident['code']==f'OA_TOKYO_{lane.upper()}_OVERDUE'
    item['started_at']=T-14400
    assert not poll(journal,T+120,oa_tokyo={lane:item})['incidents'][0]['requestable']
    for state,code in [('failed','INTERNAL'),('auth_failed','AUTH'),('unresolved','INTENT')]:
        assert f'OA_TOKYO_{lane.upper()}_{state.upper()}' in ops_events.DEFAULT_CODES


@pytest.mark.parametrize('change', [
    {'version':True}, {'lane':'review'}, {'state':'succeeded'}, {'state':'auth_failed'},
    {'started_at':None}, {'last_success_at':True}, {'code':['PRIVATE']}, {'code':'PRIVATE'},
    {'finished_at':T+5}, {'next_action':'restart_observer'},
])
def test_malformed_optional_signal_cannot_mask_other_lane(journal, change):
    invalid = dict(signal(), **change)
    body = poll(journal, T, oa_tokyo={'draft':invalid,'review':signal('review')},
                oa_health={'availability':'current','as_of':T,'checks':{'cleanup':[]}})
    assert [e['code'] for e in body['events']]==['OA_TOKYO_REVIEW_FAILED']
    assert 'PRIVATE' not in json.dumps(body)


def test_existing_gateway_delivers_only_redacted_transitions_once(case, journal, tmp_path):
    case.now = T
    for name in (NAME, RESOLVED):
        assert 'result' in request(case.service, name=name, arguments={'queue':'system'})
    case.calls.clear()
    path = tmp_path/'report.json'
    inbox = tmp_path/'inbox'
    inbox.mkdir()
    def gateway():
        return ops_gateway.Maintenance(path, inbox, case.service, lambda:case.now)
    channel = gateway()
    for delta in (0,60,120,180):
        case.now = T+delta
        item = signal('review','auth_failed','AUTH') if delta<120 else signal('review','succeeded','NONE',T+100)
        body = poll(journal, case.now, oa_tokyo={'review':item})
        path.write_text(json.dumps(body))
        ident = body['events'][0]['incident_id']
        assert not channel.request(ident)['accepted']
        channel.tick()
        assert gateway().tick()['delivered']==0
    messages = [signed(call, SECRET)[1] for call in case.calls]
    assert [v['name'] for v in messages]==[NAME, RESOLVED]
    assert all(v['data']==dict(code='OA_TOKYO_REVIEW_AUTH_FAILED', queue='system', incident_id=ident,
                               occurred_at=v['data']['occurred_at']) for v in messages)
    assert not list(inbox.iterdir())
