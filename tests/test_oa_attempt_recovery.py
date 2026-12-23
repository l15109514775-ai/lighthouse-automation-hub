"""Owned OA jobs and mock RPC only. A missing acknowledgement never resends."""
import importlib.util
import json
from pathlib import Path
import uuid

import pytest

EMPTY = {'draft':{},'review':None,'dynamic':{}}


@pytest.fixture
def app(tmp_path,monkeypatch):
    monkeypatch.setenv('OA_GATEWAY_HOST','oa.invalid')
    monkeypatch.setenv('OA_TARGET_UID','10000')
    path=Path(__file__).resolve().parents[1]/'services/hub/oa_private_draft.py'
    spec=importlib.util.spec_from_file_location('oa_owned',path)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.STATE=tmp_path.resolve()
    mod.ROOT=mod.STATE
    mod.rpc=lambda *a,**k:pytest.fail('unplanned RPC')
    mod.browser=lambda *a,**k:pytest.fail('browser must not launch')
    return mod


@pytest.mark.parametrize('lane',list(EMPTY))
def test_empty_slots_only_one_call(app,lane):
    calls=[]
    def rpc(action,attempt,**kw):
        assert action=='claim' and kw==app.LANES[lane][0]
        assert app.journal(lane).read_text()==attempt
        calls.append(attempt)
        return EMPTY[lane]
    app.rpc=rpc
    assert app.claim(lane)[1] is None
    assert len(calls)==1 and not app.journal(lane).exists()


@pytest.mark.parametrize('lane',list(EMPTY))
def test_response_loss_and_uncertain_settlement(app,lane):
    opts,active,result,terminal=app.LANES[lane]
    seen=[]
    ident=str(uuid.uuid4())
    def rpc(action,attempt,job=None,**kw):
        assert kw==opts and app.journal(lane).read_text()==attempt
        seen.append(action)
        if action=='claim':
            raise TimeoutError()
        if action=='lookup_attempt':
            return dict(id=ident,attempt=attempt,state=active if len(seen)==2 else result)
        assert action==result and job==ident
        raise TimeoutError()
    app.rpc=rpc
    with pytest.raises(TimeoutError):app.claim(lane)
    key=app.journal(lane).read_text()
    with pytest.raises(TimeoutError):app.reconcile_claim(lane)
    assert app.journal(lane).read_text()==key
    assert app.reconcile_claim(lane) and not app.journal(lane).exists()
    assert seen==['claim','lookup_attempt',result,'lookup_attempt']


@pytest.mark.parametrize('state',['ambiguous','busy','not_found','unrecognized'])
def test_unsettled_never_grants_new_claim(app,state):
    key=str(uuid.uuid4())
    app.durable(app.journal('review'),key)
    def rpc(action,attempt,**kw):
        assert action=='lookup_attempt' and attempt==key
        return dict(state=state)
    app.rpc=rpc
    with pytest.raises(app.HubError,match='OA_CLAIM_LOOKUP_UNRESOLVED'):app.reviewed_cycle()
    assert app.journal('review').read_text()==key


def test_written_pending_remains_authoritative(app):
    job_id=str(uuid.uuid4())
    folder=app.STATE/job_id
    folder.mkdir()
    intent=str(uuid.uuid4())
    marker=folder/'pending.json'
    app.durable(app.journal('draft'),intent)
    app.durable(marker,json.dumps({'id':job_id,'attempt':intent}))
    events=[]
    def rpc(action,attempt,job=None,**kw):
        events.append(action)
        if action=='lookup_attempt':return dict(state='processing',attempt=intent,id=job_id)
        if action=='needs_check':
            assert attempt==intent and job==job_id
            return {'state':action}
        assert action=='claim' and attempt!=intent
        return {}
    app.rpc=rpc
    app.cycle()
    assert events==['lookup_attempt','needs_check','claim']
    assert not marker.exists() and (folder/'reported.json').exists()


def test_mismatched_job_pending_blocks_action(app):
    job=str(uuid.uuid4())
    (app.STATE/job).mkdir()
    app.durable(app.journal('review'),str(uuid.uuid4()))
    app.durable(app.STATE/job/'publication-pending.json',str(uuid.uuid4()))
    def rpc(action,attempt,**kw):
        assert action=='lookup_attempt'
        return dict(state='publishing',attempt=attempt,id=job)
    app.rpc=rpc
    with pytest.raises(app.HubError,match='OA_CLAIM_INTENT_MISMATCH'):app.reviewed_cycle()


def test_failure_isolates_lanes_without_logging_input(app,capsys):
    def broken():raise TimeoutError('private detail')
    calls=[]
    app.dynamic_cycle=broken
    app.cycle=lambda:calls.append('draft')
    app.reviewed_cycle=lambda:calls.append('review')
    app.run_cycles()
    assert calls==['draft','review'] and 'private detail' not in capsys.readouterr().out
    assert app.QUEUE_POLL_SECONDS==14400


@pytest.mark.parametrize('lane',list(EMPTY))
def test_reject_attempt_mismatch(app,lane):
    app.durable(app.journal(lane),str(uuid.uuid4()))
    def rpc(action,attempt,**kw):
        assert action=='lookup_attempt'
        return dict(id=str(uuid.uuid4()),attempt=str(uuid.uuid4()),state=app.LANES[lane][1])
    app.rpc=rpc
    with pytest.raises(app.HubError):app.reconcile_claim(lane)
    assert app.journal(lane).exists()
