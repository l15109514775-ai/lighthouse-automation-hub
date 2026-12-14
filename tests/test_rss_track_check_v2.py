import json
import time
from types import SimpleNamespace

import pytest
from adapters.youtube_rss_replay import CHISE, SOURCE, player_error, project
from services.hub import rss_replay_discovery as discovery, rss_track_check_v2 as worker
from services.hub.errors import HubError
from services.hub.replay_fifo_v4 import ReplayFIFOV4


def test_login_and_antibot_are_different():
    assert player_error({'status':'LOGIN_REQUIRED','reason':'Please sign in to continue.'})=='YOUTUBE_RSS_SIGN_IN_REQUIRED'
    for message in ('Sign in to confirm you’re not a bot','Sign in to confirm your age','Private video',''):
        assert player_error({'status':'LOGIN_REQUIRED','reason':message})=='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'


@pytest.mark.parametrize('mode,outcome',[('public','success'),('dedicated','success'),('dedicated','missing_audio'),('dedicated','interrupted'),('dedicated','challenge'),('public','malformed')])
def test_once_only_admission(runtime,monkeypatch,mode,outcome):
    s,store=runtime;ReplayFIFOV4(s,store).initialize()
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    from datetime import datetime,timezone
    now=time.time();utc=lambda t: datetime.fromtimestamp(t,timezone.utc).isoformat()
    vid='ownedABC123'
    entry={'video_id':vid,'channel_id':CHISE,'published_at':utc(now-500)}
    feed={'channel_id':CHISE,'videos':[entry],'feed_sha256':'a'*64}
    proof={'version':SOURCE,'atom':entry,'feed_sha256':'a'*64,'watch_sha256':'b'*64,'checked_at':now,'playability':'OK',
           'video':{'videoId':vid,'channelId':CHISE,'title':'Sample','lengthSeconds':'120','isPrivate':False,'isLiveContent':True},
           'microformat':{'externalChannelId':CHISE,'isUnlisted':False,'publishDate':entry['published_at'],'lengthSeconds':'120',
           'liveBroadcastDetails':{'isLiveNow':False,'startTimestamp':utc(now-400),'endTimestamp':utc(now-280)}}}
    raw=project(proof)
    def observe(*args):
        if mode=='dedicated':raise HubError('YOUTUBE_RSS_SIGN_IN_REQUIRED',review=True)
        return 'ended',raw
    monkeypatch.setattr(discovery,'observe',observe)
    assert discovery.collect(store,feed,now-1000)=={'pending_'+mode:1}
    assert not store.query('select * from youtube_videos')
    jid=store.query("select job_id from jobs where job_type='rss_track_check_v2'")[0]['job_id']
    with store.transaction() as db:
        db.execute("update jobs set state='processing',lease_owner='fixture',lease_until=? where job_id=?",(now+600,jid))
        if outcome=='interrupted':db.execute("update replay_rss_candidates_v1 set state='checking_dedicated'")
    job=store.get(jid);calls=[]
    def probe(*args,**kwargs):
        calls.append(args[0][-2]);tracks=[{'kind':'video','format_id':'299','http':206,'checked_bytes':1024}]
        if outcome!='missing_audio':tracks.append({'kind':'audio','format_id':'140','http':206,'checked_bytes':1024})
        result={'ok':outcome!='challenge','error':'YOUTUBE_PLAYER_CHALLENGE','stage':'verified','mode':mode,'job_id':jid,'source_id':vid,
                'verified_watch':raw,'dedicated_session_loaded':mode=='dedicated','live_status':'was_live','tracks':tracks}
        return SimpleNamespace(returncode=0,stdout=b'[]' if outcome=='malformed' else json.dumps(result).encode())
    monkeypatch.setattr(worker.subprocess,'run',probe)
    if outcome=='success':
        assert worker.run(s,store,job)['candidate_state']=='ended'
        worker.run(s,store,job)
        assert len(store.query('select * from youtube_videos'))==1
    else:
        with pytest.raises(HubError):worker.run(s,store,job)
        with pytest.raises(HubError):worker.run(s,store,job)
        assert not store.query('select * from youtube_videos')
    if outcome=='challenge':
        assert store.query("select count(*) as n from audit where action='rss_track_check_rejected'")[0]['n']==1
    if outcome=='malformed':
        assert store.query('select state,error_code from replay_rss_candidates_v1')==[
            {'state':'held','error_code':'RSS_TRACK_RECEIPT_INVALID'}]
    assert calls==([] if outcome=='interrupted' else [mode])
    assert not discovery.collect(store,feed,now-1000).get('pending_'+mode)
    assert bool(store.query('select paused from youtube_acquisition_access')[0]['paused'])==(outcome=='challenge')


def test_public_post_live_wait_reuses_same_job_and_new_feed(runtime,monkeypatch):
    settings,store=runtime
    ReplayFIFOV4(settings,store).initialize()
    monkeypatch.setenv('HUB_RSS_TRACK_POLICY','chise-v2')
    old={'channel_id':CHISE,'video_id':'twelve34567','published_at':'2026-12-06T01:00:00Z'}
    feed={'channel_id':CHISE,'videos':[old],'feed_sha256':'a'*64}
    monkeypatch.setattr(discovery,'observe',lambda *_: ('ended',{'metadata':True}))
    assert discovery.collect(store,feed,0)=={'pending_public':1}
    job=store.query("select * from jobs where job_type='rss_track_check_v2'")[0]
    with store.transaction() as db:
        db.execute("update jobs set state='processing',attempts=1,lease_owner='owner',lease_until=? where job_id=?",(time.time()+180,job['job_id']))
    current=store.get(job['job_id'])
    monkeypatch.setattr(worker.subprocess,'run',lambda *args,**kw:SimpleNamespace(returncode=0,stdout=b'{"ok":false,"error":"YOUTUBE_NATURAL_POST_LIVE_NOT_READY"}'))
    outcome=worker.run(settings,store,current)
    assert outcome['candidate_state']=='waiting_for_processing'
    store.finish(current,'completed',result=outcome)
    feed.update(videos=[dict(old,published_at='2026-12-06T10:00:00Z')],feed_sha256='b'*64)
    assert discovery.collect(store,feed,0)=={}
    with store.transaction() as db:db.execute('update replay_rss_candidates_v1 set next_check=0')
    assert discovery.collect(store,feed,0)=={'pending_public':1}
    assert store.get(job['job_id'])['attempts']==1
    assert store.query("select feed_sha from replay_rss_candidates_v1")[0]['feed_sha']=='b'*64
    assert len(store.query("select * from jobs where job_type='rss_track_check_v2'"))==1


def test_duration_discrepancy_needs_two_track_families():
    from adapters.youtube_rss_replay import verify_duration
    v={'lengthSeconds':'13051'}
    m={'lengthSeconds':'13052'}
    proof={'track_ms':{'video':[13050999],'audio':[13051076]}}
    verify_duration(proof,v,m)
    for tracks in ({},{'audio':[13051076]},{'video':[13051999],'audio':[13051076]}):
        with pytest.raises(HubError):verify_duration({'track_ms':tracks},v,m)
    with pytest.raises(HubError):verify_duration(proof,v,{'lengthSeconds':'13053'})
