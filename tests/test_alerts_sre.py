"""Alert regression: production-shaped SQLite, Docker CLI and operating mode, zero external calls."""
from pathlib import Path
import json,time
from services.hub.maintenance import Maintenance
from services.hub.discovery_health import youtube_discovery_health
from test_host_monitor_publisher import execute


def test_exited_compose_oneoff_is_not_a_permanent_service_failure(tmp_path,monkeypatch):
    ids=['a'*12,'b'*12,'c'*12]
    def docker(args,**kwargs):
        if args[1]=='ps':
            return '\n'.join(ids) if 'label=com.docker.compose.project=lighthouse-hub' in args else ''
        assert 'com.docker.compose.oneoff' in args[3] and 'Env' not in args[3]
        return {ids[0]:'/prior|exited|0|0|unhealthy|retired_once',
                ids[1]:'/required|exited|1|0|unhealthy',
                ids[2]:'/active|running|0|0|healthy'}[args[-1]]
    execute(tmp_path,monkeypatch,docker)
    data=json.loads((tmp_path/'data/host-status.json').read_bytes())
    assert [x['name'] for x in data['containers']]==['required','active']


def test_stall_gate_is_scoped_to_due_acquisition_jobs(runtime, monkeypatch):
    s,db=runtime
    monkeypatch.delenv('HUB_CHISE_RSS_SINCE',raising=False)
    monkeypatch.setattr('services.hub.events.Events.dispatch',lambda self: [])
    monitor=Maintenance(s,db)
    ident=db.enqueue('maintenance','owned-id:public','rss_track_check_v2','video',{},'replay-fifo-v4')
    now=time.time()
    with db.transaction() as con:
        con.execute("UPDATE jobs SET created_at=?,updated_at=?,next_run=?,state='retry_scheduled' WHERE job_id=?",
                    (now-86400,now-85000,now+100,ident))
    def alerts():
        monitor.monitor({})
        return [json.loads(r['data']) for r in db.query("SELECT data FROM events WHERE name='pipeline.stalled'")
                if json.loads(r['data']).get('queue')=='video']
    assert not alerts()
    with db.transaction() as con:
        con.execute("UPDATE jobs SET next_run=0 WHERE job_id=?",(ident,))
        con.execute("UPDATE youtube_acquisition_access SET paused=1 WHERE singleton=1")
    assert not alerts()
    pub=db.enqueue('youtube','owned-id','replay_part_publish_v5_p01','video',{},'replay-parts-v5')
    with db.transaction() as con:
        con.execute("UPDATE jobs SET created_at=?,updated_at=? WHERE job_id=?",(now-8000,now-8000,pub))
    assert alerts()==[{'queue':'video','code':'QUEUE_OVERDUE'}]
    assert len(alerts())==1


def test_rss_is_governed_by_receipt_not_retired_api_or_completed_tick(runtime,monkeypatch):
    settings,db=runtime
    monkeypatch.setenv('HUB_CHISE_RSS_SINCE','100')
    channel=settings.config['sources'][0];channel['x_handle']='chise_tatsumaki'
    now=100000
    with db.transaction() as con:
        for key,code in [('youtube-live:','PERMISSION_DENIED'),('youtube-feed:',None)]:
            con.execute('INSERT INTO source_polls(source_key,checked_at,last_success_at,error_code) VALUES(?,?,?,?)',
                        (key+channel['youtube_channel_id'],now-10,now-20,code))
    def read(): return youtube_discovery_health(settings,db,now=now)
    assert read()['ready'] and read()['mode']=='rss'
    with db.transaction() as con:
        con.execute("UPDATE source_polls SET last_success_at=? WHERE source_key LIKE 'youtube-feed:%'",(now-3700,))
    assert read()['code']=='YOUTUBE_DISCOVERY_OBSERVATION_STALE'
    with db.transaction() as con:
        con.execute("UPDATE source_polls SET error_code='YOUTUBE_FEED_SERVER_ERROR' WHERE source_key LIKE 'youtube-feed:%'")
    assert read()['channels'][0]['error_code']=='YOUTUBE_FEED_SERVER_ERROR'
    with db.transaction() as con:
        con.execute("UPDATE youtube_acquisition_access SET paused=1 WHERE singleton=1")
    assert read()['state']=='access_paused' and not read()['attention_required']
