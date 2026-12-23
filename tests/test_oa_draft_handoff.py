"""Owned upload: pass the exact source identity and retain material on failure."""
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
