"""Pre-transfer plan revision using an owned inventory and real SQLite evidence.

No HTTP client is used. Only the extractor response and its HTTP counts are
synthetic. The original planner, selector, job lease and evidence writers run.
"""
from copy import deepcopy
import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from adapters import ytdlp_highest_v2 as engine
from adapters import ytdlp_whole_v4 as adapter
from services.hub.budget import Budget
from services.hub.errors import HubError
from services.hub.locks import exclusive
from services.hub.replay_fifo_v4 import DOWNLOAD_JOB, UID
from services.hub.replay_multipart_v4 import digest
from services.hub.worker import Worker
from services.hub.youtube_download_v4 import STATE, VERSION, YouTubeWholeReplayDownload, transfer_plan
from test_replay_fifo_v4 import fifo, plan_one, seed
from test_youtube_download_v4 import configure_v4


ERROR = 'YOUTUBE_WHOLE_FRESH_INVENTORY_CHANGED'
REVISION = 'pretransfer_replan_v1'


def document(path, value):
    engine.atomic_json(path, value)
    path.chmod(0o600)


@pytest.fixture
def dispatched(fifo):
    f = configure_v4(fifo)
    raw, info = seed(f, 1)
    for fmt, ident in zip(info['formats'], ('18', '299', '298', '140')):
        fmt.update(format_id=ident, has_drm=False,
                   url='https://owned.googlevideo.com/videoplayback?owned=fixture')
    f.q.register_all_observed()
    f.parent = plan_one(f, {raw['id']: info})
    f.jid, = f.q.enqueue_download_tick(f.handlers, f.whole, free_bytes=10**12)['created']
    f.service = YouTubeWholeReplayDownload(f.s, f.db)
    f.area = adapter.folder(f.s, f.jid)
    f.fresh = deepcopy(info)
    f.fresh['formats'][1].update(filesize=231_000_000, tbr=4001)
    f.fresh['formats'][3].update(filesize=10_100_000, abr=129)
    return f


def record_metadata_calls(f):
    old = f.binding['source_plan']
    budget = Budget(f.db, adapter.budget_limits(f.binding))
    for _ in range(3):
        budget.finish(budget.reserve(engine.PROVIDER, f.jid), 'done')
    f.http = dict(requests=3, response_bytes=36000, request_limit=old['max_http_requests'],
                  provider=engine.PROVIDER, budget_history_reset=False, response_kinds={'html': 1, 'json': 2})


@pytest.fixture
def inventory_failure(dispatched):
    f = dispatched
    f.job = f.db.claim('video', 180, 4, job_types=(DOWNLOAD_JOB,))
    assert f.job['job_id'] == f.jid and f.job['attempts'] == 1
    f.cid = f.job['payload']['fifo_v4']['candidate_id']
    _, f.binding = f.service._binding(f.job)
    official = f.service.fresh_observation(f.job, f.binding)
    state = dict(version=VERSION, state='acquiring', binding=f.binding,
                 official_observation=official, human_review=False, publication_authorized=False)
    f.db.checkpoint(f.job, 'youtube_whole_acquiring', {STATE: state})
    document(f.area / 'ticket.json', dict(root=str(f.s.root), job_id=f.jid,
                                            lease_owner=f.job['lease_owner'], binding=f.binding))
    record_metadata_calls(f)
    return f


def fail_before_transfer(f, *, held=True):
    """Produce the exact failure boundary between observation_record and media I/O."""
    f.ref = adapter.observation_record(f.fresh, f.binding, f.area, f.http)
    with pytest.raises(HubError, match=ERROR) as error:
        adapter.select_from_info(f.fresh, f.binding)
    assert error.value.review and not error.value.retryable
    f.output = f.area / 'download-result.json'
    document(f.output, dict(error_code=ERROR, retryable=False, review=True, http=f.http,
                            partial_files_retained=True, source_plan=f.binding['source_plan'],
                            metadata_observation=f.ref))
    if held:
        f.db.finish(f.job, 'awaiting_review', code=ERROR)
        f.q.sync_states()
        assert f.q.candidate(f.cid)['state'] == 'hold'
    return f.db.get(f.jid)


