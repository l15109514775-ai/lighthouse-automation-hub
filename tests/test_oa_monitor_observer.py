"""Shanghai local handoff, observer snapshot and real FastMCP dispatch, offline."""
import asyncio
import json
import os
from pathlib import Path
import time

import pytest

from scripts.ops.oa_health import summarize
from services.hub import observer_mcp_v1 as mcp
from services.hub import observer_snapshot_v1 as obs
from test_observer_mcp_v1 import SECRET, snapshot, write_snapshot
from test_observer_snapshot_v1 import owned, collect, NOW

T = 1798041900  # 2026-12-24 00:05 Beijing


def event(name,at):
    return {'event':name,'at':at}


def sample(clock=T, *, events=None):
    if events is None:
        events=[event('cycle',clock-280), event('cleanup_failed',clock-230),
                event('cleanup_failed',clock-43200-230)]
    return summarize([{'clock':clock,'records':events}],now=clock)


def observed(monkeypatch,raw,at=T):
    monkeypatch.setattr(obs,'_oa_document',lambda path:raw)
    return obs.oa_health(at)


def read(tmp_path, value, generated=T, now=T):
    raw=snapshot(generated)
    if value is not None:
        raw['oa_health']=value
    path=write_snapshot(tmp_path/'view.json',raw)
    meta,view=mcp.SnapshotReader(path, clock=lambda:now).load()
    assert meta['availability']=='current' and meta['provider_requests']==0
    return view['oa_health'],[i for i in mcp.current_incidents(view) if i['scope']=='oa_health']


def test_real_collector_optional_missing_then_present(owned, monkeypatch,tmp_path):
    monkeypatch.setattr(obs,'OA_HEALTH_PATH',tmp_path/'absent.json')
    baseline=collect(owned)
    assert 'oa_health' not in baseline
    public,issues=read(tmp_path,None)
    assert public['availability']=='not_integrated' and public['status']=='unknown' and not issues
    source=sample(int(NOW))
    source['raw_extra']=SECRET
    source['checks']['cleanup'].update(headers=SECRET,raw_body=SECRET)
    monkeypatch.setattr(obs,'_oa_document',lambda p:source)
    combined=collect(owned)
    assert combined['health']==baseline['health'] and combined['jobs']==baseline['jobs']
    assert SECRET not in json.dumps(combined)
    path=write_snapshot(tmp_path/'view.json',combined)
    view=mcp.SnapshotReader(path,clock=lambda:NOW).load()[1]
    assert view['oa_health']['checks']['cleanup']['current_failure']


def test_fresh_failures_stay_scoped_and_deduplicated(monkeypatch,tmp_path):
    raw=sample(events=[event('cycle_failed',T-200),event('cycle_failed',T-200),
                       event('cycle_failed',T-14400-200),event('cleanup_failed',T-120)])
    view,issues=read(tmp_path,observed(monkeypatch,raw))
    assert view['status']=='attention' and len(issues)==2
    assert {v['code'] for v in issues}=={'OA_SUBTITLE_FAILED','OA_RETENTION_FAILED'}
    assert {i['dedup_key'] for i in issues}=={'oa_health:subtitle','oa_health:cleanup'}
    assert all(i['disposition']=='observe' for i in issues)
    assert view['checks']['subtitle']['failed_slots']==2
    assert read(tmp_path,observed(monkeypatch,raw))[1]==issues


def test_positive_observation_not_old_error_blocks_recovery(monkeypatch,tmp_path):
    raw=sample(events=[event('cycle',T-290),event('cleanup_failed',T-43200),
                       event('cleanup_succeeded',T-20)])
    view,issues=read(tmp_path,observed(monkeypatch,raw))
    assert not issues and view['status']=='ok'
    assert view['checks']['cleanup']['last_failure_at']==T-43200
    assert view['checks']['subtitle']['state']=='sleeping'


def test_refreshing_envelope_does_not_refresh_stale_lane(monkeypatch,tmp_path):
    raw=summarize([{'clock':T-910,'records':[event('cleanup_failed',T-920)]},
                   {'clock':T,'cycles':[T-290]}],now=T)
    view,issues=read(tmp_path,observed(monkeypatch,raw))
    assert not issues and view['status']=='unknown'
    assert view['checks']['cleanup']['state']=='sample_stale'
    assert view['checks']['subtitle']['state']=='sleeping'


def test_age_rechecked_at_query_even_with_fresh_snapshot(monkeypatch,tmp_path):
    raw=observed(monkeypatch,sample(),T)
    view,issues=read(tmp_path,raw,generated=T+899,now=T+901)
    assert view['availability']=='stale' and not issues
    view,issues=read(tmp_path,observed(monkeypatch,sample(),T+901),generated=T+901,now=T+901)
    assert view['availability']=='stale' and not issues


def test_late_poll_is_an_observation_not_a_dead_job(monkeypatch,tmp_path):
    raw=sample(T+1400,events=[event('cycle',T-14400-250)])
    view,issues=read(tmp_path,observed(monkeypatch,raw,T+1400),generated=T+1400,now=T+1400)
    assert len(issues)==1 and issues[0]['code']=='OA_POLL_OVERDUE'
    assert issues[0]['disposition']=='observe'
    assert not view['checks']['subtitle']['current_failure']
    assert view['status']=='unknown'


@pytest.mark.parametrize('change',[{'version':SECRET},{'as_of':T+1},{'checks':[]},
                                    {'checks':{'subtitle':None}}, {'read_only':False}])
