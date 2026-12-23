"""Offline Tokyo cycle signals, independent of Shanghai, the job DB and platform state."""
import asyncio
from datetime import datetime
import json
import os
import stat
from types import SimpleNamespace

import pytest

from services.hub import observer_mcp_v1 as mcp
from services.hub import observer_snapshot_v1 as obs
from test_observer_mcp_v1 import SECRET, snapshot, write_snapshot
from test_observer_snapshot_v1 import NOW, collect, owned

T = int(datetime(2026, 12, 24, 21, 40, tzinfo=obs.CN).timestamp())
MIDNIGHT = int(datetime(2026, 12, 25, tzinfo=obs.CN).timestamp())


def signal(lane='draft', state='failed', code='INTERNAL', at=T):
    return dict(version=1, lane=lane, state=state, code=code, started_at=at-10,
                finished_at=None if state=='running' else at,
                last_success_at=at if state=='succeeded' else at-14400)


def read(tmp_path, source, generated=T, now=T):
    raw = dict(snapshot(generated), oa_tokyo=source)
    path = write_snapshot(tmp_path/'snapshot.json', raw)
    meta, body = mcp.SnapshotReader(path, clock=lambda:now).load()
    assert meta['availability']=='current' and meta['provider_requests']==0
    assert SECRET not in json.dumps(body)
    issues = mcp.current_incidents(body)
    assert any(i['scope']=='backup' for i in issues)
    return body['oa_tokyo'], [i for i in issues if i['scope']=='oa_tokyo']


def test_collector_reads_only_three_known_files_and_isolates_permissions(owned, monkeypatch):
    root = owned['root']/'data/oa-drafts'
    baseline = collect(owned)
    names = []
    def document(path):
        assert path.parent == root
        names.append(path.name)
        if path.name=='health-draft.json':
            raise PermissionError(SECRET)
        if path.name=='health-review.json':
            raise FileNotFoundError()
        return signal('dynamic', 'auth_failed', 'AUTH', int(NOW))
    monkeypatch.setattr(obs, '_tokyo_document', document)
    raw = collect(owned)
    assert sorted(names)==['health-draft.json', 'health-dynamic.json', 'health-review.json']
    assert raw['health']==baseline['health'] and raw['jobs']==baseline['jobs']
    assert list(raw['oa_tokyo'])==['dynamic'] and SECRET not in json.dumps(raw)
    issues = mcp.current_incidents(mcp.Snapshot.model_validate(raw).model_dump())
    assert [i['category'] for i in issues if i['scope']=='oa_tokyo']==['auth']


@pytest.mark.parametrize('change', [
    {'version':True}, {'version':1.0}, {'lane':'review'}, {'state':SECRET}, {'code':SECRET},
    {'token':SECRET}, {'started_at':True}, {'started_at':None}, {'finished_at':T+1},
    {'last_success_at':0}, {'last_success_at':T+1}, {'current_failure':True},
])
def test_no_untrusted_lane_fields_cross_either_boundary(tmp_path, monkeypatch, change):
    bad = dict(signal(), **change)
    good = signal('review', 'unresolved', 'RECEIPT')
    monkeypatch.setattr(obs, '_tokyo_document', lambda p:good if p.name=='health-review.json' else bad)
    assert obs.oa_tokyo(tmp_path, T)=={'review':good}
    view, issues = read(tmp_path, {'draft':bad, 'review':good, SECRET:SECRET})
    assert view['checks']['draft']['state']=='unknown'
    assert [i['dedup_key'] for i in issues]==['oa_tokyo:review']


@pytest.mark.parametrize('change', [
    {'finished_at':None}, {'finished_at':T-11}, {'last_success_at':T-1},
    {'state':'succeeded', 'code':'NONE'}, {'state':'auth_failed'}, {'state':'running', 'code':'NONE'},
])
def test_inconsistent_cycles_are_unknown(tmp_path, change):
    view, issues = read(tmp_path, {'draft':dict(signal(), **change)})
    assert view['status']=='unknown' and view['checks']['draft']['state']=='unknown' and not issues


@pytest.mark.parametrize('source', [None, {}, SECRET, {'draft':SECRET}])
def test_no_evidence_is_not_success_or_failure(tmp_path, source):
    view, issues = read(tmp_path, source)
    assert view['status']=='unknown' and not issues
    assert all(c['state']=='unknown' and c['next_expected_at']==MIDNIGHT for c in view['checks'].values())


