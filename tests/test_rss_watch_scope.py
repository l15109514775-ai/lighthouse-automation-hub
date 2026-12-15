"""Synthetic RSS and player responses. No real login, HTTP, media or publishing."""
import json
import time
from datetime import datetime,timezone
import pytest
from adapters import youtube_rss_replay as rss
from services.hub import rss_replay_discovery as discovery
from services.hub.config import Settings


@pytest.fixture
def feed(runtime,monkeypatch):
    settings,store=runtime
    # System image reads only the FIFO key. Its writer lives in the video image.
    with store.transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS replay_fifo_v4(source_id TEXT PRIMARY KEY)')
    monkeypatch.setattr(Settings,'load',lambda:settings)
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    published=datetime.fromtimestamp(time.time()-500,timezone.utc).isoformat()
    videos=[dict(video_id='sample_%04d'%i,channel_id=rss.CHISE,published_at=published) for i in (1,2)]
    return store,dict(videos=videos,channel_id=rss.CHISE,feed_sha256='c'*64)


def simulate(monkeypatch,*responses):
    calls=[]
    class Response:
        def getheader(self,key):
            assert key=='Retry-After'
            return '7200'
        def close(self):
            pass
        def read(self,n):
            return b'var ytInitialPlayerResponse = '+json.dumps({'playabilityStatus':self.payload}).encode()
    def open_fake(url,domains,*,headers):
        assert headers is None
        value=responses[len(calls)]
        calls.append(url.split('=')[-1])
        r=Response()
        r.payload=value
        r.status=value if type(value) is int else 200
        return r,r
    monkeypatch.setattr(rss,'open_request',open_fake)
    return calls


@pytest.mark.parametrize('status,reason,code',[
    ('LOGIN_REQUIRED','Private video','ITEM_PRIVATE'),
    ('UNPLAYABLE','Members-only content','ITEM_MEMBERS_ONLY'),
    ('LOGIN_REQUIRED','Sign in to confirm your age','ITEM_AGE'),
    ('UNPLAYABLE','Not available in your country','ITEM_REGION'),
    ('ERROR','Video unavailable','ITEM_UNAVAILABLE'),
    ('UNPLAYABLE','Unknown error','ITEM_UNPLAYABLE'),
    ('LOGIN_REQUIRED','unexpected prompt','PLAYER_UNKNOWN'),
    ('ERROR','opaque server message','PLAYER_UNKNOWN'),
    ('UNTRUSTED','opaque server message','PLAYER_UNKNOWN'),
])
def test_local_decision_keeps_next_candidate_and_does_not_immediately_repeat(feed,monkeypatch,status,reason,code):
    store,items=feed
    secret='diagnostic-marker-should-never-be-stored'
    calls=simulate(monkeypatch,dict(status=status,reason=reason,messages=[secret]),
                   dict(status='LOGIN_REQUIRED',reason='Please sign in to continue.'))
    delayed=(status=='ERROR' and code=='PLAYER_UNKNOWN')
    decision='retry' if delayed else 'held'
    assert discovery.collect(store,items,0)=={decision:1,'pending_dedicated':1}
    assert discovery.collect(store,items,0)=={}
    assert calls==['sample_0001','sample_0002']
    assert store.query('select paused from youtube_acquisition_access')==[{'paused':0}]
    assert store.query("select error_code from replay_rss_candidates_v1 where state=?",(decision,))==[
        {'error_code':discovery.RECHECK_PENDING if delayed else 'YOUTUBE_RSS_'+code}]
    assert store.query("select source_id from jobs where job_type='rss_track_check_v2'")==[
        {'source_id':'sample_0002:dedicated'}]
    audit=store.query("select outcome from audit where action='rss_watch_decision_v1' order by seq")
    assert len(audit)==2
    assert json.loads(audit[0]['outcome'])['code']=='YOUTUBE_RSS_'+code
    assert json.loads(audit[0]['outcome'])['decision']==decision
    if status=='UNTRUSTED':assert status not in str(audit)
    assert secret not in str(audit) and secret not in str(store.query('select data from events'))
    assert all(json.loads(r['outcome'])['scope']=='candidate' for r in audit)
    assert not store.query('select * from publications')


