// Offline only. Exercise the 079 contract with and without 081 in one PGlite instance.
import assert from 'node:assert/strict';
import {createHash, randomUUID} from 'node:crypto';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const database = new URL('../../database/', import.meta.url);
const read = file => fs.readFile(new URL(file, database), 'utf8');
const up = await read('migrations/081_oa_submission_receipts.sql');
const down = await read('rollback/rollback_081_oa_submission_receipts.sql');
const db = await bootstrap();
const query = async (sql, ...args) => (await db.query(sql, args)).rows;
const value = async (sql, ...args) => Object.values((await query(sql, ...args))[0])[0];
const key = randomUUID();
const rpc = (action, {attempt, id}, data = null, token = key) =>
  value('select st_submission_worker($1,$2,$3,$4,$5)', token, action, attempt, id, data);
const review = ({id}, revision = null) => value('select st_submission_review($1,$2)', id, revision);
const approve = job => review(job, job.revision);
const claim = job => rpc('claim', {attempt:job.attempt, id:null});
const check = job => rpc('check_publish', job, job.revision);
const report = (job, body = job.data) => rpc('submitted_v2', job, JSON.stringify(body));
const defs = () => query(`select oid,proname,proowner,proacl::text,prosecdef,proconfig,provolatile,prosrc
  from pg_proc where pronamespace='public'::regnamespace
  and proname in ('st_submission_worker','st_submission_review','st_draft_access','st_purge_busy') order by oid`);
const meta = defs => defs.map(({prosrc, ...rest}) => rest);
const snapshot = (withEvidence = true) => Promise.all(['st_project_drafts','st_draft_reviews','st_uploads','st_source_retention',
  'st_claims','st_draft_allow','st_oa_empty_claims',...(withEvidence ? ['st_oa_submission_receipts'] : [])]
  .map(t => query('select to_jsonb(x) from ' + t + ' x order by 1')));
const fresh = async (sql, fn) => {
  await db.exec('begin');
  try { await db.exec(sql); await fn(); } finally { await db.exec('rollback'); }
};
async function rejectedDDL(sql, reason = /081 OA definition or ACL drift/) {
  await assert.rejects(() => db.exec(sql), reason);
  await db.exec('rollback');
}
const denied = e => e.code === '42501';
const jpeg = Buffer.from('ffd8ff' + 'ab'.repeat(1100) + 'ffd9', 'hex');
const revision = createHash('sha256').update(jpeg).digest('hex');
let seq = 0, passed = 0;
const pass = label => console.log('PASS', ++passed, label);
async function fixture() {
  const id = randomUUID(), attempt = randomUUID(), saved = randomUUID(), draft_id = String(++seq);
  const sha256 = createHash('sha256').update('sample ' + seq).digest('hex');
  const project = await value("insert into st_projects(title,created_by) values('owned',st_actor()) returning id");
  const task = await value(`insert into st_tasks(project_id,title,kind,state,created_by)
    values($1,'owned','publish','submitted',st_actor()) returning id`, project);
  await query(`insert into st_claims(project_id,task_id,member_id,claimed_at)
    values($1,$2,st_actor(),now()-interval '1 hour')`, project, task);
  await query(`insert into st_uploads(id,task_id,project_id,member_id,file_name,object_path,mime_type,byte_size,sha256,created_at)
    values($1,$2,$3,st_actor(),'sample.mp4',$4,'video/mp4',1500,$5,now()-interval '30 minutes')`, id, task, project, id, sha256);
  await query(`insert into st_project_drafts(id,task_id,member_id,title,description,source_url,state,attempt)
    values($1,$2,st_actor(),'sample','sample','https://example.invalid/sample','saved',$3)`, id, task, saved);
  await rpc('preview', {id,attempt:saved}, jpeg.toString('base64'));
  const source = await value("select id from st_source_retention where source_kind='oa_draft' and source_id=$1",id);
  const data = {version:2,revision,sha256,draft_id,bvid:'BV1Aa2Bbc3Z9'};
  return {id,attempt,revision,data,project,task,source};
}
async function publishing() {
  const job = await fixture();
  assert.deepEqual(await approve(job), {state:'approved'});
  assert.deepEqual(await claim(job), {id:job.id, revision});
  return job;
}
async function busy(job, expected) {
  for (const kind of ['project','task','source'])
    assert.equal(await value('select st_purge_busy($1,$2)', kind, job[kind]), expected);
}

