"""A read-only schedule is evidence of a lookup, never a publication receipt."""
import json
import uuid

import pytest
from services.hub import observer_mcp_v1 as reader
from test_observer_snapshot_v1 import NOW, SOURCE, add_job, collect, owned


def wait_case(case, *, code='REPLAY_PART_PENDING_TRANSCODING',status='waiting',other=False):
    db=case['db']
    db.execute("""CREATE TABLE replay_part_lookup_schedule_v5(parent_job_id TEXT,status TEXT,
        first_seen REAL,deadline REAL,next_check REAL,polls_total INTEGER,active_child_id TEXT,record TEXT)""")
    group=add_job(case,'replay_parts_publish_parent_v5',status='upload_pending')
    part=add_job(case,'replay_part_publish_v5_p01',status='publish_unknown')
    db.execute("UPDATE jobs SET error_code='PUBLISH_UNKNOWN' WHERE job_id=?",(part,))
    db.execute("UPDATE replay_fifo_v4 SET publication_job_id=?, state='unknown'",(group,))
    db.execute('INSERT INTO replay_part_children_v5 VALUES(?,0,?)',(group,part))
    payload={'source_id':SOURCE if not other else 'other','parent_publish_job_id':part,
             'part_job_type':'replay_part_publish_v5_p01','publication_authorized':False}
    child=add_job(case,'replay_part_lookup_v5',source=part+':lookup:4',status='completed',payload=payload)
    db.execute('UPDATE jobs SET result=? WHERE job_id=?',(json.dumps(dict(
        parent_job_id=part,lookup_only=True,observed_state='pending_unverified',public_submits=0)),child))
    observation=dict(last_code=code,last_child_id=child,last_state='pending_unverified',evidence_sha256='f'*64,
                     candidate_external_id='BV1234567890',native_status_labels=['转码中','审核通过','not-public'],
                     arbitrary='secret-value-never-export')
    db.execute('INSERT INTO replay_part_lookup_schedule_v5 VALUES(?,?,?,?,?,4,NULL,?)',
               (part,status,NOW-100,NOW+3600,NOW+200,json.dumps(observation)))
    return part


def test_pending_bv_only_visible_as_candidate(owned):
    part=wait_case(owned)
    raw=collect(owned)
    body=reader.Snapshot.model_validate(raw).model_dump()
    part_row=next(v for v in body['jobs'] if v['job_id']==part)
    evidence=part_row['publication_lookup']
    assert evidence['candidate_bvid']=='BV1234567890' and evidence['labels']==['转码中','审核通过']
    assert part_row['state']=='publish_unknown' and not part_row['published_url']
    assert body['replays'][0]['publication_checks']==[evidence]
    assert not body['replays'][0]['published_urls']
    facts=next(i for i in reader.current_incidents(body) if i.get('job_id')==part)
    assert facts['severity']=='waiting' and facts['next_check_at']==NOW+200
    assert '审核通过' in facts['summary'] and '不重投' in facts['next_action']
    assert 'secret-value-never-export' not in json.dumps(raw)


@pytest.mark.parametrize('opts',[{'other':True},{'code':'UNTRUSTED_TEXT'}])
def test_unrelated_or_invalid_proof_preserves_unknown(owned,opts):
    part=wait_case(owned,**opts)
    body=reader.Snapshot.model_validate(collect(owned)).model_dump()
    assert not body['replays'][0]['publication_checks']
    assert next(i for i in reader.current_incidents(body) if i.get('job_id')==part)['code']=='PUBLISH_UNKNOWN'


def test_no_poll_is_promised_after_limit(owned):
    part=wait_case(owned,status='stalled',code='REPLAY_PART_LOOKUP_TIME_OR_POLL_LIMIT')
    body=reader.Snapshot.model_validate(collect(owned)).model_dump()
    fact=next(i for i in reader.current_incidents(body) if i.get('job_id')==part)
    assert fact['severity']=='blocked' and 'next_check_at' not in fact
