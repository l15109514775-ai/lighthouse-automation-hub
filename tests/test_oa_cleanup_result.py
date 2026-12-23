"""Exercise the plugin, both RPC phases and the Shanghai reader without services."""
import asyncio
import importlib
import io
import json
import os
from pathlib import Path
import stat
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.ops import oa_health as health


T = 1798041600  # 2026-12-24 00:00 Beijing
AT = T + 75
CONF = {'publishable_key': 'private-pub', 'gateway_key': 'private-key'}
SENDER = 'private-sender'
A = '00000000-0000-4000-8000-000000000001'
B = '00000000-0000-4000-8000-000000000002'
RETENTION = dict(requests=0, jobs=0, days=30, policies=0)
IDLE = {'idle': True}
FILENAME = 'subtitle_cleanup_last_result.json'


def batch(job=A):
    return dict(idle=False, job_id=job, capability='e'*64,
                objects=[dict(object_id=B, bucket_id='subtitle-inputs', name=job+'/private.mp4')])


def completed(job=A):
    return dict(idle=False, job_id=job, completed=True)


@pytest.fixture
def plugin(monkeypatch, tmp_path):
    def module(name, **values):
        m = ModuleType(name)
        vars(m).update(values)
        monkeypatch.setitem(sys.modules, name, m)

    class Star:
        def __init__(self, context):
            pass

    package = 'astrbot_plugin_subtitle_notify'
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'subtitle-platform/bot/plugins'))
    module('aiohttp')  # No network client is available.
    module('astrbot')
    module('astrbot.api', logger=Mock())
    module('astrbot.api.event', AstrMessageEvent=object,
           filter=SimpleNamespace(EventMessageType=SimpleNamespace(ALL=1),
                                  event_message_type=lambda *a, **kw: lambda fn: fn))
    module('astrbot.api.star', Star=Star, Context=object, register=lambda *a: lambda cls: cls)
    for key in list(sys.modules):
        if key == package or key.startswith(package + '.'):
            monkeypatch.delitem(sys.modules, key)
    main = importlib.import_module(package+'.main')
    worker = importlib.import_module(package+'.cleanup_worker')
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: AT))
    bot = main.SubtitleNotify(None)
    bot.base = tmp_path
    bot.config = Mock(return_value=CONF)
    main.save_state(bot.state_path, {'cleanup_enabled': True, 'owner_sender': SENDER})
    yield bot, worker, main
    for key in list(sys.modules):
        if key == package or key.startswith(package + '.'):
            del sys.modules[key]


@pytest.mark.parametrize('steps,count,objects', [
    ([IDLE], 0, 'verified'),
    ([batch(), {}, IDLE], 0, 'unconfirmed'),
    ([batch(), {}, completed(B), IDLE], 1, 'unconfirmed'),
    ([batch(), {}, batch(B), {}, completed(B), completed(A), IDLE], 2, 'verified'),
    ([dict(IDLE, blocked=True)], 0, 'blocked'),
    ([dict(IDLE, deferred=True)], 0, 'deferred'),
    ([completed()]*100, 100, 'batch_limit'),
])
def test_exact_rpc_sequence_and_existing_integer_result(plugin, monkeypatch, steps, count, objects):
    _, worker, _ = plugin
    pause = AsyncMock()
    monkeypatch.setattr(worker.asyncio, 'sleep', pause)
    call = AsyncMock(side_effect=[RETENTION, *steps])
    progress = worker.CleanupProgress()
    result = asyncio.run(worker.cleanup_pass(CONF, SENDER, float('inf'), call, progress=progress))
    assert type(result) is int and result == count
    assert progress.retention == 'ok' and progress.objects == objects
    assert call.await_count == len(steps)+1
    auth = {'Authorization': 'Bearer private-pub'}
    owner = {'p_key': 'private-key', 'p_sender': SENDER}
    assert call.await_args_list[0].args == ('POST', worker.RETENTION_RPC, auth, dict(owner, p_days=30))
    for index, (request, step) in enumerate(zip(call.await_args_list[1:], steps)):
        if step == {}:
            assert request.args == ('DELETE', worker.BASE+'/v1/storages/object/subtitle-inputs',
                                    {**auth, 'x-subtitle-purge': 'e'*64},
                                    {'prefixes': [steps[index-1]['job_id']+'/private.mp4']})
        else:
            assert request.args == ('POST', worker.RPC, auth, owner)
    assert [a.args for a in pause.await_args_list] == [(0.1,)]*steps.count({})
    record = progress.sample(AT, failed=False)
    expected = 'cleanup_succeeded' if objects == 'verified' else 'cleanup_incomplete'
    assert record['records'][0]['event'] == expected
    assert health.summarize([record], now=AT)['checks']['cleanup']['state'] == (
        'sleeping' if objects == 'verified' else 'unverified')


