from copy import deepcopy
from pathlib import Path
import time
import uuid

import httpx
import pytest
from test_x_official_relations_v2 import relations, capture, POLICY
from test_observer_snapshot_v1 import owned, collect, NOW
from services.hub.machine_tweets_api import official_reference_graph
from services.hub.errors import HubError
from services.hub.worker import Worker


@pytest.mark.parametrize('animated',[False,True])
def test_complete_nested_quote_roundtrip(relations, monkeypatch, animated):
    settings, store, server, adapter, job, ledger = relations
    server.quote['referenced_tweets'] = [{'type': 'quoted', 'id': '600'}]
    server.photos=animated
    original = type(server).__call__

    def reply(self, request):
        if request.url.path == '/2/tweets/600':
            self.calls.append(request.url.path)
            origin = dict(self.quote, id='600', edit_history_tweet_ids=['600'], referenced_tweets=[])
            includes={'users':[self.other]}
            if animated:
                origin['attachments']={'media_keys':['3_gif']}
                includes['media']=[dict(media_key='3_gif',type='animated_gif',width=1500,height=1500)]
            return httpx.Response(200, json={'data': origin, 'includes':includes})
        return original(self, request)

    monkeypatch.setattr(type(server), '__call__', reply)
    result = capture(relations, expand_quote=True)
    assert server.calls.count('/2/tweets/600') == 1
    record, = result['records']
    assert [n['role'] for n in record['nodes']] == ['post','parent','quote','quote_origin']
    bound = ledger.ingest_official(job,record,POLICY,downloader=server.download)
    rebuilt = ledger.assess_official(store.get(bound['job_id']),source_version=record['version'])
    assert official_reference_graph(rebuilt)['expansion']['max_depth'] == 2
    if animated:
        origin=rebuilt['nodes'][-1]
        assert origin['source']['animated_context']['content_included'] is False
        assert origin['media']==[] and origin['source']['source_media_count']==1
        assert len(rebuilt['nodes'][-2]['media'])==1
    changed = deepcopy(rebuilt)
    changed['nodes'][0]['source']['reference_context']['relations'][-1]['post_id'] = '601'
    with pytest.raises(HubError, match='MACHINE_OFFICIAL_REFERENCE_GRAPH_INVALID'):
        official_reference_graph(changed)


@pytest.mark.parametrize('count',[5,8,9])
def test_all_photos_or_stop(relations, count):
    settings, store, server, adapter, job, ledger = relations

    def media(body, post, role):
        if role == 'quote':
            keys = ['3_' + str(i) for i in range(count)]
            post['attachments'] = {'media_keys':keys}
            body['includes']['media'] = [dict(media_key=k, type='photo', width=8, height=6,
                url=f'https://pbs.twimg.com/media/Owned_{k}.png') for k in keys]

    server.media = media
    response = capture(relations,expand_quote=True)
    if count > 8:
        assert not response['records'] and response['rejected_posts'][0]['error_code']=='X_MEDIA_KEYS_INVALID'
    else:
        assert len(response['records'][0]['nodes'][-1]['media'])==count


@pytest.mark.parametrize('role',['parent','quote'])
def test_cycle_and_nested_reply_rejected(relations,role):
    server=relations[2]
    getattr(server,role)['referenced_tweets']=[{'type':'quoted','id':'900'}]
    response=capture(relations,expand_quote=True)
    assert not response['records'] and response['rejected_posts'][0]['error_code']=='X_NESTED_REFERENCE_UNSUPPORTED'
    assert '/2/tweets/900' not in server.calls


def test_scoped_parser_alert_then_successor(owned):
    db=owned['db']
    key=str(uuid.uuid4())
    db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (key,'x','910','x_official_cached_reparse_v1','tweet','failed','source_parse_blocked',0,
         'X_MEDIA_KEYS_INVALID',NOW-40,NOW-40,None,POLICY+':source-4','{}','{}'))
    from test_observer_incidents import incidents
    snap=collect(owned)
    assert key in [x['job_id'] for x in snap['failures']]
    issue,=[i for i in incidents(snap,'job') if i.get('job_id')==key]
    assert issue['code']=='X_MEDIA_KEYS_INVALID' and '图片' in issue['summary']
    db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()),'x','910','tweet_process','tweet','completed','done',1,
         None,NOW-30,NOW-20,'991',POLICY+':source-4','{}','{}'))
    assert key not in [x['job_id'] for x in collect(owned)['failures']]


def test_last_scheduled_model_retry_delayed_not_multiplied(runtime):
    settings,store=runtime
    settings.config['max_attempts']=4
    def unavailable(job):
        raise HubError('API_SERVER_ERROR',retryable=True)
    key=store.enqueue('x','911','tweet_process','tweet',{},POLICY)
    worker=Worker(settings,store,{'tweet_process':unavailable})
    for i in range(1,5):
        before=time.time()
        assert worker.once('tweet')
        row=store.get(key)
        assert row['attempts']==i
        if i==3:
            assert row['next_run']>=before+600 and row['state']=='retry_scheduled'
        if i<4:
            with store.transaction() as db:
                db.execute('UPDATE jobs SET next_run=0 WHERE job_id=?',(key,))
    assert store.get(key)['state']=='failed' and not worker.once('tweet')

def test_render_complete_overlay(tmp_path):
    import os
    import subprocess
    root=Path(__file__).resolve().parents[1]
    env={**os.environ,'TEST_EXTENDED_GRAPH':'1','PLAYWRIGHT_BROWSERS_PATH':str(root/'compositor/runtime/browsers')}
    subprocess.run(['node',str(root/'tests/official_api_relations_render_fixture.mjs'),str(tmp_path/'multi')],
        cwd=root,env=env,check=True,timeout=200)


@pytest.mark.parametrize('style',['openai_responses','chat_completions'])
def test_caption_correction_keeps_blind_qa(style):
    from services.hub.model_contract import V7, V9, payload_for
    src={'post':{'text':'威嚇する','id':'123'},'author':{'name':'A','username':'example'}}
    def make(phase,contract):
        return payload_for(phase,src,None if phase=='translation' else '摆出威吓姿势的',
                           style,'fixture',2000,contract=contract)
    assert make('quality',V7)==make('quality',V9)
    assert '威吓姿势' in str(make('translation',V9))
    with pytest.raises(HubError,match='MODEL_REVISION_LIMIT_REACHED'):
        payload_for('translation',src,None,style,'fixture',2000,contract=V9,revision={})


def test_no_animation_recheck_from_untrusted_result(runtime):
    from services.hub.machine_tweets_api import MachineTweetsAPIReference
    settings,store=runtime
    machine=MachineTweetsAPIReference(settings,store)
    parent={'job_id':str(uuid.uuid4()),'source_id':'910',
            'result':{'animation_correction_v9':str(uuid.uuid4())}}
    with pytest.raises(HubError,match='MODEL_ANIMATION_CORRECTION_SCOPE_INVALID'):
        machine.model_node(parent,{'role':'quote_origin','source':{'animated_context':{}}})


def test_direct_animation_still_blocked(relations):
    def animated(body,post,role):
        if role=='quote':
            post['attachments']={'media_keys':['3_gif']}
            body['includes']['media']=[dict(media_key='3_gif',type='animated_gif',width=1500,height=1500)]
    relations[2].media=animated
    response=capture(relations,expand_quote=True)
    assert not response['records']
    assert response['rejected_posts'][0]['error_code']=='X_MEDIA_TYPE_OR_SOURCE_UNVERIFIED'
