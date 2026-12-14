"""Synthetic, offline MCP Events checks. No callback host or credentials are required."""
import base64
from copy import deepcopy
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from services.hub import ops_events as ops


NAME = 'lighthouse.incident'
RESOLVED = 'lighthouse.recovered'
KEY = base64.urlsafe_b64encode(b'synthetic' * 3 + b'12345')
SECRET = 'whsec_' + base64.b64encode(b'1' * 32).decode()
REPLACEMENT = 'whsec_' + base64.b64encode(b'2' * 32).decode()
URL = 'https://hooks.example.org/one-use?opaque=synthetic'
HOSTS = ('hooks.example.org',)
OWNER = 'owner'
CODE = 'YOUTUBE_DOWNLOAD_ACCESS_RESTRICTED'


@pytest.fixture(autouse=True)
def prohibit_external_requests(monkeypatch):
    def block(*args, **kw):
        pytest.fail('offline fixtures must not access the network')
    monkeypatch.setattr(socket, 'getaddrinfo', block)
    monkeypatch.setattr(socket.socket, 'connect', block)


@pytest.fixture
def case(tmp_path):
    state = SimpleNamespace(path=tmp_path/'ops.sqlite3', now=1797085760.0, allowed={OWNER},
                            calls=[], responses=[], verification='echo')
    def transport(url,hosts,headers,body):
        assert url == URL and set(hosts) == set(HOSTS)
        value = json.loads(body)
        state.calls.append((headers, body))
        if value.get('type') == 'verification':
            if state.verification == 'timeout':
                raise TimeoutError(URL)
            if state.verification == 'expired':
                state.now += 31
            if state.verification == 'redirect':
                return 302, body
            return 200, json.dumps({'challenge': 'wrong' if state.verification == 'bad'
                                    else value['challenge']}).encode()
        status = state.responses.pop(0) if state.responses else 204
        if isinstance(status, BaseException):
            raise status
        return status, b''
    def construct(**extra):
        cfg = dict(key=KEY, hosts=HOSTS, clock=lambda:state.now, transport=transport,
                   authorize=lambda owner,name,args:owner in state.allowed)
        return ops.OpsEvents(state.path, **{**cfg, **extra})
    state.construct = construct
    state.service = construct()
    return state


def request(service, method='subscribe', owner=OWNER, **params):
    args = dict(params)
    if method in ('subscribe', 'unsubscribe'):
        args.setdefault('name',NAME)
        args.setdefault('arguments',{})
        args.setdefault('delivery',dict(mode='webhook',url=URL,**(
            {'secret':SECRET} if method == 'subscribe' else {})))
    return service.handle(owner,{'jsonrpc':'2.0','id':17,'method':'events/'+method,'params':args})


def emit(service, name=NAME, queue='video', n=1, **kwargs):
    return service.emit(name,queue=queue,code=CODE,incident_id=f'{n:064x}',**kwargs)


def signed(call, *keys):
    headers, body = call
    expected=[]
    for secret in keys:
        key=base64.b64decode(secret[6:])
        message=(headers['webhook-id']+'.'+headers['webhook-timestamp']+'.').encode()+body
        expected.append('v1,'+base64.b64encode(hmac.digest(key,message,hashlib.sha256)).decode())
    assert headers['webhook-signature'].split()==expected
    assert headers['Content-Type']=='application/json'
    return headers,json.loads(body)


def test_isolated_host_uses_only_stdlib_and_emits_no_requests(case):
    script="""import sys
sys.path.insert(0,sys.argv[1])
from ops_events import OpsEvents
s=OpsEvents(sys.argv[2])
s.emit('lighthouse.incident',queue='system',code='HEARTBEAT_STALE',incident_id='f'*32)
assert s.status()['events']==1 and s.status()['active_subscriptions']==0
assert sum(s.dispatch().values())==0
assert 'cryptography' not in sys.modules
"""
    subprocess.run([sys.executable,'-ISB','-c',script,str(Path(ops.__file__).parent),
                    str(case.path)],timeout=10,check=True)
    app=ops.OpsEvents(case.path)
    assert request(app,'list')['result']=={'events':[]}
    assert request(app)['error']['code']==-32001
    assert not case.calls


def test_catalog_is_credential_bound_and_closed(case):
    app=case.construct(authorize=lambda user,name,args:user==OWNER and name==RESOLVED and args=={'queue':'video'})
    event,=request(app,'list')['result']['events']
    assert event['name']==RESOLVED and event['delivery']==['webhook']
    assert event['inputSchema']['properties']['queue']['enum']==['video']
    assert event['inputSchema']['required']==['queue']
    assert event['payloadSchema']['additionalProperties'] is False
    assert set(event['payloadSchema']['properties'])=={'queue','code','incident_id','occurred_at'}
    assert request(app)['error']['code']==-32001
    assert request(app,owner='other',name=RESOLVED,arguments={'queue':'video'})['error']['code']==-32001
    assert request(app,'list',owner=None)['error']['code']==-32001
    assert request(app,'publish')['error']['code']==-32601
    assert not case.calls