@pytest.mark.parametrize('times,calls', [([2], 1), ([1, 2], 2)])
def test_deadline_before_or_during_idle_response(plugin, monkeypatch, times, calls):
    _, worker, _ = plugin
    clock = SimpleNamespace(time=Mock(side_effect=times))
    monkeypatch.setattr(worker, 'asyncio', SimpleNamespace(get_running_loop=lambda: clock))
    transport = AsyncMock(side_effect=[RETENTION, IDLE])
    progress = worker.CleanupProgress()
    assert asyncio.run(worker.cleanup_pass(CONF, SENDER, 2, transport, progress=progress)) == 0
    assert progress.objects == 'deadline' and transport.await_count == calls
    assert progress.sample(AT, failed=False)['records'][0]['event'] == 'cleanup_incomplete'


def test_original_signature_return_and_exception(plugin):
    _, worker, _ = plugin
    call = AsyncMock(side_effect=[dict(requests=0, jobs=0), completed(), IDLE])
    assert asyncio.run(worker.cleanup_pass(CONF, SENDER, float('inf'), call)) == 1
    failure = TimeoutError('private')
    with pytest.raises(TimeoutError) as exc:
        asyncio.run(worker.cleanup_pass(CONF, SENDER, float('inf'), AsyncMock(side_effect=failure)))
    assert exc.value is failure


@pytest.mark.parametrize('due', [True, False])
def test_scheduler_only_runs_cleanup_in_existing_slots(plugin, monkeypatch, due):
    bot, _, main = plugin
    for name in ['tick', 'job_tick', 'approval_tick', 'result_tick', 'cleanup_tick']:
        monkeypatch.setattr(bot, name, AsyncMock(return_value=False))
    monkeypatch.setattr(main, 'claim_slot', Mock(return_value=True))
    monkeypatch.setattr(main, 'cleanup_due', lambda: due)
    pause = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(main.asyncio, 'sleep', pause)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot.run())
    assert bot.cleanup_tick.await_count == int(due)
    main.claim_slot.assert_called_once_with(bot.base/'subtitle_notification_schedule.sqlite3', managed=True)
    pause.assert_awaited_once_with(15)


