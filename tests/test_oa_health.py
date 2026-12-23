"""Synthetic local observations. No journal access, provider or production files."""
from datetime import datetime, timedelta, timezone
import io
import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts.ops import oa_health as health

T = int(datetime(2026, 12, 24, tzinfo=timezone(timedelta(hours=8))).timestamp())
POLL = 4 * 3600
SWEEP = 12 * 3600


def event(tag, at, **extra):
    return dict(event=tag, at=at, **extra)


def check(events, now=T+300):
    return health.summarize([{'clock': now, 'records': events}], now=now)


def test_legacy_export_clock_and_utc_matches_are_interpreted_separately():
    poll = dict(clock='2026-12-24T02:33:18+08:00', cycles=[T-POLL+10, T+10],
                events={'cycle':2}, service='NRestarts=0\nActiveState=active',
                recent_bot_indicators={'cleanup':10})
    err = {'clock': T+9180, 'matches': {
        health.CLEANUP_WARNING: ['2026-12-23T04:01:05', '2026-12-23T16:01:13'],
        'retention cleanup': ['2026-12-23T16:01:13']},
        health.CLEANUP_ERROR: [T+73, 'ValueError']}
    x = health.summarize([poll,err], now=T+9180)
    assert x['status']=='attention' and x['failures']==['cleanup']
    a,b=x['checks']['subtitle'],x['checks']['cleanup']
    assert a['state']=='sleeping' and a['next_expected_at']==T+POLL+10
    assert b['state']=='repeated_failure' and b['failed_slots']==2
    assert b['last_failure_at']==T+73 and b['next_expected_at']==T+SWEEP+60
    assert health.summarize([err,poll],now=T+9180)==x


def test_stale_capture_never_relabels_old_errors_as_live_or_recovered():
    old = {'clock':T+200,'records':[event('cycle_failed',T+60),event('cleanup_failed',T+63)]}
    x = health.summarize([old], now=T+1101)
    assert not x['failures'] and x['status']=='unknown'
    assert all(v['state']=='sample_stale' and v['last_failure_at'] for v in x['checks'].values())


def test_same_error_in_log_and_marker_counts_one_slot():
    x=health.summarize([{'clock':T+600,health.CLEANUP_ERROR:[T+80,'ValueError'],
                         'matches':{health.CLEANUP_WARNING:['2026-12-23T16:01:12']}}], now=T+600)
    lane=x['checks']['cleanup']
    assert lane['failed_slots']==1 and lane['state']=='failed'
    assert not x['checks']['subtitle']['current_failure']


def test_valid_idle_does_not_clear_failed_cleanup():
    x=check([event('cycle',T+10),event('cleanup_failed',T+60),event('cycle',T+POLL+10)],T+POLL+600)
    assert x['failures']==['cleanup']
    assert x['checks']['subtitle']['state']=='sleeping'


def test_missing_cleanup_proof_never_means_recovery():
    sample={'clock':T+300,'cycles':[T+10], 'matches':{},'recent_bot_indicators':{'cleanup':1}}
    x=health.summarize([sample], now=T+300)
    assert x['status']=='unknown' and x['checks']['cleanup']['state']=='no_evidence'
    x=check([event('cleanup_failed',T-SWEEP+63)],T+1200)
    assert x['checks']['cleanup']['state']=='unverified' and not x['failures']


def test_later_explicit_success_retires_failure_even_when_old_marker_remains():
    x = check([event('cleanup_failed',T-SWEEP+71),event('cleanup_succeeded',T+71),
               event('cycle',T+10),event('cycle_failed',T-POLL+12)])
    assert x['status']=='ok' and not x['incomplete'] and not x['failures']
    assert all(v['last_failure_at'] and not v['failed_slots'] for v in x['checks'].values())


def test_polling_gap_only_after_grace_and_with_current_capture():
    first=event('cycle',T+10)
    assert check([first],T+POLL)['checks']['subtitle']['state']=='sleeping'
    assert check([first],T+POLL+10+900)['checks']['subtitle']['state']=='due'
    assert check([first],T+POLL+11+900)['checks']['subtitle']['state']=='overdue'


