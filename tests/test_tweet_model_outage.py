"""Real SQLite queue and model receipts, synthetic HTTP only. No publication handler."""
import time

import pytest

from services.hub.errors import HubError
from services.hub.worker import Worker, _model_retry
from test_machine_single_revision import revision_policy, assert_no_publication
from test_machine_tweets_v2 import extended
from test_model_receipts import model_fixture


@pytest.fixture
def outage(revision_policy, monkeypatch):
    case = revision_policy
    case.settings.config['max_attempts'] = 4
    case.rejected_roles.clear()
    case.raise_status = 503
    case.raise_phase = 'translation'
    case.store.finish(case.parent, 'retry_scheduled')
    with case.store.transaction() as db:
        db.execute("UPDATE jobs SET next_run=? WHERE source_platform='synthetic_acceptance'", (time.time()+86400,))
    case.worker = Worker(case.settings, case.store, {
        'tweet_process': lambda job: case.service.resolve_node(job, case.node, case.model)})
    case.clock = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: case.clock[0])
    return case


@pytest.mark.parametrize('phase', ['translation', 'quality'])
def test_late_recovery_reuses_receipts_and_never_publishes(outage, phase, caplog):
    case = outage
    case.raise_phase = phase
    key = case.parent['job_id']
    start = time.time()
    for attempt, delay in enumerate((60, 540, 3600), 1):
        assert case.worker.once('tweet')
        row = case.store.get(key)
        assert row['attempts'] == attempt and row['state'] == 'retry_scheduled'
        assert row['next_run'] - time.time() == delay
        assert not case.worker.once('tweet')
        case.clock[0] = row['next_run']
    assert time.time() - start == 4200
    assert f'phase={phase} http=5xx' in caplog.text
    assert 'synthetic-private' not in caplog.text and 'Owned source' not in caplog.text
    case.raise_phase = None
    assert case.worker.once('tweet')
    row = case.store.get(key)
    assert row['state'] == 'completed' and row['attempts'] == 4
    assert not case.worker.once('tweet')
    assert len(case.server.calls) == 5  # Three failures and one successful pair
    assert len({child for child, _ in case.phase_attempts}) == 1
    assert_no_publication(case)


def test_sustained_outage_stops_without_new_task(outage):
    for attempt in range(1, 5):
        assert outage.worker.once('tweet')
        row = outage.store.get(outage.parent['job_id'])
        assert row['attempts'] == attempt and row['error_code'] == 'API_SERVER_ERROR'
        outage.clock[0] = row['next_run']
    assert row['state'] == 'failed' and not outage.worker.once('tweet')
    assert len(outage.server.calls) == 4
    assert_no_publication(outage)


def test_expired_before_wakeup_rejects_even_after_recovery(outage):
    assert outage.worker.once('tweet')
    outage.raise_phase = None
    outage.clock[0] += 7201
    assert outage.worker.once('tweet')
    row = outage.store.get(outage.parent['job_id'])
    assert row['error_code'] == 'OWNER_TWO_HOUR_WINDOW_EXPIRED'
    assert len(outage.server.calls) == 1
    assert_no_publication(outage)


@pytest.mark.parametrize('after,remaining,expected', [
    (900, 2000, ('retry_scheduled', 1880)),
    (1900, 2000, ('retry_scheduled', 1900)),
    (900, 900, ('failed', 0)),
    (100000, 7200, ('failed', 0)),
    (0, 90, ('retry_scheduled', 45)),
    (0, 8, ('failed', 0)),
])
def test_backoff_never_violates_deadline_or_retry_after(after, remaining, expected):
    error = HubError('API_SERVER_ERROR', retryable=True, retry_after=after)
    error.model_deadline = 1000 + remaining
    assert _model_retry('retry_scheduled', error, 3, 4, 1000) == expected


@pytest.mark.parametrize('status,code', [(401, 'AUTH_EXPIRED'), (403, 'PERMISSION_DENIED'),
                                         (429, 'API_RATE_LIMITED'), ('timeout', 'NETWORK_ERROR')])
def test_non_5xx_keeps_original_policy(outage, status, code, caplog):
    outage.raise_status = status
    assert outage.worker.once('tweet')
    row = outage.store.get(outage.parent['job_id'])
    assert row['error_code'] == code and 'tweet_model_outage' not in caplog.text
    assert len(outage.server.calls) == 1
    assert_no_publication(outage)


def test_publish_job_not_extended(runtime):
    settings, store = runtime
    def rejected(job):
        exc = HubError('API_SERVER_ERROR', retryable=True)
        exc.model_deadline = time.time()+3600
        raise exc
    key = store.enqueue('x', '910', 'tweet_machine_publish', 'tweet', {}, 'synthetic')
    worker = Worker(settings, store, {'tweet_machine_publish': rejected})
    assert worker.once('tweet')
    assert store.get(key)['next_run'] < time.time()+25
