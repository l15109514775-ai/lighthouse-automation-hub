"""Independent receipt and pinning tests. All external HTTP is simulated."""
from copy import deepcopy
import json

import pytest
from services.hub.errors import HubError
from services.hub.machine_tweets_api import MachineTweetsAPIReference, REFERENCE_VERSION
from services.hub.model_contract import V7, V11, payload_for
from services.hub.model_receipts import ModelReceipts
from services.hub.model_revision import build_revision_context
from test_model_receipts import model_fixture


def rejected(fixture,span):
    settings, store, template, server, model, _ = fixture
    settings.config['policy_version'] = REFERENCE_VERSION
    source = deepcopy(template['payload'])
    source['post']['text'] = '誕生日！花さんおめでとう！'
    source['author']['name'] = '花'
    ident = store.enqueue('x', '7654', 'tweet_process', 'tweet', source, REFERENCE_VERSION)
    parent = store.get(ident)
    service = MachineTweetsAPIReference(settings, store)
    node = {'role':'parent', 'source':source}
    child = service.model_node(parent, node)
    server.text = '生日！祝贺花！'
    server.qa = {'passed':False,'issues':[dict(source_span=span,translation_span='花',reason='敬称遗漏')]}
    model.invoke(child, 'translation', source)
    model.invoke(child, 'quality', source, server.text)
    basis = build_revision_context(store, child['job_id'], parent_job_id=ident, role='parent', source=source)
    return service, parent, node, basis


@pytest.mark.parametrize('style', ['openai_responses','chat_completions'])
def test_blind_qa(style):
    src = {'post':{'text':'花さん、おめでとう'}}
    revision = {'previous_translation':'旧稿','quality_issues':[
        {'source_span':'花さん','translation_span':'花','reason':'不可信建议'}]}
    def make(phase, contract):
        return payload_for(phase, src, '花小姐，恭喜' if phase=='quality' else None, style,
                           'synthetic', 300, contract=contract, revision=revision)
    assert make('quality',V11) == make('quality',V7)
    assert '不可信建议' not in str(make('quality',V11))
    assert '真心祝你生日快乐' in str(make('translation',V11))
    assert '真心祝你生日快乐' not in str(make('translation',V7))


@pytest.mark.parametrize('span,selected', [('花さん',True),('花',False),('別人さん',False)])
def test_revision_identity_and_cache(model_fixture,span,selected):
    _, store, _, server, model, _ = model_fixture
    svc, parent, node, basis = rejected(model_fixture,span)
    child = svc.model_node(parent,node,basis)
    assert (child['result']['translation_contract_version']==V11) == selected
    server.text = '生日！恭喜花小姐！'
    server.qa = {'passed':True, 'issues':[]}
    for _ in range(2):
        assert svc.model_node(parent,node,basis)['job_id']==child['job_id']
        model.invoke(child,'translation',node['source'])
        model.invoke(child,'quality',node['source'],server.text)
    proof = ModelReceipts(store).assess(child,server.text)
    assert proof['proof_integrity_passed'] and proof['separate_requests_verified']
    assert not proof['live_transport_verified'] and not proof['human_review']
    assert len(server.calls)==4
    assert not store.query('SELECT * FROM publications')
    if selected:
        assert '真心祝你生日快乐' in json.loads(server.calls[2].content)['messages'][0]['content']
        entry = dict(job_id=child['job_id'],revision_index=1,previous_model_job_id=basis['previous_model_job_id'])
        assert svc._node_job(parent,node,entry)['job_id']==child['job_id']
        with pytest.raises(HubError):
            svc._node_job(parent,node,dict(entry,revision_index=0))


def test_existing_revision_pin_and_untrusted_audit(model_fixture,monkeypatch):
    svc, parent, node, basis = rejected(model_fixture,'花さん')
    with monkeypatch.context() as m:
        m.setattr('services.hub.model_revision.honorific_slot',lambda *args:False)
        prior = svc.model_node(parent,node,basis)
    assert svc.model_node(parent,node,basis)['job_id']==prior['job_id']
    svc.store.audit('maintenance','honorific_revision_recovery',parent['job_id'],prior['job_id'])
    with pytest.raises(HubError,match='MODEL_REVISION_CONTEXT_INVALID'):
        svc.model_node(parent,node,basis)
    assert len(model_fixture[3].calls)==2


def test_modified_basis_blocked(model_fixture):
    svc, parent, node, basis = rejected(model_fixture,'花さん')
    with pytest.raises(HubError):
        svc.model_node(parent,node,dict(basis,previous_translation_sha256='0'*64))
    assert len(model_fixture[3].calls)==2


def test_v10_original_revision_stays_pinned(model_fixture,monkeypatch):
    from services.hub.model_contract import V10
    svc, parent, node, basis = rejected(model_fixture,'花さん')
    with monkeypatch.context() as m:
        m.setattr('services.hub.model_revision.honorific_slot', lambda *args: V10)
        pinned = svc.model_node(parent,node,basis)
    assert svc.model_node(parent,node,basis)['job_id']==pinned['job_id']
    assert len(model_fixture[3].calls)==2


def test_honorific_renderer_accepts_bound_revision_only(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, 'TEST_HONORIFIC_RENDER':'1',
           'PLAYWRIGHT_BROWSERS_PATH':str(root/'compositor/runtime/browsers')}
    proc = subprocess.run(['node',str(root/'tests/official_api_relations_render_fixture.mjs'),
                           str(tmp_path/'honorific')], env=env, cwd=root, capture_output=True,
                          check=True, text=True, timeout=180)
    assert 'honorific-render-ok' in proc.stdout