def test_untrusted_handoff_cannot_break_database_observation(monkeypatch,tmp_path,change):
    bad=dict(sample(),**change)
    view,issues=read(tmp_path,observed(monkeypatch,bad))
    assert view['availability']=='unavailable' and not issues and SECRET not in str(view)


@pytest.mark.parametrize('bad',[{'availability':'current','checks':SECRET},
    {'availability':'current','checks':{},'as_of':True}, {'availability':SECRET}, SECRET])
def test_mcp_optional_section_invalid_isolated(tmp_path,bad):
    view,issues=read(tmp_path,bad)
    assert view['availability']=='unavailable' and not issues and SECRET not in str(view)


def test_mcp_cannot_relabel_positive_check_as_failure(monkeypatch,tmp_path):
    raw=observed(monkeypatch,sample())
    raw['checks']['cleanup']['last_observed_at']=T-10
    raw['checks']['subtitle'].update(current_failure=True,error=SECRET)
    view,issues=read(tmp_path,raw)
    assert not issues and view['status']=='unknown' and SECRET not in str(view)


def test_unprotected_input_is_never_read(tmp_path,monkeypatch):
    path=tmp_path/'shanghai.json'
    write_snapshot(path,sample())
    path.chmod(0o644)
    monkeypatch.setattr(obs,'OA_HEALTH_PATH',path)
    monkeypatch.setattr(obs.os,'open',lambda *args:pytest.fail('untrusted file was opened'))
    assert obs.oa_health(T)=={'availability':'unavailable'}


def test_tool_results_match_and_never_open_the_handoff(tmp_path,monkeypatch):
    now=int(time.time())
    raw=snapshot(now)
    raw['oa_health']=observed(monkeypatch,sample(now,events=[event('cycle',now),event('cleanup_failed',now)]),now)
    raw['oa_health']['checks']['cleanup']['extra']=SECRET
    path=write_snapshot(tmp_path/'view.json',raw)
    before=path.read_bytes()
    server=mcp.create_server(path)
    async def query():
        results=[]
        for name in ('get_system_status','list_failures'):
            value=await server.call_tool(name,{})
            result=value[1] if isinstance(value,tuple) else json.loads(value[0].text)
            assert SECRET not in json.dumps(result)
            assert result['provider_requests']==0 and result['read_only']
            assert [i['code'] for i in result['incidents'] if i['scope']=='oa_health']==['OA_RETENTION_FAILED']
            results.append(result['oa_health'])
        assert results[0]==results[1] or results[0]['as_of']==results[1]['as_of']
    asyncio.run(query())
    assert path.read_bytes()==before



def test_journal_error_never_makes_subtitle_green_or_clears_cleanup(monkeypatch,tmp_path):
    raw=sample()
    raw['code']='OA_JOURNAL_UNAVAILABLE'
    view,issues=read(tmp_path,observed(monkeypatch,raw))
    assert view['checks']['subtitle']['state']=='unverified'
    assert [i['code'] for i in issues]==['OA_RETENTION_FAILED']


def test_missing_and_future_oa_do_not_mask_other_incidents(tmp_path,monkeypatch):
    for stamp in (None, T+1):
        raw=snapshot(T)
        if stamp:
            raw['oa_health']=observed(monkeypatch,sample(stamp),stamp)
        model=mcp.Snapshot.model_validate(raw).model_dump()
        issues=mcp.current_incidents(model)
        assert not any(i['scope']=='oa_health' for i in issues)
        assert any(i['scope']=='backup' for i in issues)
    raw['oa_health']=observed(monkeypatch,sample())
    issues=mcp.current_incidents(mcp.Snapshot.model_validate(raw).model_dump())
    assert len([i for i in issues if i['scope']=='oa_health'])==1


@pytest.mark.skipif(os.name!='posix',reason='Linux no-follow file protocol')
def test_handoff_reader_with_simulated_uid_and_real_posix_file(tmp_path,monkeypatch):
    # The CI uid is not root. Emulate only root ownership and the permissions
    # on the temporary ancestors. File identity, opens and content are real.
    path=tmp_path/'shanghai.json'
    write_snapshot(path,sample())
    path.chmod(0o640)
    original=Path.lstat
    def simulated_stat(self):
        info=original(self)
        if self==path or self in path.parents:
            attrs={k:getattr(info,k) for k in ('st_mode','st_uid','st_nlink','st_size','st_dev','st_ino','st_ctime_ns')}
            attrs['st_uid']=0
            if self!=path:attrs['st_mode'] &= ~0o022
            from types import SimpleNamespace
            return SimpleNamespace(**attrs)
        return info
    monkeypatch.setattr(Path,'lstat',simulated_stat)
    monkeypatch.setattr(obs,'OA_HEALTH_PATH',path)
    assert obs.oa_health(T)['availability']=='current'
    path.write_text('{"as_of":1,"as_of":2}',encoding='utf8')
    with pytest.raises(ValueError):obs._oa_document(path)
    write_snapshot(path,sample())
    other=tmp_path/'peer.json'
    other.hardlink_to(path)
    assert obs.oa_health(T)=={'availability':'unavailable'}
    path.unlink()
    path.symlink_to(other)
    assert obs.oa_health(T)=={'availability':'unavailable'}
    path.unlink()
    path.write_bytes(b' '*16385)
    path.chmod(0o600)
    assert obs.oa_health(T)=={'availability':'unavailable'}