@pytest.mark.parametrize('url',[
    'http://hooks.example.org/a', 'https://localhost/a', 'https://127.0.0.1/a',
    'https://user@hooks.example.org/a','https://@hooks.example.org/a','https://hooks.example.org/a#',
    'https://hooks.example.org.evil.invalid/a','https://hooks.example.org:8443/a',
    'https://hooks.example.org:bad/a','https://hooks.example.org/a\nx',
    'https://hooks.example.org\\@other.invalid/a','https://[::1]/','https://[unclosed'])
def test_url_scope_closes_before_network(case,url):
    response=request(case.service,delivery={'mode':'webhook','url':url,'secret':SECRET})
    assert response['error']['code']==-32015
    assert not case.calls


@pytest.mark.parametrize('addr',['127.0.0.1','10.0.0.7','169.254.169.254','224.0.0.1','::1','::ffff:127.0.0.1'])
def test_any_nonpublic_dns_answer_blocks_https(monkeypatch,addr):
    family=socket.AF_INET6 if ':' in addr else socket.AF_INET
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**k:[
        (socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443)),
        (family,socket.SOCK_STREAM,6,'',(addr,443))])
    with pytest.raises(ops.EventError,match='callback_denied'):
        ops._CallbackHTTPS(HOSTS[0],443,timeout=1).connect()


def test_https_validates_each_connection_and_pins_address_with_tls(monkeypatch):
    addresses=['8.8.8.8','10.0.0.1']
    seen=[]
    def resolve(host,port,**kwargs):
        assert (host,port)==(HOSTS[0],443)
        return [(socket.AF_INET,socket.SOCK_STREAM,6,'',(addresses.pop(0),443))]
    monkeypatch.setattr(socket,'getaddrinfo',resolve)
    class FakeSocket:
        def __init__(self,*args):pass
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def settimeout(self,*a):pass
        def connect(self,address):seen.append(address)
    class FakeTLS:
        def wrap_socket(self,sock,server_hostname):seen.append(server_hostname);return object()
    monkeypatch.setattr(socket,'socket',FakeSocket)
    monkeypatch.setattr(ops.ssl,'create_default_context',FakeTLS)
    ops._CallbackHTTPS(HOSTS[0],443,timeout=1).connect()
    with pytest.raises(ops.EventError):
        ops._CallbackHTTPS(HOSTS[0],443,timeout=1).connect()
    assert seen==[('8.8.8.8',443),HOSTS[0]]


@pytest.mark.parametrize('bad',[{'name':'other'}, {'arguments':{'queue':'all'}},
                                {'arguments':{'command':'no'}}, {'cursor':'100'},
                                {'ttlMs':0},{'ttlMs':True},{'ttlMs':-1},
                                {'delivery':dict(mode='webhook',url=URL,secret='not-a-key')},
                                {'delivery':dict(mode='webhook',url=URL,secret='whsec_AA==')},
                                {'delivery':dict(mode='webhook',url=URL,secret='whsec_'+'Z'*92)},
                                {'delivery':dict(mode='webhook',url=URL,secret=SECRET,authorization='bad')}])
def test_invalid_requests_fail_without_post(case,bad):
    response=request(case.service,**bad)
    assert response['error']['code']==-32602
    assert SECRET not in str(response)
    assert not case.calls


@pytest.mark.parametrize('failure',['timeout','bad','redirect','expired'])
def test_unverified_callback_never_receives_events(case,failure):
    case.verification=failure
    bad=request(case.service)
    assert bad['error']['code']==-32015
    assert bad['error']['message']=='CallbackEndpointError' and URL not in str(bad)
    assert len(case.calls)==1
    headers, body=signed(case.calls[0],SECRET)
    assert headers['webhook-id'].startswith('verify_') and set(body)=={'challenge','type'}
    assert body['type']=='verification'
    emit(case.service)
    assert not any(case.service.dispatch().values())
    assert case.service.status()['active_subscriptions']==0


def test_subscription_lifecycle_and_encryption(case):
    app=case.service
    emit(app,n=0)
    params={'arguments':{'queue':'video'},'ttlMs':180000}
    subscription=request(app,**params)['result']
    assert subscription['cursor'] is None and subscription['truncated'] is False
    assert datetime.fromisoformat(subscription['refreshBefore'].replace('Z','+00:00')).timestamp()==case.now+180
    case.now+=60
    assert request(case.construct(),**params)['result']['id']==subscription['id']
    assert len(case.calls)==1
    assert signed(case.calls[0],SECRET)[0]['X-MCP-Subscription-Id']==subscription['id']
    assert all(s.encode() not in case.path.read_bytes() for s in (URL,SECRET))
    case.now+=140
    emit(app,queue='tweet')
    emit(app,name=RESOLVED)
    event_id=emit(app)
    assert emit(app)==event_id
    assert case.construct().dispatch()['delivered']==1
    headers,data=signed(case.calls[1],SECRET)
    assert data['eventId']==event_id==headers['webhook-id'] and data['name']==NAME
    assert data['data']=={'code':CODE,'queue':'video','incident_id':f'{1:064x}','occurred_at':case.now}
    assert data['cursor'] is None and headers['X-MCP-Subscription-Id']==subscription['id']
    assert not any(app.dispatch().values())
    assert request(app,'unsubscribe',**{'arguments':params['arguments']})['result']=={}
    assert request(app,'unsubscribe',**{'arguments':params['arguments']})['result']=={}
    emit(app,n=2)
    assert not any(app.dispatch().values()) and app.status()['active_subscriptions']==0
    assert len(case.calls)==2