try {
  const files = await fs.readdir(new URL('migrations/', database));
  for (let n = 50; n <= 79; n++) {
    const selected = files.filter(f => f.startsWith('0' + n + '_'));
    assert.equal(selected.length, 1);
    await db.exec(await read('migrations/' + selected[0]));
  }
  await db.exec("select set_config('request.jwt.claim.sub','fixture-owner',false)");
  await query("insert into st_draft_worker_auth(hash) values(encode(sha256(convert_to($1,'UTF8')),'hex'))", key);
  await db.exec("select st_publication_permission_set(st_actor(),'publish',true)");
  const old = [];
  for (const action of ['submitted','unknown','blocked']) {
    const job = await publishing();
    await rpc(action,job);
    old.push(job);
  }
  const legacy = await review(old[0]);
  const original = await defs(), before = await snapshot(false);
  await rejectedDDL(up.replace("evidence:=p_data::json", "evidence:='{}'::json"));
  assert.equal(await value("select to_regclass('public.st_oa_submission_receipts')"), null);
  await db.exec(up);
  const installed = await defs();
  assert.deepEqual(meta(installed), meta(original));
  assert.deepEqual(await snapshot(false), before);
  await rejectedDDL(up);
  for (const role of ['anon','authenticated','service_role']) {
    await db.exec('set role ' + role);
    await assert.rejects(() => query('select * from st_oa_submission_receipts'), denied);
    await assert.rejects(() => query('delete from st_oa_submission_receipts'), denied);
    if (role !== 'authenticated') await assert.rejects(() => review(old[0]), denied);
    await db.exec('reset role');
  }
  pass('atomic installation, unchanged RPC identities and grants, app roles cannot access the evidence table');
  for (const job of old) await assert.rejects(() => report(job));
  assert.deepEqual(await review(old[0]), legacy);
  assert.deepEqual(await snapshot(false), before);
  assert.equal(await value('select count(*) from st_oa_submission_receipts'), 0);
  pass('no backfill for historical submitted, unknown or blocked jobs');

  const a = await fixture();
  const reclaim = `update st_claims set released_at=now() where released_at is null;
    insert into st_claims(project_id,task_id,member_id,claimed_at)
    select project_id,task_id,member_id,now()-interval '10 minutes' from st_claims`;
  await fresh(reclaim, () => assert.rejects(() => approve(a), /稿件或权限已变化/));
  await approve(a);
  await fresh(reclaim, async () => assert.equal(await claim(a), null));
  assert.deepEqual(await claim(a), {id:a.id,revision});
  await fresh(reclaim, async () => assert.deepEqual(await check(a), {allowed:false}));
  assert.deepEqual(await check(a), {allowed:true});
  await rejectedDDL(down, /in-flight/);
  pass('a later claim by the same member cannot approve, take or publish an earlier screenshot');

  const b = await publishing(), base = a.data;
  const claimed = await snapshot();
  const raw = JSON.stringify(base);
  for (const text of [null, '', '{', 'null', '[]', 'true', JSON.stringify(raw), ' '.repeat(2050)+raw,
      raw.replace('{"version":2', '{"version":2,"version":2'), raw.replace('"version":2', '"version":2.0')]) {
    await assert.rejects(() => rpc('submitted_v2',a,text));
  }
  for (const field of Object.keys(base)) {
    const partial = {...base}; delete partial[field];
    await assert.rejects(() => report(a,partial));
  }
  for (const patch of [
    {other:1},{version:1},{version:'2'},{version:null},{revision:revision.toUpperCase()},{revision:'0'.repeat(64)},
    {revision:null},{sha256:b.data.sha256},{sha256:null},{sha256:'x'.repeat(64)},{sha256:'0'.repeat(63)},
    {draft_id:1},{draft_id:null},{draft_id:'1'.repeat(19)},{draft_id:'01'},{draft_id:'0'},{draft_id:'1\n'},
    {bvid:''},{bvid:'bv1Aa2Bbc3Z9'},{bvid:'BV123456789'},{bvid:'BV123456789!'},{bvid:123},{bvid:false}
  ]) await assert.rejects(() => report(a,{...base,...patch}));
  for (const patch of [{attempt:null},{attempt:b.attempt},{id:null},{id:b.id}])
    await assert.rejects(() => report({...a,...patch}));
  await assert.rejects(() => rpc('submitted_v2',a,raw,randomUUID()), /拒绝访问/);
  await assert.rejects(() => rpc('submitted',a,raw), /unexpected legacy/);
  await fresh("insert into st_oa_empty_claims(attempt,lane) select attempt,'review' from st_draft_reviews", () =>
    assert.rejects(() => report(a), /attempt mismatch/));
  assert.deepEqual(await snapshot(), claimed);
  pass('strict JSON, caller, identity, approval and original upload checks reject malformed or mixed evidence');
  await busy(a,true);
  await query(`update st_source_retention set uploaded_at=now()-interval '9 days',delete_after=now()-interval '2 days'
               where id=$1`, a.source);
  await busy(a,true);
  const ack = {state:'submitted',bvid:base.bvid};
  await db.exec('set role anon');
  assert.deepEqual(await report(a), ack);
  await db.exec('reset role');
  assert.deepEqual(await check(a), {allowed:false});
  await busy(a,false);
  await busy(b,true);
  const frozen = await snapshot();
  const reordered = Object.fromEntries(Object.entries(base).reverse());
  assert.deepEqual(await report(a,reordered), ack);
  assert.deepEqual(await rpc('submitted',a), {});
  assert.deepEqual(await rpc('lookup_attempt',a), {id:a.id,attempt:a.attempt,state:'submitted'});
  for (const patch of [{bvid:null},{bvid:'BV1234567890'},{sha256:b.data.sha256},{draft_id:'8'}])
    await assert.rejects(() => report(a,{...base,...patch}), /receipt conflict/);
  await assert.rejects(() => report(b), /receipt conflict/);
  await assert.rejects(() => rpc('blocked',a), /attempt mismatch/);
  assert.deepEqual(await snapshot(), frozen);
  assert.deepEqual(await check(b), {allowed:true});
  pass('same receipt is idempotent, a different receipt or a duplicate BV cannot overwrite either job');

  await db.exec('set role authenticated');
  assert.deepEqual(await review(a), {state:'submitted',revision,image:jpeg.toString('base64'),bvid:base.bvid});
  await db.exec('reset role');
  await fresh(`insert into st_members(auth_subject,display_name) values('other','Other');
    insert into st_member_roles(member_id,role_code) select id,'owner' from st_members where auth_subject='other';
    insert into st_draft_allow select id from st_members where auth_subject='other';
    set local request.jwt.claim.sub='other'; set local role authenticated`, () =>
    assert.rejects(() => review(a), /无权访问/));
  await fresh("select st_publication_permission_set(st_actor(),'publish',false)", async () => {
    assert.deepEqual(await check(b), {allowed:false});
    assert.deepEqual(await report(b,{...b.data,bvid:null}), {state:'submitted',bvid:null});
    await assert.rejects(() => review(b), /无权访问/);
  });
  pass('only an authorized original submitter can read the BV, later revocation cannot erase a completed click');

  const noBv = {state:'submitted',bvid:null};
  const noBvData = {...b.data,bvid:null,draft_id:'1'.repeat(18)};
  assert.deepEqual(await report(b,noBvData), noBv);
  assert.deepEqual(await report(b,noBvData), noBv);
  assert.deepEqual(await review(b), {...noBv,revision,image:jpeg.toString('base64')});
  await assert.rejects(() => report(b,{...noBvData,bvid:'BV1234567890'}), /receipt conflict/);
  const c = await publishing();
  assert.deepEqual(await report(c,{...c.data,bvid:null}), noBv);
  const previousClient = await publishing();
  assert.deepEqual(await rpc('submitted',previousClient), {});
  await assert.rejects(() => report(previousClient), /receipt conflict/);
  assert.deepEqual(await review(previousClient), legacy);
  await busy(b,true);
  pass('multiple BV-less receipts remain final, original legacy behavior and the retention deadline still apply');

  const purge = await value("insert into st_purge_jobs(kind,target_id,state) values('source',$1,'deleting') returning id", a.source);
  await value('select st_purge_finish($1)',purge);
  assert.equal(await value('select cleaned_at is not null from st_source_retention where id=$1',a.source),true);
  assert.deepEqual(await report(a),ack);
  assert.equal(await value('select count(*) from st_oa_submission_receipts'),3);
  pass('due source cleanup finishes without deleting its submission evidence');

  const finished = await snapshot();
  await rejectedDDL(down.replace('Recovery probes never','Changed probes never'));
  assert.deepEqual(await defs(), installed);
  await db.exec(down);
  assert.deepEqual(await defs(), original);
  assert.deepEqual(await snapshot(), finished);
  assert.deepEqual(await review(a),legacy);
  await assert.rejects(() => report(a), /unknown action/);
  await db.exec(up);
  assert.deepEqual(await defs(), installed);
  assert.deepEqual(await snapshot(), finished);
  assert.deepEqual(await report(a),ack);
  assert.equal((await review(a)).bvid,base.bvid);
  pass('rollback restores the original RPCs, reinstallation preserves and reuses evidence');
  console.log('TOTAL',passed);
} catch (e) {
  console.error('FAIL', e.code, e.message?.slice(0,200), e.where?.slice(0,140), e.stack?.split('\n').slice(-3));
  process.exitCode = 1;
} finally { await db.close(); }
