// Offline only. Empty responses must not cost an extra RPC on successful polls.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import {bootstrap} from './bootstrap.mjs';

const base = new URL('../../database/', import.meta.url);
const read = f => fs.readFile(new URL(f, base), 'utf8');
const baseline = JSON.parse(await read('migrations.json'));
const files = await fs.readdir(new URL('migrations/', base));
const earlier = [...new Set([...baseline.filter(f => parseInt(f, 10) < 50),
  ...files.filter(f => /^0(5[0-9]|6[0-9]|7[0-3])_.*\.sql$/.test(f)).sort()])];
const up = await read('migrations/074_oa_empty_claim.sql');
const down = await read('rollback/rollback_074_oa_empty_claim.sql');
const db = await bootstrap({installSql: (await Promise.all(earlier.map(f => read('migrations/' + f)))).join('\n')});
const rows = async (sql, args = []) => (await db.query(sql, args)).rows;
const scalar = async (sql, args) => Object.values((await rows(sql, args))[0])[0];
const key = randomUUID();
const lanes = {draft: 'st_draft_worker_custom', review: 'st_submission_worker', dynamic: 'st_dynamic_worker'};
const call = (lane, action, attempt, id = null, token = key, data = null) => {
  const args = [token, action, attempt, id];
  if (lane !== 'draft') args.push(data);
  const sql = 'select public.' + lanes[lane] + '(' + args.map((_, i) => '$' + (i + 1)).join(',') + ')';
  return scalar(sql, args);
};
const lookup = (lane, attempt, id) => call(lane, 'lookup_attempt', attempt, id);
const receipts = () => rows('select * from st_oa_empty_claims order by attempt');
const counters = () => rows('select (select count(*) from st_dynamic_posts) dynamic,' +
  '(select count(*) from st_draft_reviews) review,(select count(*) from st_project_drafts) draft');
const permissions = () => rows("select oid,proname,proowner,proacl::text,prosecdef,proconfig " +
  "from pg_proc where proname in ('st_draft_worker','st_draft_worker_custom','st_dynamic_worker','st_submission_worker') order by oid");
const hasCode = code => e => e.code === code;
const rejected = async sql => {
  await assert.rejects(() => db.exec(sql));
  await db.exec('rollback');
};
let passed = 0;
const pass = label => console.log('PASS', ++passed, label);