def test_owner_and_filter_bound_unsubscribe(case):
    app=case.service
    case.allowed.add('another')
    active=request(app)['result']
    assert request(app,'unsubscribe',owner='another')['result']=={}
    assert request(app,'unsubscribe',arguments={'queue':'tweet'})['result']=={}
    assert app.status()['active_subscriptions']==1
    other=request(app,owner='another')['result']
    assert active['id']!=other['id']
    assert app.revoke('another')==1 and app.status()['active_subscriptions']==1


def test_expiry_cancels_backlog_and_refresh_does_not_replay(case):
    app=case.service
    request(app,ttlMs=3000)
    emit(app)
    case.now+=3
    assert not any(case.construct().dispatch().values())
    assert app.status()['active_subscriptions']==0 and app.status()['deliveries']['cancelled']==1
    request(app)
    assert not any(app.dispatch().values())
    emit(app,n=2)
    assert app.dispatch()['delivered']==1


def test_revoked_authorization_cancels_pending_burst(case):
    app=case.service
    request(app)
    emit(app)
    emit(app,n=2)
    case.allowed.clear()
    assert app.dispatch()['failed']==1
    assert len(case.calls)==1 and app.status()['active_subscriptions']==0
    assert app.status()['deliveries']['cancelled']==1


def test_rotation_signs_twice_only_in_bounded_window(case):
    app=case.service
    sub=request(app)['result']['id']
    delivery=dict(mode='webhook',url=URL,secret=REPLACEMENT)
    assert request(app,delivery=delivery)['result']['id']==sub
    signed(case.calls[1],REPLACEMENT)
    assert request(app,delivery=delivery)['result']['id']==sub
    assert len(case.calls)==2
    emit(app)
    app.dispatch()
    signed(case.calls[-1],REPLACEMENT,SECRET)
    case.now+=ops.SIGNATURE_OVERLAP+1
    emit(app,n=2)
    app.dispatch()
    signed(case.calls[-1],REPLACEMENT)


def test_retry_preserves_bytes_and_id_re_signs_after_restart(case):
    app=case.service
    request(app)
    case.responses.extend([TimeoutError(URL),429,503,204])
    event=emit(app)
    for delay in [15,30,60]:
        assert case.construct().dispatch()['pending']==1
        case.now+=delay-1
        assert not any(app.dispatch().values())
        case.now+=1
    assert app.dispatch()['delivered']==1
    attempts=[signed(v,SECRET) for v in case.calls[1:]]
    assert {v[0]['webhook-id'] for v in attempts}=={event}
    assert len({v[1]['timestamp'] for v in attempts})==1
    assert len({v[0]['webhook-signature'] for v in attempts})==4
    assert len({c[1] for c in case.calls[1:]})==1


@pytest.mark.parametrize('status',[301,307,400,401,403,410,413])
def test_nonretryable_never_follows_redirect_or_resends(case,status):
    app=case.service
    request(app)
    case.responses.append(status)
    emit(app)
    assert app.dispatch()['failed']==1
    case.now+=3600
    assert not any(app.dispatch().values()) and len(case.calls)==2
    assert app.status()['active_subscriptions']==(0 if status==410 else 1)


def test_process_crash_and_lease_recovery(case):
    app=case.service
    request(app)
    event_id=emit(app)
    reserved=app._claim()
    assert case.construct()._claim() is None
    case.now+=ops.LEASE_SECONDS
    assert case.construct().dispatch()['delivered']==1
    assert case.calls[-1][0]['webhook-id']==event_id
    assert app._finish(reserved,'TRANSPORT_ERROR')=='cancelled'
    assert app.status()['deliveries']['delivered']==1


def test_failures_stop_after_fixed_limit(case):
    app=case.service
    request(app)
    emit(app)
    case.responses.extend([500]*10)
    for _ in range(8):
        app.dispatch()
        case.now+=5000
    assert app.status()['deliveries']['failed']==1
    assert len(case.calls)==ops.MAX_ATTEMPTS+1


def test_outbox_redaction_and_limits(case):
    app=case.service
    request(app)
    with pytest.raises(ops.EventError):
        app.emit(NAME,queue='video',code=CODE,incident_id='private free text')
    app.emit(NAME,queue='video',code='RAW-PRIVATE-TITLE',incident_id='a'*32)
    emit(app,n=2)
    assert app.dispatch(limit=1)['delivered']==1
    assert app.status()['deliveries']['pending']==1
    assert app.dispatch()['delivered']==1
    assert json.loads(case.calls[1][1])['data']['code']=='UNKNOWN_INCIDENT'
    assert b'RAW-PRIVATE-TITLE' not in case.path.read_bytes()
    assert all(b'RAW-PRIVATE-TITLE' not in item[1] for item in case.calls)