def revise(f, job, *, held=True):
    from services.hub.pretransfer_replan import replan
    with exclusive(f.s.root / 'data/locks/video'):
        return replan(f.service, job, held=held)


def snapshot(f):
    return (f.db.query('SELECT * FROM jobs ORDER BY job_id'), f.q.candidate(f.cid),
            f.db.query('SELECT * FROM replay_fifo_dispatches_v4'), f.db.query('SELECT * FROM publications'),
            f.db.query('SELECT * FROM api_calls ORDER BY call_id'),
            {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in f.area.iterdir() if p.is_file()})


@pytest.mark.parametrize('held', [True, False])
def test_first_revision_preserves_one_dispatch_parent_and_http_history(inventory_failure, held):
    f = inventory_failure
    original = fail_before_transfer(f, held=held)
    before = snapshot(f)
    new = revise(f, original, held=held)
    assert new == f.db.get(f.jid)
    assert new['job_id'] == original['job_id'] and new['attempts'] == 1
    assert new['state'] == ('retry_scheduled' if held else 'processing')
    assert new['lease_owner'] == original['lease_owner'] and new['error_code'] is None
    assert new['result'][REVISION]
    assert f.db.get(f.parent['job_id']) == f.parent
    candidate = f.q.candidate(f.cid)
    assert candidate['state'] == 'download_queued' and candidate['reason'] is None
    assert candidate['download_job_id'] == f.jid and candidate['publication_job_id'] is None
    assert len(f.db.query('SELECT 1 FROM jobs WHERE job_type=?', (DOWNLOAD_JOB,))) == 1
    assert snapshot(f)[2:5] == before[2:5] and len(before[2]) == 1
    payload = new['payload']
    plan = payload['whole_replay_plan']
    assert digest(plan) == payload['whole_replay_plan_sha256'] == payload['fifo_v4']['plan_sha256']
    assert plan['whole_budget']['required_free_bytes'] > f.binding['whole_replay_plan']['whole_budget']['required_free_bytes']
    bound = f.service.resource_binding(new)
    assert bound['source_plan'] == transfer_plan(plan)
    actual = adapter.select_from_info(f.fresh, bound)
    assert [(fmt['format_id'], fmt['filesize']) for fmt in actual] == [('299', 231_000_000), ('140', 10_100_000)]
    assert bound['source_plan']['max_http_requests'] > f.http['request_limit']
    assert all(token not in json.dumps(new) for token in ('googlevideo.com', 'owned=fixture'))
    if not held:
        f.db.finish(new, 'retry_scheduled', code='YOUTUBE_WHOLE_INVENTORY_REPLANNED')
    new = f.db.claim('video', 180, 4, job_types=(DOWNLOAD_JOB,))
    assert new['job_id'] == f.jid and new['attempts'] == 2
    assert f.service._binding(new)[1] == bound
    # The worker archives the failed response before its helper reads HTTP totals.
    history = f.area / ('failure-before-attempt-%d.json' % new['attempts'])
    if f.output.exists():
        f.output.rename(history)
    stats = engine.resume_http_stats(f.db, new, bound, f.area)
    assert stats['requests'] == 3 and stats['response_bytes'] == 36000
    assert stats['request_limit'] == bound['source_plan']['max_http_requests']
    assert stats['budget_history_reset'] is False and stats['response_kinds'] == f.http['response_kinds']
    previous = snapshot(f)
    with pytest.raises(HubError):
        revise(f, new, held=False)
    assert snapshot(f) == previous
    altered = json.loads(history.read_bytes())
    altered['http']['response_bytes'] -= 1
    document(history, altered)
    with pytest.raises(HubError):
        engine.resume_http_stats(f.db, new, bound, f.area)


