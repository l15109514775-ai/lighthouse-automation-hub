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