try {
  await rows("insert into public.st_draft_worker_auth(hash) values(encode(sha256(convert_to($1,'UTF8')),'hex'))", [key]);
  const acl = await permissions();
  const old = {};
  for (const lane of Object.keys(lanes)) {
    old[lane] = randomUUID();
    const original = await call(lane, 'claim', old[lane]);
    assert.deepEqual(original, lane === 'review' ? null : {});
  }
  const before = await counters();
  const altered = up.replace('A lane-specific committed receipt', 'A modified receipt');
  assert.notEqual(up, altered);
  await rejected(altered);
  assert.equal(await scalar("select to_regclass('public.st_oa_empty_claims')"), null);
  assert.deepEqual(await permissions(), acl);
  pass('unexpected procedure body aborts without leaving a table');
  await db.exec(up);
  assert.deepEqual(await permissions(), acl);
  assert.deepEqual(await counters(), before);
  await rejected(up);
  pass('upgrade preserves business rows and RPC identities, refusing duplicate install');
  for (const role of ['anon', 'authenticated', 'service_role']) {
    await db.exec('set role ' + role);
    await assert.rejects(receipts, hasCode('42501'));
    await assert.rejects(() => rows("insert into st_oa_empty_claims(attempt,lane) values(gen_random_uuid(),'draft')"), hasCode('42501'));
    await db.exec('reset role');
  }
  assert.equal(await scalar("select relrowsecurity from pg_class where oid='public.st_oa_empty_claims'::regclass"), true);
  pass('proof table private under all application roles');
  const current = {};
  for (const lane of Object.keys(lanes)) {
    const attempt = current[lane] = randomUUID();
    const alternate = Object.keys(lanes).find(k => k !== lane);
    await assert.rejects(() => call(lane, 'claim', attempt, null, randomUUID()));
    await assert.rejects(() => call(lane, 'claim', null));
    assert.deepEqual(await lookup(lane, old[lane]), {state: 'not_found'});
    assert.deepEqual(await lookup(lane, attempt), {state: 'not_found'});
    const abandoned = randomUUID();
    await db.exec('begin');
    await call(lane, 'claim', abandoned);
    await db.exec('rollback');
    assert.deepEqual(await lookup(lane, abandoned), {state: 'not_found'});
    pass(lane + ': historical, rejected and aborted polls do not generate proof');
    await db.exec('set role anon');
    assert.deepEqual(await call(lane, 'claim', attempt), lane === 'review' ? null : {});
    await db.exec('reset role');
    const committed = await receipts();
    const exact = {state: 'empty', lane, attempt};
    await db.exec('begin read only; set local role authenticated');
    assert.deepEqual(await lookup(lane, attempt), exact);
    assert.deepEqual(await lookup(lane, attempt), exact);
    assert.deepEqual(await lookup(alternate, attempt), {state: 'not_found'});
    assert.deepEqual(await lookup(lane, attempt, randomUUID()), {state: 'ambiguous'});
    await db.exec('commit');
    await assert.rejects(() => call(lane, 'lookup_attempt', attempt, null, randomUUID()));
    await assert.rejects(() => call(lane, 'claim', attempt), hasCode('23505'));
    await assert.rejects(() => call(alternate, 'claim', attempt), hasCode('23505'));
    assert.deepEqual(await receipts(), committed);
    assert.deepEqual(await counters(), before);
    pass(lane + ': exact, authenticated, repeatable, read-only proof and no replay');
    for (const offset of ["-interval '168 hours'", "+interval '1 hour'"]) {
      const stamp = randomUUID();
      await rows("insert into st_oa_empty_claims(attempt,lane,recorded_at) values($1,$2,clock_timestamp()" + offset + ')', [stamp, lane]);
      assert.deepEqual(await lookup(lane, stamp), {state: 'not_found'});
      await assert.rejects(() => call(lane, 'claim', stamp), hasCode('23505'));
    }
    pass(lane + ': expired and future-dated evidence cannot clear or recycle an attempt');
  }
  const user = await scalar("select id from st_members where auth_subject='fixture-owner'");
  await rows('insert into st_dynamic_allow(member_id) values($1) on conflict do nothing', [user]);
  const queued = randomUUID();
  await rows("insert into st_dynamic_posts(id, member_id, caption, images) values($1,$2,'owned','[]')", [queued, user]);
  await assert.rejects(() => call('dynamic', 'claim', current.dynamic), hasCode('23505'));
  assert.equal(await scalar("select state from st_dynamic_posts where id=$1", [queued]), 'queued');
  const occupied = randomUUID();
  const count = (await receipts()).length;
  assert.equal((await call('dynamic', 'claim', occupied)).id, queued);
  assert.equal((await receipts()).length, count);
  assert.deepEqual(await lookup('dynamic', occupied), {state: 'processing', id: queued, attempt: occupied});
  assert.deepEqual(await lookup('draft', occupied), {state: 'ambiguous'});
  await rejected(down);
  await call('dynamic', 'unknown', occupied, queued);
  assert.deepEqual(await lookup('dynamic', occupied), {state: 'unknown', id: queued, attempt: occupied});
  pass('empty attempt cannot consume a future job, ordinary claims and lost publications remain accounted for');
  for (const lane of Object.keys(lanes)) {
    await db.exec('begin');
    await rows("update st_dynamic_posts set attempt=$1 where id=$2", [current[lane], queued]);
    assert.deepEqual(await lookup(lane, current[lane]), {state: 'ambiguous'});
    await db.exec('rollback');
  }
  pass('business evidence conflicts with an empty receipt even in another lane');
  const snapshot = await receipts();
  await db.exec(down);
  assert.deepEqual(await permissions(), acl);
  assert.deepEqual(await receipts(), snapshot);
  assert.deepEqual(await lookup('dynamic', current.dynamic), {state: 'not_found'});
  assert.equal((await lookup('dynamic', occupied)).state, 'unknown');
  await db.exec(up);
  assert.deepEqual(await receipts(), snapshot);
  assert.deepEqual(await lookup('dynamic', current.dynamic), {state: 'empty', lane: 'dynamic', attempt: current.dynamic});
  assert.equal((await lookup('dynamic', occupied)).state, 'unknown');
  pass('rollback keeps private proof and business records, re-upgrade preserves the seven-day clock');
  console.log('TOTAL', passed);
} catch (e) {
  console.error('FAIL', e.code, e.message?.slice(0, 200), e.where?.slice(0, 120), e.stack?.split('\n').slice(-3));
  process.exitCode = 1;
} finally {
  await db.close();
}
