"""Held source revision, synthetic database and receipts only."""
from datetime import datetime,timezone
import time,json
import pytest
from adapters.youtube_rss_replay import CHISE,SOURCE,project
from services.hub.rss_held_revision import refresh_held,accept_verified_revision
from services.hub.rss_replay_discovery import collect
from services.hub.replay_fifo_v4 import ReplayFIFOV4
from services.hub.errors import HubError

VID='fixture0315'
def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()

@pytest.fixture
def held(runtime,monkeypatch):
    settings,store=runtime
    ReplayFIFOV4(settings,store).initialize()
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    now=time.time()
    old=dict(video_id=VID,channel_id=CHISE,source_api='youtube-official-atom',state='unknown',
             title='test',url='https://www.youtube.com/watch?v='+VID,published_at=iso(now-500))
    with store.transaction() as db:
        db.execute('CREATE TABLE replay_rss_candidates_v1(video_id TEXT PRIMARY KEY,entry TEXT,feed_sha TEXT,state TEXT,next_check REAL,error_code TEXT)')
        db.execute("insert into replay_rss_candidates_v1 values(?,?,?,'held',0,'YOUTUBE_RSS_PLAYER_UNKNOWN')",
                   (VID,json.dumps(old),'a'*64))
    return store,old,dict(old,published_at=iso(now-60),title='archived')

def test_refresh_never_unholds_or_queues(held):
    store,old,new=held
    feed=dict(channel_id=CHISE,videos=[new],feed_sha256='b'*64)
    assert collect(store,feed,0)==collect(store,feed,0)=={}
    row=store.query('select * from replay_rss_candidates_v1')[0]
    assert row['state']=='held' and row['error_code']=='YOUTUBE_RSS_PLAYER_UNKNOWN'
    assert row['next_check']==0 and json.loads(row['entry'])==new and row['feed_sha']=='b'*64
    audit=store.query('select outcome from audit')
    assert len(audit)==1 and json.loads(audit[0]['outcome'])['previous']==old
    assert not store.query('select * from jobs')

@pytest.mark.parametrize('change',[dict(channel_id='other'),dict(video_id='different01'),dict(url='invalid'),
    dict(source_api='other'),dict(published_at=iso(1)),dict(published_at=iso(time.time()+86400)),dict(title='')])
def test_reject_bad_identity(held,change):
    store,old,new=held
    with store.transaction() as db:
        assert not refresh_held(db,dict(new,**change),'b'*64)
    assert json.loads(store.query('select entry from replay_rss_candidates_v1')[0]['entry'])==old
    assert not store.query('select * from audit')

@pytest.mark.parametrize('case',['ok','stale','missing','conflict','challenge','paused','old_receipt','time_mismatch','duration_mismatch'])
def test_admission_requires_current_verified_pair(held,case):
    store,old,new=held
    with store.transaction() as db:
        assert refresh_held(db,new,'b'*64)
    now=time.time()
    proof=dict(version=SOURCE,atom=new,feed_sha256='b'*64,watch_sha256='c'*64,checked_at=now,
        playability='OK',video=dict(videoId=VID,channelId=CHISE,title='test',isPrivate=False,isLiveContent=True,lengthSeconds='100'),
        microformat=dict(externalChannelId=CHISE,isUnlisted=False,publishDate=new['published_at'],lengthSeconds='101',
            liveBroadcastDetails=dict(isLiveNow=False,startTimestamp=iso(now-800),endTimestamp=iso(now-700))),
        track_ms={'video':[100200],'audio':[100234]})
    if case=='stale':proof['checked_at']=now-500
    if case=='old_receipt':proof['feed_sha256']='a'*64
    receipt=dict(job_id='owned',source_id=VID,live_status='was_live',mode='dedicated',stage='verified',
        verified_watch=project(proof),ok=True,dedicated_session_loaded=True,challenge_prompt=False,
        human_verification=False,initial_status='OK',tracks=[dict(kind=k,http=206,checked_bytes=1024,format_id=n)
        for k,n in [('video','299'),('audio','140')]])
    if case=='missing':receipt['tracks'].pop()
    if case=='challenge':receipt['challenge_prompt']=True
    if case=='time_mismatch':proof['microformat']['publishDate']=old['published_at']
    if case=='duration_mismatch':proof['track_ms']['audio']=[101200]
    if case=='conflict':store.enqueue('youtube',VID,'existing','video',{},'test')
    if case=='paused':
        with store.transaction() as db:db.execute('update youtube_acquisition_access set paused=1')
    def accept():
        with store.transaction() as db:accept_verified_revision(db,VID,'owned',receipt)
    if case=='ok':
        accept()
        with pytest.raises(HubError):accept()
        assert store.query('select video_id,state from youtube_videos')==[dict(video_id=VID,state='ended')]
        assert not store.query('select * from jobs')
    else:
        with pytest.raises(HubError):accept()
        assert not store.query('select * from youtube_videos')
    assert store.query('select state from replay_rss_candidates_v1')[0]['state']==('ended' if case=='ok' else 'held')
    assert not store.query('select * from replay_fifo_v4')
