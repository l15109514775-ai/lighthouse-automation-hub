// Owned data in an in-memory PGlite only. No URLs are read and no providers are called.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const root = new URL('../../database/',import.meta.url);
const read = name => fs.readFile(new URL(name,root),'utf8');
const files = JSON.parse(await read('migrations.json')).filter(n => parseInt(n,10)<50);
files.push(...(await fs.readdir(new URL('migrations/',root))).filter(n=>/^0[56]\d_.*\.sql$/.test(n)).sort());
const up = await read('migrations/072_subtitle_queue.sql');
const down = await read('rollback/rollback_072_subtitle_queue.sql');
const db = await bootstrap({installSql:(await Promise.all(files.map(n=>read('migrations/'+n)))).join('\n')});
const row = async (sql,...params) => (await db.query(sql,params)).rows[0];
const snapshot = async () => row("SELECT oid,proowner,(SELECT array_agg(v::text ORDER BY v::text) FROM unnest(proacl) v) AS acl,proconfig::text,prosecdef,md5(prosrc) AS body FROM pg_proc WHERE oid='public.st_subtitle_auto_decide(text,integer)'::regprocedure");
let passed=0;
function pass(label) {console.log('PASS',++passed,label)}
async function isolated(label,check) {
  await db.exec('BEGIN');
  try {await check()}
  finally {await db.exec('ROLLBACK')}
  pass(label);
}
async function failScript(command,re) {
  await assert.rejects(db.exec(command),re);
  await db.exec('ROLLBACK');
}

