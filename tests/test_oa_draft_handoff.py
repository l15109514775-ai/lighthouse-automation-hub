"""Owned upload: pass the exact source identity and retain material on failure."""
import pytest
import hashlib
import io
import json
from types import SimpleNamespace
import uuid

from test_oa_attempt_recovery import app


def test_upload_does_not_offer_unbound_legacy_content(app,monkeypatch):
    job_id=str(uuid.uuid4())
    data=b'synthetic owned upload'
    job=dict(id=job_id, title='fixture', description='fixture', source='owned',
             path='tmp', bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
             links=['https://oa.invalid/v1/storages/object/sign/subtitle-deliveries/tmp/part-0000'])
    monkeypatch.setattr(app.shutil,'disk_usage',lambda _:SimpleNamespace(free=30_000_000_000))
    monkeypatch.setattr(app.http,'open',lambda *a,**kw:io.BytesIO(data))
    events=[]
    def rpc(action,*a,**kw):
        events.append(action)
        if action=='claim':return job
        assert action=='needs_check'
    def stop(*a,**kw):
        raise app.subprocess.TimeoutExpired('owned',1)
    app.rpc=rpc
    monkeypatch.setattr(app.subprocess,'run',stop)
    app.cycle()
    folder=app.STATE/job_id
    spec=json.loads((folder/'draft.json').read_text())
    assert (spec['sha256'],spec['bytes'])==(job['sha256'],len(data))
    assert (folder/spec['filename']).read_bytes()==data
    assert events==['claim','needs_check'] and not (folder/'saved.json').exists()


@pytest.mark.parametrize("lane", ["review", "dynamic"])
def test_final_authorization_is_bound_to_job_attempt_and_revision(app, lane):
    key, job = str(uuid.uuid4()), str(uuid.uuid4())
    revision = 'a'*64 if lane == 'review' else ''
    parent = app.STATE / ('dynamic' if lane == 'dynamic' else '') / job
    parent.mkdir(parents=True)
    marker = parent / ('pending' if lane == 'dynamic' else 'publication-pending.json')
    assert not app.check_selected(lane, job, revision)
    app.durable(marker, key)
    assert not app.check_selected(lane, '../' + job, revision)
    assert not app.check_selected(lane, job, 'invalid')
    def rpc(action, attempt, ident, **options):
        assert (action, attempt, ident) == ('check_publish', key, job)
        assert options == dict(**app.LANES[lane][0], data=revision or None)
        return response
    app.rpc = rpc
    for response in (None, {}, {'allowed': 1}, {'allowed': False}, {'allowed': True, 'extra': False}):
        assert not app.check_selected(lane, job, revision)
    response = {'allowed': True}
    assert app.check_selected(lane, job, revision)
    def changed(*args, **kwargs):
        marker.write_text(str(uuid.uuid4()))
        return rpc(*args, **kwargs)
    app.rpc = changed
    assert not app.check_selected(lane, job, revision)


def test_cycle_signals_are_per_lane_and_do_not_contain_rpc_errors(app, monkeypatch):
    monkeypatch.setattr(app.time, 'time', lambda: 123400)
    app.dynamic_cycle = app.reviewed_cycle = app.cycle = lambda: None
    app.run_cycles()
    monkeypatch.setattr(app.time, 'time', lambda: 137800)
    def denied():
        raise app.urllib.error.HTTPError('private',403,'private',{},None)
    def stalled():
        raise app.HubError('OA_CLAIM_LOOKUP_UNRESOLVED')
    app.cycle = denied
    app.dynamic_cycle = stalled
    app.reviewed_cycle = lambda:'inspect'
    app.run_cycles()
    for lane, state, code in [('dynamic','unresolved','INTENT'),('draft','auth_failed','AUTH'),('review','unresolved','RECEIPT')]:
        item = json.loads((app.STATE/('health-'+lane+'.json')).read_bytes())
        assert item == dict(lane=lane, version=1, state=state, code=code,
                            started_at=137800, finished_at=137800, last_success_at=123400)


def test_unwritable_health_path_does_not_block_consumption(app, capsys):
    calls = []
    app.cycle = app.reviewed_cycle = app.dynamic_cycle = lambda: calls.append(1)
    (app.STATE/'health-review.json').mkdir()
    app.run_cycles()
    assert calls == [1,1,1]
    assert 'OA_HEALTH_WRITE_FAILED' in capsys.readouterr().out