@pytest.mark.parametrize('fault', [
    'partial', 'media', 'selection', 'verified', 'unrelated', 'format_id', 'width', 'codec',
    'extra_format', 'publication', 'ticket', 'official', 'observation', 'failure', 'ledger',
    'attempts', 'paused', 'dispatch', 'media_http', 'retired', 'pipeline_paused',
])
def test_revision_refuses_unsafe_or_changed_evidence(inventory_failure, fault):
    f = inventory_failure
    formats = f.fresh['formats']
    if fault == 'format_id':
        formats[1]['format_id'] = '300'
    elif fault == 'width':
        formats[1]['width'] -= 2
    elif fault == 'codec':
        formats[0]['vcodec'] = 'vp9'
    elif fault == 'extra_format':
        formats.append({**formats[0], 'format_id': '999'})
    elif fault == 'media_http':
        f.http['response_kinds'] = {'html': 1, 'json': 1, 'media': 1}
    fail_before_transfer(f)
    extra = {'partial': 'stream-299.mp4.part', 'media': 'original.mp4',
             'selection': 'selection.json', 'verified': 'verified.json', 'unrelated': 'unknown.bin'}
    if fault in extra:
        (f.area / extra[fault]).write_bytes(b'never remove this fixture')
    elif fault == 'publication':
        with f.db.transaction() as db:
            db.execute('INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       ('owned-existing', f.parent['job_id'], 'bilibili', 'youtube', f.job['source_id'],
                        'site_uid:' + UID, 'owned', 'unknown', None, None, time.time()))
    elif fault in ('ticket','official','observation','failure'):
        name = {'ticket': 'ticket.json', 'official': 'official-source-*.json',
                'observation': 'extractor-observation-*.json', 'failure': 'download-result.json'}[fault]
        path, = f.area.glob(name)
        value = json.loads(path.read_bytes())
        if fault == 'failure':
            value['http']['response_bytes'] -= 1
        else:
            value['job_id'] = f.parent['job_id']
        document(path,value)
    elif fault == 'ledger':
        budget = Budget(f.db, adapter.budget_limits(f.binding))
        budget.finish(budget.reserve(engine.PROVIDER, f.jid), 'done')
    elif fault in ('attempts', 'paused', 'dispatch', 'retired', 'pipeline_paused'):
        with f.db.transaction() as db:
            if fault == 'attempts':
                db.execute('UPDATE jobs SET attempts=2 WHERE job_id=?', (f.jid,))
            elif fault == 'paused':
                db.execute('UPDATE youtube_acquisition_access SET paused=1')
            elif fault == 'pipeline_paused':
                db.execute("UPDATE pipelines SET paused=1 WHERE name='video'")
            elif fault == 'retired':
                db.execute('INSERT INTO source_tombstones VALUES(?,?,?,?,?,?)',
                           ('youtube', f.job['source_id'], 'OWNER_BACKLOG_CLEARED',
                            time.time(), f.jid, 'owner_clear_all'))
            else:
                db.execute('DELETE FROM replay_fifo_dispatches_v4 WHERE job_id=?', (f.jid,))
    before = snapshot(f)
    with pytest.raises(HubError):
        revise(f, f.db.get(f.jid))
    assert snapshot(f) == before


@pytest.mark.parametrize('forged',[False,True])
def test_deferred_http_history_preserves_first_exact_failure(inventory_failure,forged):
    f=inventory_failure
    original=fail_before_transfer(f)
    revised=revise(f,original,held=True)
    claim=f.db.claim('video',180,4,job_types=(DOWNLOAD_JOB,))
    # Second claim never reached acquire(). The next claim archives the
    # original failure under its own attempt number.
    f.db.finish(claim,'retry_scheduled',code='YOUTUBE_RSS_WATCH_NETWORK_ERROR')
    claim=f.db.claim('video',180,4,job_types=(DOWNLOAD_JOB,))
    assert claim['attempts']==3
    binding=f.service.resource_binding(revised)
    history=f.area/'failure-before-attempt-3.json'
    f.output.rename(history)
    if forged:
        content=json.loads(history.read_bytes())
        content['source_plan']=binding['source_plan']
        content['http']['request_limit']=binding['source_plan']['max_http_requests']
        document(history,content)
        with pytest.raises(HubError,match='YOUTUBE_HIGHEST_HTTP_HISTORY_INVALID'):
            engine.resume_http_stats(f.db,claim,binding,f.area)
    else:
        assert engine.resume_http_stats(f.db,claim,binding,f.area)['requests']==3