@pytest.mark.parametrize('reply,code',[
    (dict(status='LOGIN_REQUIRED',reason='Sign in to confirm you’re not a bot'),'YOUTUBE_PLAYER_CHALLENGE'),
    (dict(status='LOGIN_REQUIRED',reason='Sign in',errorScreen={'subreason':'CAPTCHA'}),'YOUTUBE_PLAYER_CHALLENGE'),
    (dict(status='ERROR',reason='检测到异常流量'),'YOUTUBE_PLAYER_CHALLENGE'),
    (dict(status='UNPLAYABLE',reason='Video unavailable: access denied'),'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'),
    (dict(status='LOGIN_REQUIRED',reason='Please verify your identity'),'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'),
    (dict(status='UNPLAYABLE',reason='Too many requests'),'YOUTUBE_DOWNLOAD_RATE_LIMITED'),
    (401,'YOUTUBE_RSS_WATCH_HTTP_401'),(403,'YOUTUBE_RSS_WATCH_HTTP_403'),(429,'YOUTUBE_RSS_WATCH_HTTP_429')])
def test_global_rejection_is_persistent_and_stops_current_batch(feed,monkeypatch,reply,code):
    store,items=feed
    start=time.time()
    calls=simulate(monkeypatch,reply)
    assert discovery.collect(store,items,0)=={'held':1}
    assert discovery.collect(store,items,0)=={'access_paused':1}
    assert calls==['sample_0001'] and not store.query('select * from jobs')
    row=store.query('select * from youtube_acquisition_access')[0]
    assert row['paused']==1 and row['error_code']==rss.gate_code(code)
    if reply==429:assert row['not_before']>=start+7199
    audit=json.loads(store.query("select outcome from audit where action='rss_watch_decision_v1'")[0]['outcome'])
    assert audit['scope']=='acquisition' and audit['code']==code


def test_upcoming_does_not_block_or_charge(feed,monkeypatch):
    store,items=feed
    calls=simulate(monkeypatch,dict(status='LIVE_STREAM_OFFLINE'),dict(status='LOGIN_REQUIRED',reason='登录'))
    assert discovery.collect(store,items,0)=={'upcoming':1,'held':1}
    assert len(calls)==2 and not store.query('select * from jobs')
    assert store.query('select paused from youtube_acquisition_access')==[{'paused':0}]


def test_held_feed_revision_never_reopens_or_contacts_player(feed,monkeypatch):
    store,items=feed
    items['videos']=items['videos'][:1]
    item=items['videos'][0]
    item.update(title='Live',url='https://www.youtube.com/watch?v='+item['video_id'],
                state='unknown',source_api='youtube-official-atom')
    calls=simulate(monkeypatch,dict(status='LOGIN_REQUIRED',reason='Ambiguous'))
    assert discovery.collect(store,items,0)=={'held':1}
    old=store.query('select * from replay_rss_candidates_v1')[0]
    item.update(title='Replay',published_at=datetime.fromtimestamp(time.time()-100,timezone.utc).isoformat())
    items['feed_sha256']='f'*64
    assert discovery.collect(store,items,0)==discovery.collect(store,items,0)=={}
    current=store.query('select * from replay_rss_candidates_v1')[0]
    assert (current['state'],current['error_code'],current['next_check'])==(
        'held',old['error_code'],old['next_check'])
    assert json.loads(current['entry'])==item and current['feed_sha']==items['feed_sha256']
    assert calls==[item['video_id']] and not store.query('select * from jobs')
    records=store.query("select outcome from audit where action='rss_held_entry_updated_v1'")
    assert len(records)==1 and json.loads(records[0]['outcome'])['previous']==json.loads(old['entry'])