def submission(app, bvid):
    job, attempt = str(uuid.uuid4()), str(uuid.uuid4())
    folder = app.STATE / job
    folder.mkdir()
    marker = folder / 'publication-pending.json'
    app.durable(marker, attempt)
    image = b'owned preview'
    (folder / 'review.jpg').write_bytes(image)
    intent = dict(version=2, attempt=attempt, revision=hashlib.sha256(image).hexdigest())
    shared = dict(version=2, uid=app.UID, id=job, draftId='123', sha256='a'*64)
    receipt = dict({**shared, **intent}, bvid=bvid, state='submitted', publiclyVerified=False)
    for file, info in [('submit-intent',intent),('saved.json',dict(shared,state='saved')),('submitted.json',receipt)]:
        app.durable(folder / file, json.dumps(info))
    return marker, receipt


@pytest.mark.parametrize('bvid',[None,'BV0123456789'])
def test_review_ack_lost_can_settle_only_the_same_evidence(app,bvid):
    marker, receipt = submission(app,bvid)
    events = []
    def rpc(action, attempt, ident, **options):
        assert (action, attempt, ident) == ('submitted_v2',receipt['attempt'],receipt['id'])
        assert options['review']
        payload = json.loads(options['data'])
        assert payload == dict(version=2,revision=receipt['revision'],sha256=receipt['sha256'],draft_id='123',bvid=bvid)
        events.append(payload)
        if len(events)==1:
            raise TimeoutError()
        if len(events)==2:
            return {'state':'submitted','bvid':'BV9876543210'}
        return {'state':'submitted','bvid':bvid}
    app.rpc=rpc
    with pytest.raises(TimeoutError):
        app.reviewed_cycle()
    with pytest.raises(app.HubError,match='OA_CLAIM_RECEIPT_CONFLICT'):
        app.reviewed_cycle()
    assert marker.exists() and app.settle_review(marker)=='submitted'
    assert not marker.exists() and (marker.parent/'publication-reported.json').is_file()
    assert events[0]==events[1]==events[2]


@pytest.mark.parametrize('field,value',[
    ('attempt',str(uuid.uuid4())),('revision','a'*64),('uid','wrong'),('id',str(uuid.uuid4())),
    ('state','unknown'),('draftId','888'),('bvid','javascript:bad'),('sha256','b'*64),
    ('publiclyVerified',True),('version',1)])
def test_mismatched_or_legacy_receipts_cannot_mark_success(app,field,value):
    marker, receipt = submission(app,'BV0123456789')
    receipt[field]=value
    (marker.parent/'submitted.json').write_text(json.dumps(receipt))
    with pytest.raises(app.HubError,match='OA_CLAIM_RECEIPT_CONFLICT'):
        app.reviewed_cycle()
    assert marker.exists()


@pytest.mark.parametrize('clicked', [True,False])
def test_lost_browser_result_never_claims_success(app,clicked):
    marker,receipt = submission(app,None)
    (marker.parent/'submitted.json').unlink()
    if not clicked:
        (marker.parent/'submit-intent').unlink()
    actions=[]
    def rpc(action,*args,**opts):
        actions.append(action)
        return {}
    app.rpc=rpc
    expected='unknown' if clicked else 'blocked'
    assert app.settle_review(marker)==expected and actions==[expected]


def test_refused_preview_cannot_mask_another_draft(app):
    jobs=[str(uuid.uuid4()) for i in range(2)]
    for job in jobs:
        parent=app.STATE/job
        parent.mkdir()
        for file in ('preview-request','saved.json'):
            (parent/file).touch()
        (parent/'review.jpg').write_bytes(b'preview')
        app.durable(parent/'reported.json',json.dumps(dict(id=job,attempt=str(uuid.uuid4()))))
    processed=[]
    def rpc(action,attempt,job=None,**kw):
        if action=='preview':
            processed.append(job)
            if len(processed)==1:
                raise app.urllib.error.HTTPError('private',400,'private',{},None)
        else:
            assert action in ('claim','recover')
    app.rpc=rpc
    assert app.reviewed_cycle()=='inspect' and len(processed)==2
    assert (app.STATE/processed[0]/'preview-blocked').exists()
    assert (app.STATE/processed[1]/'preview-delivered').exists()
