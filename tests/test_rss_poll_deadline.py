"""Synthetic Atom service and a real scheduler, queue and SQLite poll ledger."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from types import SimpleNamespace

import pytest

from scheduler.service import DurableScheduler
from services.hub import rss_replay_discovery, youtube_monitor
from services.hub.db import Store
from services.hub.errors import HubError
from services.hub.youtube_access import AcquisitionAccess


START = 1_798_000_000
CHANNEL = 'UC' + 'a' * 22


def due(store):
    return store.query("SELECT next_due FROM schedules WHERE name='youtube_feed'")[0]['next_due']


def polls(store):
    return store.query("SELECT * FROM source_polls WHERE source_key=?", ('youtube-feed:' + CHANNEL,))


def queued(store):
    return store.query("SELECT * FROM jobs WHERE job_type='youtube_feed' AND state='pending'")


def claim(store):
    return store.claim('system', 180, 4, job_types=('youtube_feed',))


@pytest.fixture
def rss(runtime, monkeypatch):
    settings, store = runtime
    settings.config['sources'] = [{'youtube_channel_id': CHANNEL, 'x_handle': 'chise_tatsumaki'}]
    monkeypatch.setenv('HUB_CHISE_RSS_SINCE', '1')
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY', 'chise-v2')
    monitor = youtube_monitor.YouTubeMonitor(settings, store, None)
    case = SimpleNamespace(settings=settings, store=store, monitor=monitor, now=START,
                           lag=1, error='YOUTUBE_FEED_SERVER_ERROR', fetched=[], collected=[])
    monkeypatch.setattr(youtube_monitor, 'time', SimpleNamespace(time=lambda: case.now))

    def fetch(channel):
        assert channel == CHANNEL
        case.fetched.append(case.now)
        if case.error:
            case.now += case.lag
            raise HubError(case.error, retryable=case.error != 'YOUTUBE_FEED_NOT_FOUND')
        return {'channel_id': channel, 'videos': [], 'feed_sha256': '1'*64}, b'<feed/>'

    def collect(db, feed, cutoff, **kw):
        case.collected.append(feed)
        return {}

    monkeypatch.setattr(monitor.feed, 'fetch', fetch)
    monkeypatch.setattr(rss_replay_discovery, 'collect', collect)
    DurableScheduler(settings, store).tick(START)
    case.job = claim(store)
    assert case.job['source_platform'] == 'scheduler' and due(store) == START + 1800
    return case


@pytest.mark.parametrize('code', ['YOUTUBE_FEED_SERVER_ERROR', 'YOUTUBE_FEED_NETWORK_ERROR'])
@pytest.mark.parametrize('lag', [0, 0.96, 1, 40])
def test_cooldown_does_not_skip_an_extra_period(rss, code, lag):
    c = rss
    c.error, c.lag = code, lag
    other = c.store.query("SELECT * FROM schedules WHERE name!='youtube_feed' ORDER BY name")
    result = c.monitor.feeds(c.job)
    assert result['status'] == 'partial' and result['failures'][0]['error_code'] == code
    assert c.collected == [{'channel_id': CHANNEL, 'videos': []}]
    c.store.finish(c.job, 'completed', result=result)
    deadline = START + 1800 + lag
    assert polls(c.store)[0]['next_check_at'] == due(c.store) == deadline
    assert c.store.query("SELECT * FROM schedules WHERE name!='youtube_feed' ORDER BY name") == other
    # A fresh scheduler process and two competing ticks must honor the same due time.
    def tick(at):
        DurableScheduler(c.settings, Store(c.settings.db_path)).tick(at)

    tick(deadline - 1)
    assert queued(c.store) == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(tick, [deadline, deadline]))
    tick(deadline + 1)
    assert len(queued(c.store)) == 1
    next_job = claim(c.store)
    c.now, c.error = deadline + 1, None
    assert c.monitor.feeds(next_job)['status'] == 'ok'
    assert c.fetched == [START, deadline + 1]
    assert polls(c.store)[0]['next_check_at'] == 0
    assert due(c.store) == deadline + 1800


def test_never_shorten_postponed_schedule_or_create_a_missing_one(rss):
    with rss.store.transaction() as db:
        db.execute("UPDATE schedules SET next_due=? WHERE name='youtube_feed'", (START+9000,))
    rss.monitor.feeds(rss.job)
    assert due(rss.store) == START + 9000
    with rss.store.transaction() as db:
        db.execute("DELETE FROM schedules WHERE name='youtube_feed'")
    rss.now += 1801
    assert rss.monitor.feeds(rss.job)['status'] == 'partial'
    assert not rss.store.query("SELECT * FROM schedules WHERE name='youtube_feed'")


def test_already_queued_before_cooldown_stays_deferred(rss):
    # Simulate a tick that already exists when an older deployment's poll is loaded.
    rss.monitor._poll('youtube-feed:' + CHANNEL, error=rss.error, next_check=START+1)
    assert rss.monitor.feeds(rss.job)['status'] == 'deferred'
    assert rss.fetched == [] and len(rss.collected) == 1
    assert due(rss.store) == START+1800
    assert not queued(rss.store)


def test_poll_and_schedule_rollback_together(rss):
    with rss.store.transaction() as db:
        db.execute("""CREATE TRIGGER fail_alignment BEFORE UPDATE OF next_due ON schedules
                      WHEN OLD.name='youtube_feed'
                      BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='synthetic failure'):
        rss.monitor.feeds(rss.job)
    assert polls(rss.store) == [] and due(rss.store) == START + 1800


@pytest.mark.parametrize('code', ['YOUTUBE_FEED_ACCESS_REJECTED', 'YOUTUBE_FEED_RATE_LIMITED'])
def test_refusal_pauses_without_rescheduling(rss, code):
    rss.error = code
    with pytest.raises(HubError):
        rss.monitor.feeds(rss.job)
    assert AcquisitionAccess(rss.settings, rss.store).status()['manual_resume_required']
    rss.now += 3601
    assert rss.monitor.feeds(rss.job)['status'] == 'access_paused'
    assert due(rss.store) == START + 1800 and rss.fetched == [START]


def test_no_change_for_404_or_unscheduled_work(rss):
    rss.error = 'YOUTUBE_FEED_NOT_FOUND'
    rss.monitor.feeds(rss.job)
    assert polls(rss.store)[0]['next_check_at'] == rss.now + 86400
    assert due(rss.store) == START + 1800
    rss.error = 'YOUTUBE_FEED_NETWORK_ERROR'
    rss.now += 86401
    rss.monitor.feeds(dict(rss.job, source_platform='synthetic_acceptance'))
    assert due(rss.store) == START + 1800


def test_regular_multi_channel_mode_preserves_per_source_retry(rss, monkeypatch):
    monkeypatch.delenv('HUB_CHISE_RSS_SINCE')
    with pytest.raises(HubError, match='YOUTUBE_FEED_SERVER_ERROR'):
        rss.monitor.feeds(rss.job)
    assert polls(rss.store)[0]['next_check_at'] == 0
    assert due(rss.store) == START + 1800
