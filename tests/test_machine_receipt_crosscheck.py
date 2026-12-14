"""Independent invalidation cases for legacy publication receipts."""
import time
import pytest
from test_machine_receipt_recovery import pair, recover
from services.hub.machine_tweets import MachineTweets,VERSION
from services.hub.db import encode
from services.hub.errors import HubError

@pytest.mark.parametrize('generation',['source-1','source-1001','source-9999'])
def test_invalid_generation_does_not_complete(pair,generation):
 settings,store,parent,child=pair
 with store.transaction() as db:
  db.execute("UPDATE jobs SET policy_version=? WHERE job_id=?",(VERSION+':'+generation,parent))
 assert recover(store)==1
 assert store.get(child)['state']=='awaiting_review'

def test_dispatch_cannot_succeed_on_unknown_return(pair,monkeypatch):
 settings,store,parent,child=pair
 service=MachineTweets(settings,store)
 monkeypatch.setattr(service,'_snapshot',lambda x:(store.get(parent),{}))
 monkeypatch.setattr('services.hub.web_publish.run_machine_tweet',lambda *args:{'state':'unknown','external_id':None})
 with pytest.raises(HubError):
  service.dispatch(store.get(child))

def test_conflicting_result_in_child_does_not_get_overwritten(pair):
 settings,store,parent,child=pair
 with store.transaction() as db:
  db.execute("UPDATE jobs SET result=? WHERE job_id=?",(encode({'parent_job_id':'not-parent','reconciled_result':{'state':'completed','external_id':'456','url':'https://t.bilibili.com/456'}}),child))
 assert recover(store)==1
 assert store.get(child)['state']=='awaiting_review'

def test_missing_weak_parent_evidence_fails_closed(pair):
 settings,store,parent,child=pair
 with store.transaction() as db:
  db.execute("UPDATE jobs SET result=json_set(result,'$.website_publication_evidence.file','/tmp/unrelated','$.website_publication_evidence.observer','untrusted') WHERE job_id=?",(parent,))
 assert recover(store)==1
 assert store.get(child)['state']=='awaiting_review'


def test_incompatible_parent_source_payload_never_completes(pair):
 settings,store,parent,child=pair
 with store.transaction() as db:
  db.execute("UPDATE jobs SET payload=? WHERE job_id=?",(encode({'post':{'id':'9876543'},'url':'https://x.com/owned/status/9876543'}),parent))
 assert recover(store)==1
 assert store.get(child)['state']=='awaiting_review'


def test_completed_row_cannot_bypass_child_manifest_match(pair,monkeypatch):
 settings,store,parent,child=pair
 service=MachineTweets(settings,store)
 monkeypatch.setattr(service,'_snapshot',lambda x:(store.get(parent),{}))
 with store.transaction() as db:
  db.execute("UPDATE jobs SET result=json_set(result,'$.machine_dispatch_job_id','other-child') WHERE job_id=?",(parent,))
 class Waiter:
  def __enter__(self):return self
  def __exit__(self,*args):pass
 monkeypatch.setattr('services.hub.web_publish.resource_guard',lambda *a:Waiter())
 monkeypatch.setattr('services.hub.machine_routes.machine_service',lambda *args:service)
 with pytest.raises(HubError):
  service.dispatch(store.get(child))


@pytest.mark.parametrize('version,kind',[
 ('machine-tweet-v1','dynamic_website_machine_v1'),
 ('machine-tweet-v2','dynamic_website_machine_v2'),
 ('machine-tweet-v3-api','dynamic_website_machine_v3_api'),
 ('machine-tweet-v4-api-relations','dynamic_website_machine_v4_api_relations'),
])
@pytest.mark.parametrize('suffix',['',':source-2',':source-1000'])
def test_historical_production_receipt_shape(runtime,version,kind,suffix):
 from services.hub.source_receipts import digest
 settings,store=runtime
 pid='1234567'
 parent=store.enqueue('x',pid,'tweet_process','tweet',{'post':{'id':pid},'url':'https://x.com/owned/status/'+pid},version+suffix)
 child=store.enqueue('machine_web',parent,'tweet_machine_publish','tweet',{'parent_job_id':parent,'version':version,'manifest_sha256':'a'*64},version)
 account='site_uid:1000000000000000'
 key=digest(['bilibili','x',pid,account,kind])
 result={'machine_dispatch_job_id':child,'machine_web':{'manifest_sha256':'a'*64,'policy':version,'state':'completed','external_publish_id':'123','external_url':'https://t.bilibili.com/123'},
         'publication':{'transport':'website_ui','policy':version,'state':'completed','external_id':'123','url':'https://t.bilibili.com/123','human_review':False},
         'website_publication_evidence':{'sha256':'b'*64,'observer':'server_browser_ui','file':str(settings.root/'media'/parent/'website-attempts'/'11111111-1111-4111-8111-111111111111'/'result.json')}}
 with store.transaction() as db:
  db.execute("UPDATE jobs SET state='completed',stage='machine_publication_visible',external_publish_id='123',result=? WHERE job_id=?",(encode(result),parent))
  db.execute("UPDATE jobs SET state='processing',lease_owner='lost',lease_until=1,attempts=3 WHERE job_id=?",(child,))
  db.execute("INSERT INTO publications VALUES(?,?,?,?,?,?,?,?,?,?,?)",(key,parent,'bilibili','x',pid,account,kind,'completed','123','https://t.bilibili.com/123',time.time()))
 assert recover(store)==1 and recover(store)==0
 assert store.get(child)['state']=='completed'
 assert len(store.query('SELECT * FROM publications'))==1
