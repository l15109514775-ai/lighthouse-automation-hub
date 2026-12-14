"""Local Git objects only. No pushes, real credentials, external calls or deployments."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

GUARD = Path(__file__).resolve().parents[1]/'scripts/ops/cloud_maintenance/guard.py'
spec = importlib.util.spec_from_file_location('trusted_gate', GUARD)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

MOD, SNAP = gate.SCOPE
IMAGE = 'sha256:' + '1'*64
ORIGINAL = b"def category_for(code):\n    if code == 'OWNED_ERROR':\n        return 'network'\n    return 'unknown'\n"
CHANGE = ORIGINAL.replace(b'OWNED_ERROR', b'OWNED_NETWORK_ERROR')
COUNTS = dict.fromkeys(gate.TESTS, 2)


@pytest.fixture(scope='module')
def fixture(tmp_path_factory):
    home = tmp_path_factory.mktemp('cloud-maintenance').resolve()
    repo = home/'repo'
    repo.mkdir()
    env = {k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_TERMINAL_PROMPT='0')

    def git(*cmd,body=b''):
        return subprocess.check_output(['git','-C',str(repo),*cmd],input=body,env=env,
                                       stderr=subprocess.PIPE).strip().decode('ascii')

    git('init','-q','--object-format=sha1')
    defaults = {MOD: ORIGINAL, SNAP:b'def progress():\n    return 100\n',
                **{path:b'def test_contract():\n    assert True\n' for path in gate.TESTS}}

    def tree(contents):
        records=[]
        for name in sorted({k.split('/',1)[0] for k in contents}):
            if name in contents:
                body = contents[name]
                mode, body = body if isinstance(body,tuple) else ('100644',body)
                ident = git('hash-object','-w','--stdin',body=body)
                records.append(f'{mode} blob {ident}\t{name}\n')
            else:
                sub={k.split('/',1)[1]:v for k,v in contents.items() if k.startswith(name+'/')}
                records.append(f'040000 tree {tree(sub)}\t{name}\n')
        return git('mktree',body=''.join(records).encode())

    def revision(paths, parents=()):
        # Raw synthetic object, no branch/index/worktree mutation or git hooks.
        data = 'tree '+tree({**defaults,**paths})+'\n'+''.join('parent '+p+'\n' for p in parents)
        data += ('author Fixture <fixture@example.invalid> 1700000000 +0000\n'
                 'committer Fixture <fixture@example.invalid> 1700000000 +0000\n\nfixture\n')
        return git('hash-object','-w','-t','commit','--stdin',body=data.encode())

    base=revision({})
    head=revision({MOD:CHANGE},[base])
    return SimpleNamespace(repo=repo, base=base, head=head, revision=revision)


def options(fixture,tmp_path):
    return SimpleNamespace(repo=fixture.repo, base=fixture.base, head=fixture.head,
                           bundle=tmp_path/'candidate',incident=str(uuid.uuid4()), image=IMAGE,
                           proof=tmp_path/'trusted-proof.json',proof_sha256=None,action='pack')


def test_doctor_real_git_and_patch_without_checkout(fixture,tmp_path):
    args=options(fixture,tmp_path)
    out=subprocess.check_output([sys.executable,'-IB',str(GUARD),'doctor','--repo',str(args.repo),
                                  '--base',args.base])
    assert json.loads(out)==dict(status='PACK_READY',base=args.base,image_checked=False,
                                 deployment_allowed=False)
    assert gate.dispatch(args)['status']=='CANDIDATE_ONLY'
    assert set(p.name for p in args.bundle.iterdir())=={'change.patch','manifest.json'}
    assert b'+    if code ==' in (args.bundle/'change.patch').read_bytes()
    assert list(fixture.repo.iterdir())==[fixture.repo/'.git']
    with pytest.raises(gate.Refusal):
        gate.dispatch(args)


@pytest.mark.parametrize('paths',[
    {'services/hub/worker.py':b'pass\n'},
    {'adapters/bilibili.py':b'pass\n'},
    {'scripts/ops/cloud_maintenance/guard.py':b'pass\n'},
    {'config/hub.toml':b'# unsafe\n'},
    {'.github/workflows/CI.yml':b'# unsafe\n'},
    {'tests/test_observer_snapshot_v1.py':b'def test_x():pass\n'},
    {'.env':b'EXAMPLE=fake\n'},
    {MOD:('100755',CHANGE)},
    {MOD:('120000',b'../../unsafe\n')},
    {MOD:CHANGE+b'\nimport os\n'},
    {MOD:CHANGE.replace(b'return',b'__import__("subprocess"); return')},
    {MOD:CHANGE.replace(b'network',b'https://example.invalid')},
    {MOD:CHANGE.replace(b'network',b'example-secret-text')},
    {MOD:CHANGE.replace(b'OWNED_NETWORK_ERROR',b'ACCESS_TOKEN=' + b'x'*32)},
    {MOD:CHANGE.replace(b'network',b'network\x00')},
    {MOD:CHANGE.replace(b'network',b'network\r')},
    {MOD:CHANGE.replace(b'network\'',b'network\' # opaque payload')},
    {MOD:CHANGE.replace(b"return 'unknown'",b"while True: pass\n    return 'unknown'")},
])
def test_candidate_cannot_redefine_scope_or_add_capabilities(fixture,tmp_path,paths):
    args=options(fixture,tmp_path)
    args.head=fixture.revision(paths,[fixture.base])
    with pytest.raises((gate.Refusal,SyntaxError)):
        gate.dispatch(args)
    assert not args.bundle.exists()


def test_pinned_revision_and_lineage(fixture,tmp_path):
    args=options(fixture,tmp_path)
    for head in ('--upload-pack=fake','HEAD',args.base[:12],args.base,
                 fixture.revision({MOD:CHANGE},[args.base,args.head])):
        args.head=head
        with pytest.raises(gate.Refusal):
            gate.dispatch(args)
    assert not args.bundle.exists()


def test_proof_is_external_and_never_auto_deploys(fixture,tmp_path,monkeypatch):
    args=options(fixture,tmp_path)
    gate.dispatch(args)
    args.action='test'
    monkeypatch.setattr(gate,'sandbox',lambda files,image: COUNTS)
    simulated_test=gate.dispatch(args)
    args.action='review'
    with pytest.raises(gate.Refusal,match='UNTRUSTED_EVIDENCE'):
        gate.dispatch(args)
    args.proof_sha256=simulated_test['proof_sha256']
    assert gate.dispatch(args)['status']=='REVIEW_REQUIRED'
    args.proof.write_text('{}')
    with pytest.raises(gate.Refusal,match='UNTRUSTED_EVIDENCE'):
        gate.dispatch(args)


@pytest.mark.parametrize('change',['mismatch','extra','rebind','repo_path'])
def test_review_reconstructs_patch_from_pinned_objects(fixture,tmp_path,change,monkeypatch):
    args=options(fixture,tmp_path)
    gate.dispatch(args)
    args.action='test'
    monkeypatch.setattr(gate,'sandbox',lambda *a: pytest.fail('invalid test scope executed'))
    if change=='mismatch':
        (args.bundle/'change.patch').write_bytes(b'changed')
    elif change=='extra':
        (args.bundle/'extra').touch()
    elif change=='rebind':
        args.incident=str(uuid.uuid4())
    else:
        args.proof=args.repo/'forged.json'
    with pytest.raises(gate.Refusal):
        gate.dispatch(args)


def test_no_forged_stale_or_partial_evidence():
    bundle={'manifest.json':b'manifest'}
    proof=gate.proof_for(bundle,IMAGE,COUNTS,100)
    for changes in ({'at':999},{'at':0},{'counts':{}},{'counts':dict.fromkeys(COUNTS,False)},
                    {'network':'host'},{'failed':1},{'skipped':1},{'image':'unknown'},
                    {'harness_sha256':'untrusted'},{'manifest_sha256':'wrong'}):
        data=gate.wire({**json.loads(proof),**changes})
        with pytest.raises(gate.Refusal):
            gate.verify_proof(bundle, IMAGE, data, gate.sha(data), 101 if changes!={'at':0} else 100000)


def test_isolated_test_contract_has_no_host_mount_or_network(monkeypatch):
    cmds=[]
    def fake(args,**kw):
        cmds.append(args)
        if 'inspect' in args:
            return json.dumps(IMAGE).encode()+b' null'
        assert set(json.loads(kw['body']))==set(gate.SCOPE)|set(gate.TESTS)
        return gate.wire(COUNTS)
    monkeypatch.setattr(gate,'run',fake)
    assert gate.sandbox(dict.fromkeys((*gate.SCOPE,*gate.TESTS),b'# owned'),IMAGE)==COUNTS
    assert '--network=none' in cmds[-1] and '--read-only' in cmds[-1]
    assert '--pull=never' in cmds[-1] and '--cap-drop=ALL' in cmds[-1]
    assert not {'-v','--env','-e','--mount','--privileged'}.intersection(cmds[-1])
    with pytest.raises(gate.Refusal,match='PINNED_IMAGE_REQUIRED'):
        gate.check_image('some-unpinned-tag')
