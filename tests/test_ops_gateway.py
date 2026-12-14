"""In-process ASGI checks. Only synthetic incidents and mock event callbacks."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import threading
import sys
import time
from types import SimpleNamespace
import warnings

import pytest
with warnings.catch_warnings():
    warnings.simplefilter('ignore',DeprecationWarning)
    from starlette.testclient import TestClient

from services.hub import ops_gateway as gateway


CHANNEL = 'a3'*32
ID = 'd'*32
KEY = base64.urlsafe_b64encode(b'X'*32)
OWNER = 'lighthouse-owner'
SENTINEL = 'SENSITIVE-SYNTHETIC-VALUE'
HEADERS = {'X-Lighthouse-Channel':CHANNEL, 'accept':'application/json, text/event-stream'}


def rpc(method='tools/list', **parameters):
    return {'jsonrpc':'2.0','id':1,'method':method,'params':parameters}


def call(name,**arguments):
    return rpc('tools/call',name=name,arguments=arguments)


def fixture_snapshot():
    return dict(version=gateway.observer_mcp_v1.VERSION, generated_at=time.time(),
                read_only=True, provider_requests=0,
                health=dict(status='ready',database='ok',stale_services=[]),
                system=dict(disk_free_bytes=300,disk_total_bytes=400),
                containers=dict(available=True,items=[]), pipelines=[],jobs=[],replays=[],failures=[],
                daily_report=dict(date='2026-12-13',timezone='Asia/Shanghai',job_counts=[],
                    job_counts_scope='current_jobs_in_bounded_snapshot',api_usage={'daily':[],'monthly':[]},
                    estimated=True,charges_confirmed=False), backup={'status':'verified'})


@pytest.fixture
def service(tmp_path,monkeypatch):
    def no_external(*args,**kwargs):
        pytest.fail('test attempted DNS access')
    monkeypatch.setattr(socket,'getaddrinfo',no_external)
    now=time.time()
    inbox=tmp_path/'inbox'
    inbox.mkdir()
    item=dict(incident_id=ID,code='STALE_OBSERVER',queue='system',state='ready',
              first_seen=now-1,next_check_at=None,requestable=True,action='restart_observer',
              raw=SENTINEL)
    data=dict(version=1,generated_at=now,incidents=[item],recent=[
        dict(incident_id='2'*32,action='check_youtube',state='recovered',
             code='YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED',at=now-10,raw=SENTINEL)],events=[])
    ctx=SimpleNamespace(root=tmp_path,now=now,inbox=inbox,item=item,data=data,report=tmp_path/'ops.json',
                        key=tmp_path/'events.key',channel=tmp_path/'channel',sent=[])
    ctx.key.write_bytes(KEY+b'\n')
    ctx.channel.write_text(CHANNEL+'\n')
    snap=tmp_path/'snap.json'
    snap.write_text(json.dumps(fixture_snapshot()))
    def save():
        ctx.report.write_text(json.dumps(data))
    save()
    def send(url,hosts,headers,body):
        assert url.startswith('https://connectors.api.openai.com/') and set(hosts)=={'connectors.api.openai.com'}
        message=json.loads(body)
        assert SENTINEL not in str(body)
        ctx.sent.append((headers,message))
        if message.get('type')=='verification':
            return 200,json.dumps({'challenge':message['challenge']}).encode()
        return 204,b''
    def app():
        return gateway.create_app(snap,ctx.report,inbox,tmp_path/'events.sqlite3',ctx.channel,ctx.key,
                                  clock=lambda:ctx.now,transport=send)
    ctx.create,ctx.save=app,save
    ctx.app=app()
    return ctx


@contextmanager
def client(app,headers=HEADERS):
    with TestClient(app,base_url='http://localhost',headers=headers) as http:
        yield http


def result(http,obj):
    response=http.post('/mcp',json=obj)
    assert response.status_code==200, response.text
    data=response.json()['result']
    assert not data.get('isError')
    return json.loads(data['content'][0]['text']) if 'content' in data else data


def test_init_and_seven_tools_preserve_status_semantics(service):
    with client(service.app) as http:
        msg=rpc('initialize',protocolVersion='2025-11-25',capabilities={},
                clientInfo={'name':'offline','version':'1'})
        caps=result(http,msg)['capabilities']
        assert caps['events']=={} and 'tools' in caps
        response=http.post('/mcp',json={'jsonrpc':'2.0','method':'notifications/initialized'})
        assert response.status_code==202 and 'mcp-session-id' not in response.headers
        tools={t['name']:t for t in result(http,rpc())['tools']}
        names={'get_system_status','list_jobs','get_job_details','list_failures','get_daily_report'}
        assert set(tools)==names|{'get_maintenance_status',gateway.COMMAND}
        assert {n for n,t in tools.items() if not t['annotations']['readOnlyHint']}=={gateway.COMMAND}
        schema=tools[gateway.COMMAND]['inputSchema']
        assert set(schema['properties'])=={'incident_id'} and schema['additionalProperties'] is False
        for name in names:
            arguments={'job_id':'12345678-1234-1234-1234-123456789012'} if name=='get_job_details' else {}
            value=result(http,call(name,**arguments))
            assert value['read_only'] and value['provider_requests']==0 and value['availability']=='current'
        status=result(http,call('get_maintenance_status'))
        assert status['availability']=='current' and status['recent'][0]['state']=='recovered'
        assert status['incidents'][0]['requestable'] and SENTINEL not in str(status)


@pytest.mark.parametrize('host',['localhost','localhost:80','127.0.0.1','127.0.0.1:80'])
def test_exact_host_allowlist(service,host):
    with client(service.app) as http:
        assert http.post('/mcp',headers={'Host':host},json=rpc()).status_code==200


@pytest.mark.parametrize('headers,code',[
    ({'host':'bad.example.org'},403),({'host':'localhost:8888'},403),
    ({'Origin':'https://chatgpt.com'},403),({'Content-Encoding':'gzip'},403),
    ({'Content-Type':'text/plain'},415),({'X-Lighthouse-Channel':'a'*64},401),
    ({'X-Lighthouse-Channel':''},401)])
def test_enforce_channel_and_host_before_all_methods(service,headers,code):
    with client(service.app) as http:
        for message in (rpc(),rpc('events/list'),call(gateway.COMMAND,incident_id=ID)):
            response=http.post('/mcp',json=message,headers=headers)
            assert response.status_code==code and CHANNEL not in response.text
    assert not any(service.inbox.iterdir())


def test_reject_missing_duplicate_auth_and_noncanonical_routes(service):
    with client(service.app,headers={}) as http:
        assert http.post('/mcp',json=rpc()).status_code==401
        for key,val in [('X-Lighthouse-Channel',CHANNEL),('Host','localhost')]:
            headers=[*HEADERS.items(),(key,val)]
            if key=='Host':
                headers.append((key,val))
            assert http.post('/mcp',headers=headers,json=rpc()).status_code in (401,403)
        assert http.get('/mcp').status_code==405
        for path in ('/mcp/','/mcp?x=1','/%6dcp','/ops/status.json','/inbox'):
            assert http.post(path,headers=HEADERS,json=rpc()).status_code==404
        for raw,status in [(b'{"id":1,"id":2}',400),(b'[]',400),(b'x'*65537,413)]:
            answer=http.post('/mcp',content=raw,headers={**HEADERS,'Content-Type':'application/json'})
            assert answer.status_code==status


@pytest.mark.parametrize('edit',[
    {'state':'running'},{'state':'verifying'},{'state':'escalated'},{'state':'unknown'},
    {'state':'recovered'},{'state':'closed'},{'requestable':False},{'requestable':1},
    {'action':'notify_only'},{'action':'existing_flow'},{'action':'shell'},
    {'code':'OPEN_ONLY; untrusted text'},{'incident_id':'c'*32}])
def test_server_side_allowlist(service,edit):
    service.item.update(edit)
    service.save()
    with client(service.app) as http:
        assert not result(http,call(gateway.COMMAND,incident_id=ID))['accepted']
    assert not any(service.inbox.iterdir())


@pytest.mark.parametrize('state',['observing','ready','deferred'])
def test_one_exact_request_and_restart_dedup(service,state):
    service.item['state']=state
    service.save()
    with client(service.app) as http:
        accepted=result(http,call(gateway.COMMAND,incident_id=ID))
        assert accepted=={'accepted':True,'created_at':service.now,'state':'queued','incident_id':ID}
        assert result(http,call(gateway.COMMAND,incident_id=ID))['reason']=='DUPLICATE_REQUEST'
    p,=service.inbox.iterdir()
    assert p.name==ID+'.json'
    assert json.loads(p.read_text())=={'incident_id':ID,'created_at':service.now}
    if os.name=='posix':
        assert p.stat().st_mode&0o077==0
    p.unlink()
    with client(service.create()) as http:
        assert result(http,call(gateway.COMMAND,incident_id=ID))['reason']=='DUPLICATE_REQUEST'
    assert not any(service.inbox.iterdir())


def test_concurrent_requests_cannot_clobber(service):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(service.app.maintenance.request,[ID]*8))
    assert sum(r['accepted'] for r in results)==1
    assert len(list(service.inbox.iterdir()))==1


def test_untrusted_inbox_file_is_not_overwritten(service):
    p=service.inbox/(ID+'.json')
    p.write_bytes(b'old')
    assert not service.app.maintenance.request(ID)['accepted']
    assert p.read_bytes()==b'old'


@pytest.mark.parametrize('args',[
    {'incident_id':'../x'},{'incident_id':'A'*32},{'incident_id':ID+'x'},
    {'incident_id':ID,'action':'restart_observer'}, {}, {'incident_id':42}])
def test_reject_unknown_parameters_paths_and_notifications(service,args):
    with client(service.app) as http:
        body=call(gateway.COMMAND,**args)
        assert http.post('/mcp',json=body).status_code==400
        body.pop('id')
        assert http.post('/mcp',json=body).status_code==400
    assert not any(service.inbox.iterdir())


@pytest.mark.parametrize('fault',['missing','duplicate','old','future','broken','oversize'])
def test_status_fails_closed(service,fault):
    if fault=='missing':
        service.report.unlink()
    elif fault=='duplicate':
        service.data['incidents'].append(deepcopy(service.item))
        service.save()
    elif fault=='old':
        service.now+=121
    elif fault=='future':
        service.now-=6
    elif fault=='broken':
        service.report.write_bytes(b'not json')
    else:
        service.report.write_bytes(b' '*1048577)
    with client(service.app) as http:
        status=result(http,call('get_maintenance_status'))
        assert status['availability']!='current' and status['incidents']==[]
        assert not result(http,call(gateway.COMMAND,incident_id=ID))['accepted']
    assert not any(service.inbox.iterdir())


@pytest.fixture
def first_tick(service,monkeypatch):
    """Complete the actual startup pass before testing subsequent manual ticks."""
    completed=threading.Event()
    tick=service.app.maintenance.tick
    def observed():
        result=tick()
        completed.set()
        return result
    monkeypatch.setattr(service.app.maintenance,'tick',observed)
    return completed


def test_same_endpoint_event_callbacks_retries_are_redacted_and_deduplicated(service,first_tick):
    delivery=dict(mode='webhook',url='https://connectors.api.openai.com/example',
                  secret='whsec_'+base64.b64encode(b'E'*32).decode())
    with client(service.app) as http:
        assert first_tick.wait(5)
        advertised=result(http,rpc('events/list'))['events']
        assert {x['name'] for x in advertised}==set(gateway.ops_events.EVENTS)
        sub=result(http,rpc('events/subscribe',name='lighthouse.incident',delivery=delivery,arguments={}))
        assert sub['id'].startswith('sub_')
        assert service.sent[0][1]['type']=='verification'
        service.data['events']=[dict(name='lighthouse.incident',queue='system',code='STALE_OBSERVER',
                                      incident_id=ID,occurred_at=service.now,private=SENTINEL)]
        service.save()
        assert service.app.maintenance.tick()['delivered']==1
        assert service.app.maintenance.tick()['delivered']==0
        assert service.create().maintenance.tick()['delivered']==0
        assert service.sent[-1][1]['data']['code']=='STALE_OBSERVER'
        assert len(service.sent)==2
        del delivery['secret']
        assert result(http,rpc('events/unsubscribe',name='lighthouse.incident',delivery=delivery))=={}
        service.data['events'][0]['incident_id']='b'*32
        service.save()
        service.app.maintenance.tick()
        assert len(service.sent)==2 and service.app.maintenance.events.status()['events']==2


def test_diagnostics_keep_private_callback_material_out_of_logs(service,caplog):
    delivery={'url':'https://connectors.api.openai.com/'+SENTINEL,'mode':'webhook',
              'secret':'whsec_'+base64.b64encode(b'Q'*32).decode()}
    with client(service.app) as http:
        result(http,rpc('events/subscribe',name='lighthouse.incident',delivery=delivery,arguments={}))
    assert 'OPS_EVENT_RPC' in caplog.text and 'domain=connectors.api.openai.com' in caplog.text
    assert SENTINEL not in caplog.text and delivery['secret'] not in caplog.text


def test_new_subscription_receives_only_unresolved_incident_once(service,first_tick):
    delivery={'url':'https://connectors.api.openai.com/owned','mode':'webhook',
              'secret':'whsec_'+base64.b64encode(b'K'*32).decode()}
    maintenance=service.app.maintenance
    with client(service.app) as http:
        assert first_tick.wait(5)
        for ident in (ID,'a'*32):
            maintenance.events.emit('lighthouse.incident',queue=service.item['queue'],
                code='STALE_WORKER',incident_id=ident,occurred_at=service.now)
        maintenance.events.emit('lighthouse.recovered',queue=service.item['queue'],
            code='STALE_WORKER',incident_id='a'*32,occurred_at=service.now)
        result(http,rpc('events/subscribe',name='lighthouse.incident',arguments={},delivery=delivery))
        assert maintenance.tick()['delivered']==1
        assert service.sent[-1][1]['data']['incident_id']==ID
        assert maintenance.tick()['delivered']==0
        assert len(service.sent)==2


@pytest.mark.parametrize('url',['https://sub.api.openai.com/test','https://localhost/x','http://chatgpt.com',
                                'https://sub.connectors.api.openai.com/test','https://api.openai.com/test',
                                'https://chatgpt.com/test','https://connectors.api.openai.com:8443/test'])
def test_no_arbitrary_callback_trigger(service,url):
    delivery={'url':url,'mode':'webhook','secret':'whsec_'+base64.b64encode(b'E'*32).decode()}
    with client(service.app) as http:
        reply=http.post('/mcp',json=rpc('events/subscribe',name='lighthouse.incident',delivery=delivery))
        assert reply.json()['error']['code']==-32015
        assert not service.sent


def test_missing_or_malformed_credentials_prevent_start(service):
    for value in ('','abc','a'*63,'a'*65,'x'*64):
        service.channel.write_text(value)
        with pytest.raises(ValueError):
            service.create()
    service.channel.write_text(CHANNEL)
    service.key.unlink()
    with pytest.raises(FileNotFoundError):
        service.create()


@pytest.mark.skipif(sys.platform!='linux',reason='production socket uses Linux flock and AF_UNIX')
def test_unix_only_socket_ownership_mode_and_cleanup(tmp_path):
    path=tmp_path/'mcp.sock'
    with gateway._socket(path) as listener:
        assert listener.family==socket.AF_UNIX and path.stat().st_mode&0o777==0o660
        with pytest.raises(BlockingIOError):
            with gateway._socket(path):
                pytest.fail('second service must not replace socket')
    assert not path.exists()
    path.write_text('unrelated')
    with pytest.raises(ValueError):
        with gateway._socket(path):
            pytest.fail('would replace a file')
    assert path.read_text()=='unrelated'