@pytest.mark.parametrize('steps,event,retention,objects', [
    ([RETENTION, IDLE], 'cleanup_succeeded', 'ok', 'verified'),
    ([RETENTION, dict(IDLE, deferred=True)], 'cleanup_incomplete', 'ok', 'deferred'),
    ([TimeoutError('private')], 'cleanup_failed', 'failed', 'not_started'),
    ([dict(RETENTION, jobs=False)], 'cleanup_failed', 'failed', 'not_started'),
    ([dict(RETENTION, requests=-1)], 'cleanup_failed', 'failed', 'not_started'),
    ([dict(RETENTION, days=3)], 'cleanup_failed', 'failed', 'not_started'),
    ([dict(RETENTION, error='private')], 'cleanup_failed', 'failed', 'not_started'),
    ([RETENTION, dict(IDLE, objects=[batch()])], 'cleanup_failed', 'ok', 'failed'),
    ([RETENTION, dict(completed(), objects=[batch()])], 'cleanup_failed', 'ok', 'failed'),
    ([RETENTION, dict(batch(), completed='true')], 'cleanup_failed', 'ok', 'failed'),
    ([RETENTION, batch(), TimeoutError('private')], 'cleanup_failed', 'ok', 'failed'),
])
def test_plugin_to_journal_and_stdin(plugin, monkeypatch, capsys, steps, event, retention, objects):
    bot, worker, main = plugin
    call = AsyncMock(side_effect=steps)
    monkeypatch.setattr(main, 'cleanup_pass',
                        lambda *args, **kw: worker.cleanup_pass(*args, transport=call, **kw))
    asyncio.run(bot.cleanup_tick(float('inf')))
    assert call.await_count == len(steps)
    raw = (bot.base/FILENAME).read_bytes()
    assert json.loads(raw) == {'clock': AT, 'records': [
        dict(at=AT, event=event, retention=retention, objects=objects)]}
    failed = event == 'cleanup_failed'
    assert (bot.base/health.CLEANUP_ERROR).exists() == failed
    assert main.logger.warning.called == failed
    assert 'private' not in str(main.logger.warning.call_args)
    monkeypatch.setattr(health, 'time', SimpleNamespace(time=lambda: AT+60))
    monkeypatch.setattr(health, 'journal', lambda: {'clock': AT+60, 'cycles': [T+10]})
    monkeypatch.setattr(health, 'read_cleanup_result', lambda path: (raw, AT))
    expected = 1 if failed else 0 if event == 'cleanup_succeeded' else 2
    assert health.main(['--journal']) == expected
    out = capsys.readouterr().out
    assert 'private' not in out and A not in out and 'e'*64 not in out
    lane = json.loads(out)['checks']['cleanup']
    assert lane['last_pass'] == dict(at=AT, retention=retention, objects=objects)
    assert lane['last_observed_at'] == (AT if expected == 0 else None)
    assert lane['current_failure'] == failed
    monkeypatch.setattr(health.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(raw)))
    assert health.main(['--stdin']) == (1 if failed else 2)
    assert json.loads(capsys.readouterr().out)['checks']['cleanup']['state'] == lane['state']


@pytest.mark.parametrize('state', [{}, {'cleanup_enabled': True}, {'owner_sender': SENDER}])
def test_no_owner_or_not_enabled_has_no_observation(plugin, state):
    bot, _, main = plugin
    main.save_state(bot.state_path, state)
    asyncio.run(bot.cleanup_tick(float('inf')))
    bot.config.assert_not_called()
    assert not (bot.base/FILENAME).exists() and not (bot.base/health.CLEANUP_ERROR).exists()


def test_cancellation_and_marker_write_failure_do_not_become_cleanup_errors(plugin, monkeypatch):
    bot, _, main = plugin
    monkeypatch.setattr(main, 'cleanup_pass', AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bot.cleanup_tick(float('inf')))
    assert not (bot.base/FILENAME).exists()
    monkeypatch.setattr(main, 'cleanup_pass', AsyncMock(return_value=0))
    monkeypatch.setattr(main, 'save_state', Mock(side_effect=OSError('private')))
    asyncio.run(bot.cleanup_tick(float('inf')))
    assert main.save_state.call_count == 1
    assert main.save_state.call_args.args[0].name == FILENAME
    assert 'private' not in str(main.logger.warning.call_args)
    assert health.CLEANUP_WARNING not in str(main.logger.warning.call_args)


def receipt(at=AT, **changes):
    record = dict(at=at, event='cleanup_succeeded', retention='ok', objects='verified')
    return json.dumps({'clock': at, 'records': [dict(record, **changes)]}).encode()


