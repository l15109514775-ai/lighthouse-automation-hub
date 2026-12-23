// Offline PGlite fixtures only. Run with node tests/database/oa-publish-guard.mjs.
import assert from 'node:assert/strict';
import {createHash, randomUUID} from 'node:crypto';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const base = new URL('../../database/', import.meta.url);
const read = path => fs.readFile(new URL(path, base), 'utf8');
const legacy = JSON.parse(await read('migrations.json'));
const modules = (await fs.readdir(new URL('migrations/', base)))
  .filter(f => /^0(5[0-9]|6[0-9]|7[0-7])_.*\.sql$/.test(f)).sort();
const files = [...legacy.filter(f => parseInt(f, 10) < 50), ...modules];
const up = await read('migrations/079_oa_publish_guard.sql');
const down = await read('rollback/rollback_079_oa_publish_guard.sql');
const db = await bootstrap({installSql: (await Promise.all(files.map(f => read('migrations/' + f)))).join('\n')});
const rows = async (sql, ...args) => (await db.query(sql, args)).rows;
const value = async (sql, ...args) => Object.values((await rows(sql, ...args))[0])[0];
const key = randomUUID();
const workers = {review: 'st_submission_worker', dynamic: 'st_dynamic_worker'};
const call = (lane, action, attempt, id = null, data = null, token = key) =>
  value('select public.' + workers[lane] + '($1,$2,$3,$4,$5)', token, action, attempt, id, data);
const check = ({lane, attempt, id, revision = null}, token) => call(lane, 'check_publish', attempt, id, revision, token);
const expect = async (job, allowed) => assert.deepEqual(await check(job), {allowed});
const defs = () => rows(`select oid,proname,proowner,proacl::text,prosecdef,proconfig,provolatile,prosrc
  from pg_proc where pronamespace='public'::regnamespace
  and proname in ('st_submission_worker','st_dynamic_worker','st_draft_worker','st_draft_worker_custom') order by oid`);
const meta = list => list.map(({prosrc, ...rest}) => rest);
const snapshot = () => Promise.all(['st_project_drafts','st_draft_reviews','st_dynamic_posts','st_oa_empty_claims',
  'st_draft_allow','st_dynamic_allow','st_claims'].map(table => rows('select to_jsonb(t) from ' + table + ' t order by 1')));
async function trial(sql, test) {
  await db.exec('begin');
  try { await db.exec(sql); await test(); }
  finally { await db.exec('rollback'); }
}
async function rejectMigration(sql, reason = /079 OA definition or ACL drift/) {
  await assert.rejects(() => db.exec(sql), reason);
  await db.exec('rollback');
}
const jpeg = Buffer.from('ffd8ff' + 'ab'.repeat(1100) + 'ffd9', 'hex');
const image = jpeg.toString('base64');
const revision = createHash('sha256').update(jpeg).digest('hex');
let passed = 0;
const pass = label => console.log('PASS', ++passed, label);

