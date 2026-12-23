// Standalone compatibility contracts. Only the in-memory synthetic DB is used.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const read = name => fs.readFile(new URL('../../legacy/' + name, import.meta.url), 'utf8');
const aliases = await read('api-worker-aliases.sql');
const reset = await read('owner-reset-claims.sql');
const db = await bootstrap();
try {
  const row = async (sql, args = []) => (await db.query(sql, args)).rows[0];
  const call = async (sql, args) => (await row('SELECT ' + sql + ' AS result', args)).result;
  const as = async (subject, role = 'authenticated') => {
    await db.exec('RESET ROLE');
    await db.query("SELECT set_config('request.jwt.claim.sub',$1,false)", [subject]);
    assert.ok(['anon', 'authenticated', 'service_role'].includes(role));
    await db.exec('SET ROLE ' + role);
  };
  const permissions = async name => (await row(`SELECT prosecdef,
    has_function_privilege('anon',oid,'EXECUTE') anon,
    has_function_privilege('authenticated',oid,'EXECUTE') member,
    has_function_privilege('service_role',oid,'EXECUTE') service
    FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname=$1`, [name]));
  const base = await permissions('st_cloud_worker_call');
  assert.equal(await permissions('st_cloud_worker_reset_claims'), undefined);
  assert.equal(await permissions('st_api_worker_call'), undefined);
  await db.exec(aliases);
  assert.deepEqual(await permissions('st_cloud_worker_call'), base);
  assert.deepEqual(await permissions('st_api_worker_call'),
                   {prosecdef:false, anon:true, member:true, service:false});
  assert.equal(await permissions('st_cloud_worker_reset_claims'), undefined);
  await db.exec(reset);
  assert.deepEqual(await permissions('st_cloud_worker_reset_claims'),
                   {prosecdef:true, anon:false, member:true, service:false});
  for (const [sql, error] of [[aliases, /Existing API alias/], [reset, /Existing reset/]]) {
    await assert.rejects(db.exec(sql), error);
    await db.exec('ROLLBACK');
  }
  assert.deepEqual(await permissions('st_cloud_worker_call'), base);
  console.log('PASS optional modules stay separate and refuse replacement');

  await db.exec("INSERT INTO st_members(auth_subject,display_name) VALUES ('fixture-reader','Reader')");
  await as('fixture-owner');
  const worker = await call("public.st_cloud_worker_create('Synthetic identity')");
  const project = await call("public.st_create_project('Synthetic project','')");
  await db.exec('RESET ROLE');
  const readWorker = () => row(`SELECT id,claimed_jobs,max_jobs,expires_at,active,deleted_at,
     created_at,created_by FROM st_cloud_workers WHERE id=$1`, [worker.id]);
  const owner = (await readWorker()).created_by;
  const task = (await row(`INSERT INTO st_tasks(project_id,title,kind,created_by)
        VALUES($1,'Synthetic task','translate',$2) RETURNING id`, [project, owner])).id;
  const job = (await row(`INSERT INTO st_cloud_jobs(project_id,task_id,requested_by,worker_id,
     file_name,byte_size,mime_type,sha256,max_video_seconds,max_text_requests,max_secondary_requests,state)
     VALUES($1,$2,$3,$4,'fixture.mp4',32,'video/mp4',repeat('f',64),1200,400,40,'queued') RETURNING id`,
     [project,task,owner,worker.id])).id;
  const rpc = reason => call('public.st_cloud_worker_reset_claims($1,$2)',[worker.id,reason]);
  const delegated = 'public.st_api_worker_call($1,$2,$3,$4)';
  for (const [subject, role] of [['','anon'],['','service_role'],['fixture-reader','authenticated']]) {
    await as(subject,role);
    await assert.rejects(db.query('SELECT id FROM st_api_workers'), {code:'42501'});
    await assert.rejects(rpc('test reason'), {code:'42501'});
  }
  await as('', 'anon');
  await assert.rejects(call(delegated,[worker.key,'claim',null,{}]),/Exact job required/);
  await assert.rejects(call(delegated,[worker.key,'claim',job,{}]),/Updated per-job worker required/);
  await db.exec('RESET ROLE; REVOKE EXECUTE ON FUNCTION public.st_cloud_worker_call(text,text,uuid,jsonb) FROM anon');
  await as('', 'anon');
  await assert.rejects(call(delegated,[worker.key,'claim',job,{}]),{code:'42501'});
  console.log('PASS alias obeys existing identity, per-job checks and revocation');

  await db.exec('RESET ROLE');
  await db.query('UPDATE st_cloud_workers SET claimed_jobs=1 WHERE id=$1',[worker.id]);
  const before = await readWorker();
  await as('fixture-owner');
  for (const reason of [null,'','  ','x'.repeat(301)]) await assert.rejects(rpc(reason),/操作原因/);
  await assert.rejects(rpc('maintenance'),/未完成任务/);
  await db.exec('RESET ROLE');
  await db.query("UPDATE st_cloud_jobs SET state='cancelled',lease_until=now()+interval '1 minute' WHERE id=$1",[job]);
  await as('fixture-owner');
  await assert.rejects(rpc('maintenance'),/有效租约/);
  await db.exec('RESET ROLE');
  await db.query('UPDATE st_cloud_jobs SET lease_until=NULL WHERE id=$1',[job]);
  assert.deepEqual(await readWorker(),before);
  const jobSnapshot = () => row('SELECT * FROM st_cloud_jobs WHERE id=$1',[job]);
  const beforeJob = await jobSnapshot();
  await as('fixture-owner');
  assert.equal((await rpc('maintenance')).claimed_jobs,0);
  assert.equal((await rpc('repeat')).claimed_jobs,0);
  await db.exec('RESET ROLE');
  assert.deepEqual(await readWorker(),{...before,claimed_jobs:0});
  assert.deepEqual(await jobSnapshot(),beforeJob);
  const log = (await db.query(`SELECT metadata FROM st_audit_events WHERE entity_id=$1
     AND entity_table='st_cloud_workers' AND metadata->>'action'='worker_reset_claims'`,[worker.id])).rows;
  assert.deepEqual(log,[{metadata:{action:'worker_reset_claims',reason:'maintenance',
    before_claimed_jobs:1,after_claimed_jobs:0,max_jobs:before.max_jobs}}]);
  console.log('PASS authorized maintenance refuses in-flight work, preserves history and audits changes once');
} finally {
  await db.close();
}