async function run() {
  const baseline=await snapshot();
  await db.exec("REVOKE EXECUTE ON FUNCTION public.st_subtitle_auto_decide(text,integer) FROM anon");
  await failScript(up,/072 unexpected/);
  assert.equal((await row("SELECT to_regclass('public.st_subtitle_auto_runs_request_once') AS idx")).idx,null);
  await db.exec("GRANT EXECUTE ON FUNCTION public.st_subtitle_auto_decide(text,integer) TO anon");
  pass('refuse drift before creating the index');
  await db.exec(up);
  const upgraded=await snapshot();
  assert.notEqual(upgraded.body,baseline.body);
  assert.deepEqual({...upgraded,body:baseline.body},baseline);
  await failScript(up,/072 unexpected/);
  assert.deepEqual(await snapshot(),upgraded);
  pass('upgrade preserves RPC identity, search path, privileges and rejects duplicate application');

  await db.exec("SELECT set_config('request.jwt.claim.sub','fixture-owner',false); SET ROLE authenticated");
  const worker=(await row("SELECT st_cloud_worker_create('Offline worker') AS w")).w;
  await db.exec("RESET ROLE");
  const member=(await row("INSERT INTO st_members(auth_subject,display_name) VALUES('member-a','Member A') RETURNING id")).id;
  const owner=(await row("SELECT id FROM st_members WHERE auth_subject='fixture-owner'")).id;
  await row("INSERT INTO st_member_roles SELECT $1,'contributor',now()",member);
  await row("SELECT st_subtitle_auto_policy_set($1,true,4,2400)",member);
  async function poll(limit=3) {
    return (await row("SELECT st_subtitle_auto_decide($1,$2) AS result",worker.key,limit)).result;
  }
  async function submit(age,seconds=50,who=member) {
    const id=(await row(`INSERT INTO st_subtitle_requests
      (requested_by,stream_title,timestamp_label,file_name,mime_type,byte_size,sha256,declared_seconds,created_at)
      VALUES($1,'Synthetic replay','20:00','fixture.mp4','video/mp4',1500,repeat('0',64),$2,now()-make_interval(mins=>$3))
      RETURNING id`,who,seconds,age)).id;
    const file='requests/'+id+'/part-0000';
    await row(`INSERT INTO storage.objects(bucket_id,name,owner_id,metadata) VALUES
       ('subtitle-inputs',$1,'',$2::jsonb)`,file,JSON.stringify({size:1500,mimetype:'video/mp4'}));
    const sources=[{path:file,byte_size:1500,url:'https://example-env.api.tcloudbasegateway.com/v1/storages/object/sign/subtitle-inputs/'+file+'?fixture'}];
    await row("SELECT st_subtitle_source_check($1,$2::jsonb)",id,JSON.stringify(sources));
    await row("UPDATE st_subtitle_requests SET state='pending',sources=$1::jsonb,upload_until=created_at+interval '1 day' WHERE id=$2",JSON.stringify(sources),id);
    return id;
  }
  await isolated('invalid worker denied',async()=>{
    await assert.rejects(row("SELECT st_subtitle_auto_decide('invalid',1)"),{code:'42501'});
  });
  await assert.rejects(poll(0),/自动审批批量无效/);
  await isolated('three ineligible predecessors no longer hide the fourth request',async()=>{
    for(const age of [6,5,4])await submit(age,30,owner);
    const first=await submit(3);
    const second=await submit(2);
    const result=await poll(1);
    assert.deepEqual(result.approved.map(x=>x.request_id),[first]);
    assert.deepEqual((await poll(1)).approved.map(x=>x.request_id),[second]);
    assert.equal((await row("SELECT count(*)::int AS n FROM st_subtitle_requests WHERE state='pending'")).n,3);
  });
  await isolated('one corrupt source and one overlong video do not block smaller eligible work',async()=>{
    await row("SELECT st_subtitle_auto_limits_set(true,10,120)");
    const broken=await submit(5);
    await row("UPDATE st_subtitle_requests SET sources='[]'::jsonb WHERE id=$1",broken);
    await submit(4,130);
    const eligible=await submit(3,120);
    const result=await poll(1);
    assert.equal(result.invalid_sources,1);
    assert.deepEqual(result.approved.map(x=>x.request_id),[eligible]);
    const next=await poll(1);
    assert.equal(next.state,'daily_seconds_exhausted');
    assert.deepEqual(next.queued,result.queued);
  });
  await isolated('exhaustion blocks new approvals but preserves existing work; explicit stop remains a stop',async()=>{
    await row("SELECT st_subtitle_auto_limits_set(true,1,1200)");
    await submit(5);await submit(4);
    const [job]=(await poll()).queued;
    assert.ok(job);
    const second=await poll();
    assert.equal(second.state,'daily_jobs_exhausted');
    assert.deepEqual(second.queued,[job]);
    assert.deepEqual(second.approved,[]);
    await row("SELECT st_subtitle_auto_limits_set(false,1,1200)");
    const disabled=await poll();
    assert.equal(disabled.state,'disabled');
    assert.deepEqual(disabled.queued,[]);
    await row("SELECT st_subtitle_auto_limits_set(true,1,1200)");
    await row("UPDATE st_cloud_jobs SET state='waiting_reconciliation' WHERE id=$1",job);
    assert.deepEqual((await poll()).queued,[]);
  });
  await isolated('deleted or suspended approvals never enqueue',async()=>{
    await submit(2);
    await row("SELECT st_subtitle_auto_policy_set_deleted($1,true)",member);
    assert.deepEqual((await poll()).approved,[]);
    await row("SELECT st_subtitle_auto_policy_set_deleted($1,false)",member);
    assert.deepEqual((await poll()).approved,[]);
    await row("SELECT st_subtitle_auto_policy_set($1,true,3,2400)",member);
    await row("UPDATE st_members SET state='suspended' WHERE id=$1",member);
    assert.deepEqual((await poll()).approved,[]);
  });
  await isolated('25-hour incoming sources stay pending; valid source expires relative to upload, not approval',async()=>{
    const old=await submit(1500), valid=await submit(480);
    const result=await poll();
    assert.deepEqual(result.approved.map(x=>x.request_id),[valid]);
    assert.equal((await row("SELECT state FROM st_subtitle_requests WHERE id=$1",old)).state,'pending');
    const rec=await row(`SELECT j.source_expires_at=r.created_at+interval '23 hours' AS bounded, j.sources=r.sources AS unchanged
      FROM st_subtitle_requests r JOIN st_cloud_jobs j ON j.id=r.job_id WHERE r.id=$1`,valid);
    assert.deepEqual(rec,{bounded:true,unchanged:true});
  });
  await isolated('a legacy queue deadline cannot revive original stale URLs; actual owner refresh is separate',async()=>{
    const id=await submit(5);
    const [job]=(await poll()).queued;
    await row("UPDATE st_subtitle_requests SET created_at=now()-interval '25 hours' WHERE id=$1",id);
    assert.deepEqual((await poll()).queued,[]);
    const sources=(await row("SELECT sources FROM st_subtitle_requests WHERE id=$1",id)).sources;
    sources[0].url+='-renewed';
    await row("SELECT st_subtitle_request_refresh($1,$2::jsonb)",id,JSON.stringify(sources));
    assert.deepEqual((await poll()).queued,[job]);
    await row("UPDATE st_cloud_jobs SET source_expires_at=now()-interval '1 minute' WHERE id=$1",job);
    assert.deepEqual((await poll()).queued,[]);
  });
  await isolated('worker allowance reserved by queue; no extra approval or duplicate project',async()=>{
    await row("UPDATE st_cloud_workers SET max_jobs=1 WHERE id=$1",worker.id);
    await submit(3);await submit(2);
    const first=await poll();
    assert.equal(first.approved.length,1);
    const next=await poll();
    assert.deepEqual(next.approved,[]);
    assert.deepEqual(next.queued,first.queued);
    assert.deepEqual(await row(`SELECT (SELECT count(*)::int FROM st_projects) AS projects,
      (SELECT count(*)::int FROM st_tasks) AS tasks,(SELECT count(*)::int FROM st_subtitle_auto_runs) AS runs`),
      {projects:1,tasks:1,runs:1});
    await assert.rejects(row(`INSERT INTO st_subtitle_auto_runs(request_id,member_id,job_id,seconds)
      SELECT request_id,member_id,job_id,seconds FROM st_subtitle_auto_runs`),{code:'23505'});
  });
  await isolated('Beijing midnight does not depend on the RPC session time zone',async()=>{
    await db.exec("SET LOCAL TIME ZONE 'UTC'");
    await row("SELECT st_subtitle_auto_limits_set(true,1,1200)");
    await submit(5);await submit(4);
    const [job]=(await poll()).queued;
    await row(`UPDATE st_subtitle_auto_runs SET decided_at=
      (date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai') WHERE job_id=$1`,job);
    assert.equal((await poll()).state,'daily_jobs_exhausted');
    await db.exec("SET LOCAL TIME ZONE 'America/New_York'");
    assert.equal((await poll()).state,'daily_jobs_exhausted');
    await row("UPDATE st_subtitle_auto_runs SET decided_at=decided_at-interval '1 second' WHERE job_id=$1",job);
    assert.equal((await poll()).approved.length,1);
  });
  await isolated('member-specific budget is checked again for each candidate',async()=>{
    await row("SELECT st_subtitle_auto_policy_set($1,true,3,80)",member);
    await submit(6,60);await submit(5,30);await submit(4,20);
    assert.equal((await poll()).approved.length,2);
    assert.equal((await row("SELECT sum(seconds)::int AS n FROM st_subtitle_auto_runs")).n,80);
  });
  await isolated('worker role may only receive its own live jobs and may not substitute a revoked worker',async()=>{
    const other=(await row("SELECT st_cloud_worker_create('Alternative fixture') AS w")).w;
    await submit(2);
    await db.exec('SET LOCAL ROLE anon');
    const first=await poll();
    assert.equal(first.approved.length,1);
    assert.deepEqual((await row('SELECT st_subtitle_auto_decide($1) AS w',other.key)).w.queued,[]);
    await db.exec('RESET ROLE');
    await row('SELECT st_cloud_worker_revoke($1)',worker.id);
    await assert.rejects(poll(),{code:'42501'});
  });
  await isolated('competing calls in one PGlite connection see one admission and one queue ID',async()=>{
    await submit(3);
    // PGlite serialises incoming promises. The unique-index and CAS tests
    // below are additional checks, not claims of real multi-session coverage.
    const both=await Promise.all([poll(1),poll(1)]);
    assert.equal(both.flatMap(x=>x.approved).length,1);
    assert.equal(both[0].queued.length,1);
    assert.deepEqual(both[0].queued,both[1].queued);
    assert.equal((await row('SELECT count(*)::int AS n FROM st_subtitle_notifications WHERE event=\'approved\'')).n,1);
  });
  await isolated('a skipped approval update cannot leave an unrelated project, job or notification',async()=>{
    await submit(2);
    await db.exec(`CREATE FUNCTION public.synthetic_skip() RETURNS trigger LANGUAGE plpgsql AS $skip$
        BEGIN RETURN NULL; END; $skip$;
        CREATE TRIGGER synthetic_skip BEFORE UPDATE ON public.st_subtitle_requests
        FOR EACH ROW EXECUTE FUNCTION public.synthetic_skip();
        SAVEPOINT poll`);
    await assert.rejects(poll(),{code:'40001'});
    await db.exec('ROLLBACK TO SAVEPOINT poll');
    assert.deepEqual(await row(`SELECT (SELECT count(*)::int FROM st_projects) AS projects,
      (SELECT count(*)::int FROM st_cloud_jobs) AS jobs,
      (SELECT count(*)::int FROM st_subtitle_notifications WHERE event='approved') AS notices`),
      {projects:0,jobs:0,notices:0});
  });
  await isolated('revoked project is never returned from queue regardless of quota',async()=>{
    await submit(1);
    const first=await poll();
    assert.equal(first.queued.length,1);
    await row("UPDATE st_projects SET deleted_at=now() WHERE id=(SELECT project_id FROM st_cloud_jobs WHERE id=$1)",first.queued[0]);
    assert.deepEqual((await poll()).queued,[]);
  });
  await isolated('failure after provisional writes rolls back all related state',async()=>{
    await submit(3);
    await db.exec(`CREATE FUNCTION public.synthetic_abort() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'offline abort'; END; $$;
        CREATE TRIGGER abort_run BEFORE INSERT ON public.st_subtitle_auto_runs FOR EACH ROW EXECUTE FUNCTION public.synthetic_abort();
        SAVEPOINT poll`);
    await assert.rejects(poll(),/offline abort/);
    await db.exec('ROLLBACK TO SAVEPOINT poll');
    assert.deepEqual(await row(`SELECT (SELECT count(*)::int FROM st_projects) AS projects,
      (SELECT count(*)::int FROM st_tasks) AS tasks,(SELECT count(*)::int FROM st_cloud_jobs) AS jobs,
      (SELECT count(*)::int FROM st_subtitle_requests WHERE state='pending') AS pending`),
      {projects:0,tasks:0,jobs:0,pending:1});
  });
  await submit(4);
  const before=(await poll()).queued;
  await db.exec(down);
  assert.deepEqual(await snapshot(),baseline);
  await db.exec(up);
  assert.deepEqual(await snapshot(),upgraded);
  assert.deepEqual((await poll()).queued,before);
  assert.equal((await row("SELECT count(*)::int AS n FROM st_subtitle_auto_runs")).n,1);
  pass('rollback and reapply preserve real queue rows and RPC metadata');
}
try {
 await run();
 console.log('TOTAL',passed);
} catch(e) {
 console.error(e.name,e.code,e.message,e.where?.split('\n').slice(-2),e.stack?.split('\n').filter(line=>line.includes('subtitle-queue.mjs')));
 process.exitCode=1;
} finally {
 await db.close();
}