try {
  await db.exec("select set_config('request.jwt.claim.sub','fixture-owner',false)");
  await rows("insert into st_draft_worker_auth(hash) values(encode(sha256(convert_to($1,'UTF8')),'hex'))", key);
  await db.exec(`do $fixture$
    declare me uuid:=public.st_actor(); project uuid; task uuid; upload uuid;
    begin
     insert into st_projects(title,created_by) values('Owned project',me) returning id into project;
     perform public.st_publication_permission_set(me,'publish',true);
     perform public.st_publication_permission_set(me,'dynamic',true);
     for i in 1..2 loop
      insert into st_tasks(project_id,title,kind,state,created_by)
       values(project,'Sample '||i,'publish','submitted',me) returning id into task;
      insert into st_claims(project_id,task_id,member_id,claimed_at) values(project,task,me,now()-interval '1 hour');
      insert into st_uploads(task_id,project_id,member_id,file_name,object_path,mime_type,byte_size,sha256,created_at)
       values(task,project,me,'sample.mp4','owned-'||i,'video/mp4',1500,repeat('a',64),now()-interval '30 minutes')
       returning id into upload;
      insert into st_project_drafts(id,task_id,member_id,title,description,source_url,state)
       values(upload,task,me,'sample','sample','https://example.invalid/sample','queued');
      perform public.st_dynamic_send(gen_random_uuid(),'example','[]');
     end loop;
    end $fixture$;`);
  const before = await snapshot(), original = await defs();
  await rejectMigration(up.replace("v.revision=p_data", "true"));
  assert.deepEqual(await defs(), original);
  await db.exec(up);
  const installed = await defs();
  assert.deepEqual(meta(installed), meta(original));
  assert.deepEqual(await snapshot(), before);
  await rejectMigration(up);
  pass('guarded replacement rejects body drift and preserves worker identities, privileges and records');

  const invalid = [
    "select st_publication_permission_set(st_actor(),'publish',false)",
    "update st_members set state='suspended'",
    "update st_projects set state='archived'",
    'update st_projects set deleted_at=now()',
    'update st_tasks set deleted_at=now()',
    "update st_tasks set kind='translate'",
    "update st_tasks set state='approved'",
    "update st_tasks set state='archived'",
    "update st_claims set released_at=now()",
    "update st_claims set claimed_at=now()+interval '1 minute'",
    "update st_member_roles set role_code='contributor' where role_code='owner'",
    "insert into st_project_blocks select id,st_actor(),'blocked',st_actor(),now() from st_projects",
    "update st_project_drafts set state='needs_check'"
  ];
  const draftAttempt = randomUUID();
  const draft = await value("select st_draft_worker_custom($1,'claim',$2,null)", key, draftAttempt);
  const save = () => value("select st_draft_worker_custom($1,'saved',$2,$3)", key, draftAttempt, draft.id);
  await save();
  const preview = (pic = image, attempt = draftAttempt) => call('review', 'preview', attempt, draft.id, pic);
  const deniedPreview = () => assert.rejects(() => preview(), /invalid preview/);
  for (const change of invalid) await trial(change, deniedPreview);
  await trial(`update st_claims set released_at=now();
    insert into st_claims(project_id,task_id,member_id) select project_id,task_id,member_id from st_claims`, async () => {
    await save();
    await deniedPreview();
  });
  assert.equal(await value('select count(*) from st_draft_reviews'), 0);
  pass('first screenshot requires current permissions, project, publish task and uninterrupted original claim');
  assert.deepEqual(await preview(), {});
  const sent = await snapshot();
  await trial("select st_publication_permission_set(st_actor(),'publish',false); update st_claims set released_at=now()", async () => {
    const revoked = await snapshot();
    assert.deepEqual(await preview(), {});
    assert.deepEqual(await snapshot(), revoked);
    await assert.rejects(() => preview(image, randomUUID()), /invalid preview/);
  });
  await assert.rejects(() => preview(Buffer.concat([jpeg, Buffer.from([1])]).toString('base64')), /preview conflict/);
  assert.deepEqual(await snapshot(), sent);
  pass('identical evidence still replays after revocation, wrong attempt and altered image cannot overwrite it');

  await value("select st_submission_review($1,$2)", draft.id, revision);
  const claim = async lane => {
    const attempt = randomUUID();
    const {id, revision} = await call(lane, 'claim', attempt);
    assert.ok(id);
    return {lane, attempt, id, revision};
  };
  const review = await claim('review'), dynamic = await claim('dynamic');
  assert.equal(review.id, draft.id);
  assert.equal(review.revision, revision);
  await rejectMigration(down, /in-flight/);
  const claimed = await snapshot();
  for (const job of [review, dynamic]) {
    await assert.rejects(() => check(job, randomUUID()), /拒绝访问/);
    await assert.rejects(() => check({...job, attempt:null}), /拒绝访问/);
    await db.exec("begin read only; set local role anon; set local request.jwt.claim.sub=''");
    await expect(job, true);
    await db.exec('set local role authenticated');
    await expect(job, true);
    await expect({...job, id:null}, false);
    await expect({...job, attempt:randomUUID()}, false);
    await expect({...job, id:job===review ? dynamic.id : review.id}, false);
    await expect({...job, attempt:job===review ? dynamic.attempt : review.attempt}, false);
    await expect({...job, revision:''}, false);
    if (job === review) await expect({...job, revision:null}, false);
    await db.exec('commit');
  }
  assert.deepEqual(await snapshot(), claimed);
  pass('only the authenticated, exact attempt, job and revision succeed inside a read-only transaction');
  for (const change of [...invalid, 'update st_draft_reviews set approved_by=null', "update st_draft_reviews set state='blocked'"]) {
    await trial(change, () => expect(review, false));
  }
  await trial(`update st_member_roles set role_code='contributor' where role_code='owner';
    insert into st_project_members(project_id,member_id) select id,st_actor() from st_projects`, async () => {
    await expect(review, true);
    await db.exec('delete from st_project_members');
    await expect(review, false);
  });
  await trial("select st_publication_permission_set(st_actor(),'dynamic',false)", async () => {
    await expect(dynamic, false);
    await expect(review, true);
  });
  await trial("select st_publication_permission_set(st_actor(),'publish',false)", () => expect(dynamic, true));
  await trial("update st_members set state='suspended'", () => expect(dynamic, false));
  pass('live revocation, suspension and task changes stop the affected publication without affecting the other lane');

  const second = await claim('dynamic');
  await expect({...dynamic,id:second.id}, false);
  await expect({...second,id:dynamic.id}, false);
  await trial("select 1", async () => {
    const attempt = randomUUID();
    const other = await value("select st_draft_worker_custom($1,'claim',$2,null)", key, attempt);
    await value("select st_draft_worker_custom($1,'saved',$2,$3)", key, attempt, other.id);
    await call('review','preview',attempt,other.id,image);
    await value("select st_submission_review($1,$2)", other.id, revision);
    const next = await claim('review');
    await expect(next, true);
    await expect({...next,id:review.id}, false);
    await expect({...review,id:next.id}, false);
    await rows('update st_draft_reviews set attempt=$1', review.attempt);
    await expect(review, false);
  });
  await trial("update st_dynamic_posts set attempt=(select attempt from st_draft_reviews)", () => expect(review, false));
  await trial("update st_dynamic_posts set attempt=(select attempt from st_dynamic_posts limit 1)", async () => {
    await expect(dynamic, false);
    await expect(second, false);
  });
  await trial("insert into st_oa_empty_claims(attempt,lane) select attempt,'dynamic' from st_dynamic_posts", () => expect(dynamic, false));
  pass('mixed, duplicate and contradictory attempts cannot authorize publication');

  const receipt = 'https://t.bilibili.com/12345';
  for (let i = 0; i < 2; i++) {
    await call('review', 'submitted', review.attempt, review.id);
    await call('dynamic', 'published', dynamic.attempt, dynamic.id, receipt);
  }
  await call('dynamic', 'unknown', second.attempt, second.id);
  for (const job of [review, dynamic, second]) await expect(job, false);
  const empty = randomUUID();
  assert.equal(await call('review','claim',empty), null);
  assert.deepEqual(await call('review','lookup_attempt',empty), {state:'empty',lane:'review',attempt:empty});
  pass('terminal and uncertain jobs stay closed, receipts and empty proofs remain available');

  const finished = await snapshot();
  await rejectMigration(down.replace('Recovery probes never', 'Modified recovery probes never'));
  assert.deepEqual(await defs(), installed);
  await db.exec(down);
  assert.deepEqual(await defs(), original);
  assert.deepEqual(await snapshot(), finished);
  await db.exec(up);
  assert.deepEqual(await defs(), installed);
  assert.deepEqual(await snapshot(), finished);
  pass('rollback restores exact 074 workers and reapply preserves all post-upgrade records');
  console.log('TOTAL', passed);
} finally { await db.close(); }
