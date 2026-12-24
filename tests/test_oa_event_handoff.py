"""Use only simulated events, temporary stores and fake transports."""
import json
import os

import pytest

from scripts.ops import oa_event_handoff as box, oa_health as health


T = 1798084910


def report(tag='cleanup_succeeded', phase=('ok','verified'), clock=T):
    return health.summarize([dict(clock=clock, cycles=[clock-90],
        records=[dict(at=clock-8,event=tag,retention=phase[0],objects=phase[1])])],now=clock)


def test_project_only_enumerated_fields_preserves_actual_event_time():
    source = report()
    source['logs'] = 'private'
    source['checks']['subtitle']['response'] = 'private'
    source['checks']['cleanup']['last_pass']['path'] = 'private'
    raw = box.pack(source)
    assert b'private' not in raw and b'next_expected_at' not in raw
    document = box.validate(raw, T)
    assert document['as_of'] == T
    assert document['checks']['cleanup']['last_pass']['at'] == T-8
    assert document['checks']['subtitle']['last_observed_at'] == T-90


@pytest.mark.parametrize('event,phase', [
    ('cleanup_failed',('failed','not_started')),('cleanup_failed',('ok','failed')),
    ('cleanup_failed',('not_started','not_started')),('cleanup_incomplete',('ok','deadline')),
    ('cleanup_incomplete',('ok','batch_limit')),('cleanup_incomplete',('ok','unconfirmed')),
    ('cleanup_incomplete',('ok','blocked')),('cleanup_incomplete',('ok','deferred'))])
def test_incomplete_or_failed_not_normal(event,phase):
    item = box.validate(box.pack(report(event,phase)), T)['checks']['cleanup']
    assert item['state'] == ('unverified' if event=='cleanup_incomplete' else 'failed')
    assert item['last_observed_at'] is None


@pytest.mark.parametrize('field,bad',[('version','private'),('code','other'),('as_of',True),
                                      ('read_only',False),('as_of',T+6),('as_of',T-121),
                                      ('transport','unknown'),('private',{})])
def test_reject_unexpected_header_or_age(field,bad):
    doc=json.loads(box.pack(report()))
    doc[field]=bad
    with pytest.raises(ValueError):
        box.validate(box.encode(doc),T)


@pytest.mark.parametrize('field,value',[('state','private'),('state','failed'),('extra',True),
        ('failed_slots',False),('period_seconds',1),('sampled_at',T+1),('last_failure_at',T+1),
        ('last_pass',{'at':T-8,'retention':'ok','objects':'verified','extra':1})])
def test_reject_unexpected_channel_data(field,value):
    doc=json.loads(box.pack(report()))
    doc['checks']['cleanup'][field]=value
    with pytest.raises(ValueError):
        box.validate(box.encode(doc),T)


def test_reject_noncanonical_json_duplicate_fields_and_oversize():
    raw=box.pack(report())
    for bad in (raw+b'\n',b'{' + b'"as_of":1,'+raw[1:],b'a'*(box.LIMIT+1),b'{}',b'[]',b'null'):
        with pytest.raises(ValueError):
            box.validate(bad,T)


@pytest.mark.skipif(os.name!='posix',reason='POSIX handoff directory lock')
def test_install_atomic_no_regression_and_permission_checks(tmp_path):
    tmp_path.chmod(0o700)
    f=tmp_path/'shanghai.json'
    raw=box.pack(report())
    assert box.record(raw,T,f)==box.acknowledge(raw)
    assert f.stat().st_mode & 0o777 == 0o600
    first=f.stat().st_ino
    box.record(raw,T+1,f)
    assert f.stat().st_ino==first
    for data in (report(clock=T-1), report('cleanup_failed',('ok','failed')),report(clock=T+3)):
        if data['as_of']==T+3:
            data['checks']['cleanup']['last_pass']['at']-=30
            data['checks']['cleanup']['last_observed_at']-=30
        with pytest.raises(ValueError):
            box.record(box.pack(data),T+3,f)
    assert f.read_bytes()==raw
    second=box.pack(report(clock=T+9))
    box.record(second,T+9,f)
    assert f.read_bytes()==second
    link=tmp_path/'link'
    link.symlink_to(f)
    with pytest.raises((ValueError,OSError)):
        box.record(second,T+9,link)
    assert f.read_bytes()==second


@pytest.mark.parametrize('original,args', [
    ('', ['-c',box.COMMAND]),('unrelated', ['-c',box.COMMAND]),(box.COMMAND, []),
    (box.COMMAND,['-c',box.COMMAND,'unexpected'])])
def test_only_fixed_operation(original,args):
    with pytest.raises(ValueError):
        box.forward(original,args)


def test_no_network_on_missing_proof():
    with pytest.raises((ValueError,KeyError)):
        box.pack({'version':'oa-health-v1','as_of':T,'read_only':True,'code':'OA_SAMPLE_UNAVAILABLE'})