def test_dedup_and_recovery_split_failure_streaks():
    failures=[event('cycle_failed',T+13),event('cycle_failed',T-POLL+11),
              event('fetch_done',T+180,code=1),event('fetch_done',T+181,code=0)]
    x=check(failures)['checks']['subtitle']
    assert x['state']=='repeated_failure' and x['failed_slots']==2
    failures.append(event('cycle',T-POLL+12))
    y=check(failures)['checks']['subtitle']
    assert y['state']=='failed' and y['failed_slots']==1
    assert check([event('cycle_failed',T+50),event('cycle_failed',T-POLL*2+20)])['checks']['subtitle']['failed_slots']==1


def test_service_and_untimed_failure_cannot_hide_behind_cycles():
    raw={'clock':T+41,'cycles':[T+10],'events':{'cycle_failed':2}}
    x=health.summarize([raw],now=T+41)
    assert x['checks']['subtitle']['state']=='unverified'
    raw['service']='ActiveState=failed'
    assert health.summarize([raw],now=T+41)['checks']['subtitle']['state']=='inactive'


def test_active_journal_scoped_to_local_poller_and_raw_data_never_echoed(monkeypatch, capsys):
    monkeypatch.setattr(health, 'read_cleanup_result', lambda path: None)
    def read(command,**kwargs):
        assert command[0]=='/usr/bin/journalctl' and health.POLL_UNIT in command
        assert kwargs['timeout']<=10 and kwargs['env'].keys()=={'PATH','LC_ALL'}
        assert kwargs['stdin']==subprocess.DEVNULL and not kwargs.get('shell')
        def entry(at,tag,unit=health.POLL_UNIT):
            return json.dumps({'MESSAGE':json.dumps({'event':tag,'tail':'DO_NOT_EMIT','job':'DO_NOT_EMIT'}),
                               '__REALTIME_TIMESTAMP':str(at*1000000),'_SYSTEMD_UNIT':unit})
        return SimpleNamespace(stdout='\n'.join([entry(T-POLL+10,'cycle_failed'),entry(T+10,'cycle_failed'),
                                                 entry(T+20,'cycle','different.service')]).encode())
    monkeypatch.setattr(health.subprocess,'run',read)
    monkeypatch.setattr(health.time,'time',lambda:T+180)
    assert health.main(['--journal'])==1
    raw=capsys.readouterr().out
    assert 'DO_NOT_EMIT' not in raw
    x=json.loads(raw)
    assert x['checks']['subtitle']['state']=='repeated_failure'
    assert x['incomplete']==['cleanup']


def test_journal_failure_is_visible_without_losing_current_cleanup_incident(monkeypatch,capsys):
    monkeypatch.setattr(health, 'read_cleanup_result', lambda path: None)
    def failure(*_,**kw):
        raise subprocess.TimeoutExpired('not-public',8)
    stdin=io.BytesIO(json.dumps({'clock':T+100,health.CLEANUP_ERROR:[T+80,'not-public']}).encode())
    monkeypatch.setattr(health.sys,'stdin',SimpleNamespace(buffer=stdin))
    monkeypatch.setattr(health.time,'time',lambda:T+300)
    monkeypatch.setattr(health.subprocess,'run',failure)
    assert health.main(['--stdin','--journal'])==1
    raw=capsys.readouterr().out
    assert 'not-public' not in raw
    x=json.loads(raw)
    assert x['failures']==['cleanup'] and x['code']=='OA_JOURNAL_UNAVAILABLE'


@pytest.mark.parametrize('raw',[b'',b'not-public',b'{"clock":true}',b'{"clock":NaN}',b'{"clock":null}',
                                 b'{"clock":1,"cycles":[99999]}',b'{"clock":99999999999}',
                                 b'{"clock":1,"records":[{}]}',b'{"clock":1,"cycles":"not-public"}',
                                 b'0\n'*2049,b'x'*(health.MAX_BYTES+1)])
def test_invalid_or_unbounded_samples_fail_closed(monkeypatch,capsys,raw):
    monkeypatch.setattr(health.sys,'stdin',SimpleNamespace(buffer=io.BytesIO(raw)))
    assert health.main(['--stdin'])==2
    result=capsys.readouterr()
    assert not result.err and 'not-public' not in result.out
    assert json.loads(result.out)['code']=='OA_SAMPLE_UNAVAILABLE'