def test_only_fresh_live_read_uses_current_sample_time(monkeypatch, capsys):
    now = AT+2000
    reader = Mock(return_value=(receipt(), AT))
    monkeypatch.setattr(health, 'read_cleanup_result', reader)
    monkeypatch.setattr(health, 'time', SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(health, 'journal', lambda: {'clock': now, 'cycles': [now-5]})
    assert health.main(['--journal']) == 0
    reader.assert_called_once_with(health.CLEANUP_RESULT)
    lane = json.loads(capsys.readouterr().out)['checks']['cleanup']
    assert lane['sampled_at'] == now and lane['last_observed_at'] == AT
    assert health.summarize([json.loads(receipt())], now=now)['checks']['cleanup']['state'] == 'sample_stale'
    now += 43200
    assert health.main(['--journal', '--cleanup-result', '/protected/result.json']) == 2
    assert reader.call_args.args[0] == Path('/protected/result.json')
    lane = json.loads(capsys.readouterr().out)['checks']['cleanup']
    assert lane['state'] == 'unverified' and lane['last_observed_at'] == AT


@pytest.mark.parametrize('raw,mtime', [
    (receipt(objects='unconfirmed'), AT), (receipt(retention='failed'), AT),
    (receipt(extra='private'), AT), (receipt(), AT+61), (receipt(AT+200), AT+200),
    (receipt().replace(b'{', b'{"clock":1,', 1), AT), (b'private', AT), (b'[]', AT),
])
def test_invalid_live_result_never_clears_poll_failure(monkeypatch, capsys, raw, mtime):
    monkeypatch.setattr(health, 'read_cleanup_result', lambda path: (raw, mtime))
    monkeypatch.setattr(health, 'time', SimpleNamespace(time=lambda: AT+100))
    monkeypatch.setattr(health, 'journal', lambda: {'clock': AT+100,
                        'records': [{'at': T+10, 'event': 'cycle_failed'}]})
    assert health.main(['--journal']) == 1
    out = capsys.readouterr().out
    assert 'private' not in out
    report = json.loads(out)
    assert report['failures'] == ['subtitle'] and report['incomplete'] == ['cleanup']
    assert report['checks']['cleanup']['last_observed_at'] is None


def test_incomplete_is_not_recovery_and_ties_prefer_real_failure():
    events = [dict(event='cleanup_failed', at=AT-43200),
              dict(event='cleanup_incomplete', at=AT)]
    def check():
        return health.summarize([{'clock': AT+60, 'records': events}], now=AT+60)['checks']['cleanup']
    assert check()['state'] == 'unverified' and check()['last_failure_at'] == AT-43200
    events.append(dict(event='cleanup_succeeded', at=AT))
    assert check()['state'] == 'unverified'
    events.append(dict(event='cleanup_failed', at=AT))
    assert check()['state'] == 'repeated_failure'
    events.append(dict(event='cleanup_succeeded', at=AT+1))
    assert check()['state'] == 'sleeping' and check()['failed_slots'] == 0


def test_ownership_permissions_links_and_size_before_open(monkeypatch, tmp_path):
    path = tmp_path/FILENAME
    path.write_bytes(receipt())
    file_info = dict(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_nlink=1,
                     st_size=len(receipt()), st_mtime=AT)
    dir_info = dict(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
    real_lstat = Path.lstat
    def simulated(p):
        if p not in [path, *path.parents]:
            return real_lstat(p)
        actual = real_lstat(p)
        return SimpleNamespace(st_ino=actual.st_ino, st_dev=actual.st_dev, st_ctime_ns=actual.st_ctime_ns,
                               **(file_info if p == path else dir_info))
    monkeypatch.setattr(Path, 'lstat', simulated)
    # Exercise a real temporary file. Emulate Linux metadata and missing Windows flags only.
    system = SimpleNamespace(name='posix', O_RDONLY=os.O_RDONLY | getattr(os, 'O_BINARY', 0),
                             O_NOFOLLOW=getattr(os, 'O_NOFOLLOW', 0), O_NONBLOCK=getattr(os, 'O_NONBLOCK', 0),
                             fdopen=os.fdopen, open=os.open, path=os.path, fstat=os.fstat)
    monkeypatch.setattr(health, 'os', system)
    assert health.read_cleanup_result(path) == (receipt(), AT)
    system.open = lambda *a: pytest.fail('opened unsafe marker')
    for attrs, key, value in [
        (file_info, 'st_mode', stat.S_IFREG | 0o644), (file_info, 'st_mode', stat.S_IFLNK | 0o600),
        (file_info, 'st_uid', 1), (file_info, 'st_nlink', 2),
        (file_info, 'st_size', health.CLEANUP_MAX_BYTES+1), (dir_info, 'st_uid', 1),
        (dir_info, 'st_mode', stat.S_IFDIR | 0o775), (dir_info, 'st_mode', stat.S_IFLNK | 0o755),
    ]:
        old = attrs[key]
        attrs[key] = value
        with pytest.raises(ValueError):
            health.read_cleanup_result(path)
        attrs[key] = old
