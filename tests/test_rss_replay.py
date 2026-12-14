from copy import deepcopy
import pytest

from adapters.youtube_feed import parse_feed
from adapters.youtube_rss_replay import CHISE, SOURCE, project, trusted
from services.hub.errors import HubError


def test_short_feed_channel_requires_corroborating_links():
    short=CHISE[2:]
    raw=f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
    <id>yt:channel:{short}</id><yt:channelId>{short}</yt:channelId>
    <link rel="alternate" href="https://www.youtube.com/channel/{CHISE}"/></feed>""".encode()
    assert parse_feed(raw,CHISE)['channel_id']==CHISE
    with pytest.raises(HubError):
        parse_feed(raw.replace(b'/channel/UC',b'/channel/XX'),CHISE)


def test_ended_evidence_and_source_identity():
    published='2026-12-06T00:00:00+00:00'
    vid='abcdefgh123'
    v={'videoId':vid,'channelId':CHISE,'lengthSeconds':'310','title':'Example',
       'isPrivate':False,'isLiveContent':True}
    m={'externalChannelId':CHISE,'lengthSeconds':'310','isUnlisted':False,'publishDate':published,
       'liveBroadcastDetails':{'startTimestamp':published,'endTimestamp':'2026-12-06T00:06:00Z','isLiveNow':False}}
    proof={'version':SOURCE,'atom':{'channel_id':CHISE,'video_id':vid,'published_at':published},
           'feed_sha256':'a'*64,'watch_sha256':'b'*64,'checked_at':1800000000,'video':v,'microformat':m,'playability':'OK'}
    raw=project(proof)
    assert trusted(SOURCE,raw)
    assert not trusted('youtube-data-v3-official',raw)
    altered=deepcopy(raw);altered['contentDetails']['duration']='PT900S'
    assert not trusted(SOURCE,altered)
    for group,field,value in [('video','isPrivate',True),('video','isLiveContent',False),
                              ('microformat','isUnlisted',True),('microformat','externalChannelId','different')]:
        modified=deepcopy(proof);modified[group][field]=value
        with pytest.raises(HubError):project(modified)
    m['liveBroadcastDetails']['isLiveNow']=True
    with pytest.raises(HubError):project(proof)



def test_atom_replay_reuses_fifo_and_deduplicates(runtime,monkeypatch):
    from test_replay_fifo_v4 import fifo as fixture
    from services.hub import rss_replay_discovery as discovery
    from datetime import datetime,timezone
    from services.hub.replay_fifo_v4 import PLAN_JOB
    f=fixture.__wrapped__(runtime)
    from adapters import youtube_rss_replay
    channel=f.p['allowed_channel_ids'][0]
    monkeypatch.setattr(youtube_rss_replay,'CHISE',channel)
    monkeypatch.setattr(discovery,'CHISE',channel)
    f.q.initialize()
    now=f.clock[0]
    utc=lambda t:datetime.fromtimestamp(t,timezone.utc).isoformat()
    ident='owned000001'
    entry={'video_id':ident,'channel_id':channel,'published_at':utc(now-60),'title':'test'}
    feed={'channel_id':channel,'videos':[entry],'feed_sha256':'a'*64}
    def verified(a,sha):
        proof={'version':SOURCE,'atom':a,'feed_sha256':sha,'watch_sha256':'b'*64,'checked_at':now,
               'playability':'OK','video':{'videoId':ident,'channelId':channel,'title':'test','lengthSeconds':'100','isPrivate':False,'isLiveContent':True},
               'microformat':{'externalChannelId':channel,'publishDate':a['published_at'],'lengthSeconds':'100','isUnlisted':False,
                'liveBroadcastDetails':{'isLiveNow':False,'startTimestamp':utc(now-120),'endTimestamp':utc(now-20)}}}
        return 'ended',project(proof)
    monkeypatch.setattr(discovery,'observe',verified)
    assert discovery.collect(f.db,feed,now-86400)=={'ended':1}
    assert len(f.q.register_all_observed()['registered'])==1
    assert discovery.collect(f.db,feed,now-86400)=={}
    assert f.q.register_all_observed()['registered']==[]
    from test_replay_fifo_v4 import plan_one, inventory_fixture
    _,info=inventory_fixture()
    info.update(id=ident,channel_id=channel,duration=100)
    plan=plan_one(f,{ident:info})
    assert plan['job_type']==PLAN_JOB and plan['payload']['source_api']==SOURCE
    dispatch=f.q.enqueue_download_tick(f.handlers,f.whole,free_bytes=10**15)
    assert len(dispatch['created'])==1
    download=f.db.get(dispatch['created'][0])
    assert download['payload']['source_api']==SOURCE and download['source_id']==ident
    assert f.q.enqueue_download_tick(f.handlers,f.whole,free_bytes=10**15)['created']==[]
    assert f.db.query('SELECT last_api_check FROM youtube_videos')[0]['last_api_check'] is None