@pytest.mark.parametrize('fault', ['expired','lost'])
def test_processing_revision_requires_current_lease(inventory_failure, fault):
    f = inventory_failure
    claimed = fail_before_transfer(f, held=False)
    with f.db.transaction() as db:
        if fault == 'expired':
            db.execute('UPDATE jobs SET lease_until=? WHERE job_id=?', (time.time()-1, f.jid))
        else:
            db.execute('UPDATE jobs SET lease_owner=? WHERE job_id=?', ('another-worker', f.jid))
    before = snapshot(f)
    with pytest.raises(HubError):
        revise(f, claimed, held=False)
    assert snapshot(f) == before


def test_worker_reobserves_same_task_once_then_holds_second_drift(dispatched, monkeypatch):
    """The helper seam has no browser, cookies, network, or actual video tracks."""
    import services.hub.db as db_module
    f = dispatched
    downloader = adapter.WholeReplayDownloader(f.s)
    calls = []
    f.service.downloader_factory = lambda settings: downloader

    def observe(job, binding, area, ticket, output, check):
        check()
        assert job['job_id'] == f.jid and area == f.area
        assert json.loads(ticket.read_bytes())['binding'] == binding
        calls.append(job['attempts'])
        f.job, f.binding = job, binding
        if len(calls) == 1:
            record_metadata_calls(f)
        else:
            assert (area/'failure-before-attempt-2.json').is_file()
            usage = engine.resume_http_stats(f.db, job, binding, area)
            assert (usage['requests'], usage['response_bytes']) == (3, 36000)
            budget = Budget(f.db, adapter.budget_limits(binding))
            budget.finish(budget.reserve(engine.PROVIDER, f.jid), 'done')
            f.http = {**usage, 'requests': 4, 'response_bytes': 45000,
                      'response_kinds': {'html': 2, 'json': 2}}
            f.fresh['formats'][1]['filesize'] += 1
        fail_before_transfer(f, held=False)
        raise HubError(ERROR, review=True)

    monkeypatch.setattr(downloader, '_helper', observe)
    worker = Worker(f.s, f.db, {DOWNLOAD_JOB: f.service.process})
    started = time.time()
    assert worker.once('video')
    revised = f.db.get(f.jid)
    assert (revised['state'], revised['attempts']) == ('retry_scheduled', 1)
    assert revised['error_code'] == 'YOUTUBE_WHOLE_INVENTORY_REPLANNED'
    assert revised['lease_owner'] is None and revised['next_run'] >= started + 30
    assert revised['result'][REVISION]
    assert calls == [1] and not worker.once('video')
    monkeypatch.setattr(db_module, 'time', SimpleNamespace(time=lambda: revised['next_run'] + 1))
    assert worker.once('video')
    final = f.db.get(f.jid)
    assert (final['state'], final['attempts'], final['error_code']) == ('awaiting_review', 2, ERROR)
    assert final['payload'] == revised['payload'] and final['result'][REVISION] == revised['result'][REVISION]
    assert calls == [1, 2] and not worker.once('video')
    assert len(f.db.query('SELECT 1 FROM replay_fifo_dispatches_v4')) == 1
    assert len(f.db.query('SELECT 1 FROM api_calls WHERE job_id=?', (f.jid,))) == 4
    assert len(f.db.query('SELECT 1 FROM audit WHERE target=? AND action=?', (f.jid, REVISION))) == 1
    assert not f.db.query('SELECT 1 FROM publications')
    assert f.db.get(f.parent['job_id']) == f.parent