def test_query_time_rollover_expires_failures_and_successes(tmp_path):
    source = {'draft':signal(), 'review':signal('review','succeeded','NONE')}
    view, issues = read(tmp_path, source, MIDNIGHT-1, MIDNIGHT-1)
    assert len(issues)==1 and view['checks']['draft']['next_expected_at']==MIDNIGHT
    view, issues = read(tmp_path, source, MIDNIGHT-1, MIDNIGHT)
    assert view['status']=='unknown' and not issues
    assert view['checks']['draft']['state']=='stale' and view['checks']['review']['last_success_at']==T
    assert view['checks']['review']['next_expected_at']==MIDNIGHT+14400
    success = {lane:signal(lane,'succeeded','NONE',MIDNIGHT+30) for lane in ('draft','review','dynamic')}
    view, issues = read(tmp_path, success, MIDNIGHT+31, MIDNIGHT+31)
    assert view['status']=='ok' and not issues


@pytest.mark.parametrize('lane,limit', [('draft',5400), ('dynamic',900), ('review',900)])
def test_running_over_limit_is_observation_only(tmp_path, lane, limit):
    source = {lane:dict(signal(lane,'running','NONE'), started_at=T-limit)}
    view, issues = read(tmp_path, source)
    assert view['checks'][lane]['state']=='running' and not issues
    view, issues = read(tmp_path, source, now=T+1)
    assert len(issues)==1 and issues[0]['category']=='observation'
    assert issues[0]['evidence']['state']=='overdue' and not issues[0]['evidence']['current_failure']
    source[lane]['started_at'] = T-14400
    view, issues = read(tmp_path, source)
    assert view['checks'][lane]['state']=='stale' and not issues


def test_real_mcp_independent_categories_dedup_and_no_resubmit(tmp_path, monkeypatch):
    source = {'draft':signal(code='TRANSPORT'), 'dynamic':signal('dynamic','auth_failed','AUTH'),
              'review':signal('review','unresolved','INTENT')}
    path = write_snapshot(tmp_path/'snapshot.json', dict(snapshot(T), oa_tokyo=source))
    before = path.read_bytes()
    reader = mcp.SnapshotReader(path, clock=lambda:T)
    monkeypatch.setattr(mcp, 'SnapshotReader', lambda p:reader)
    server = mcp.create_server(path)
    async def query():
        for name in ('get_system_status', 'list_failures'):
            result = await server.call_tool(name, {})
            body = result[1] if isinstance(result,tuple) else json.loads(result[0].text)
            assert body['provider_requests']==0 and body['read_only'] and body['oa_health']['status']=='unknown'
            assert body['oa_tokyo']['status']=='attention' and body.get('failures',[])==[]
            incidents = [i for i in body['incidents'] if i['scope']=='oa_tokyo']
            assert len(incidents)==3 and {i['dedup_key']:i['category'] for i in incidents}=={
                'oa_tokyo:draft':'network', 'oa_tokyo:dynamic':'auth', 'oa_tokyo:review':'publish_result'}
            assert all(i['disposition']=='observe' and '不要据此重跑或重投' in i['next_action'] for i in incidents)
    asyncio.run(query())
    assert path.read_bytes()==before


@pytest.mark.skipif(os.name!='posix', reason='Linux directory descriptors and permissions')
def test_posix_file_protocol(tmp_path, monkeypatch):
    directory = tmp_path/'oa-drafts'
    directory.mkdir(mode=0o700)
    path = directory/'health-draft.json'
    write_snapshot(path, signal())
    path.chmod(0o600)
    real_stat, real_fstat = os.stat, os.fstat
    def simulated(info):
        values = {k:getattr(info, k) for k in ('st_dev','st_ino','st_ctime_ns','st_mode','st_nlink','st_size')}
        if stat.S_ISDIR(info.st_mode):
            values['st_mode'] &= ~0o022  # Temporary ancestors can include /tmp.
        return SimpleNamespace(**values, st_uid=10001)
    # Only emulate the deployment identities and parent permissions.
    monkeypatch.setattr(obs, 'os', SimpleNamespace(**{**vars(os),
        'stat':lambda *args,**kw:simulated(real_stat(*args,**kw)), 'fstat':lambda fd:simulated(real_fstat(fd))}))
    assert obs._tokyo_document(path)==signal()
    path.chmod(0o640)
    with pytest.raises(ValueError): obs._tokyo_document(path)
    path.chmod(0o600)
    path.write_text('{"x":1,"x":2}', encoding='utf8')
    with pytest.raises(ValueError): obs._tokyo_document(path)
    write_snapshot(path, signal())
    other = tmp_path/'peer'
    other.hardlink_to(path)
    with pytest.raises(ValueError): obs._tokyo_document(path)
    path.unlink()
    path.symlink_to(other)
    with pytest.raises(ValueError): obs._tokyo_document(path)
    link = tmp_path/'link'
    link.symlink_to(directory)
    with pytest.raises(OSError): obs._tokyo_document(link/path.name)
