// In-memory compatibility suite. No production SDK, login, media or network.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import {bootstrap} from './bootstrap.mjs';

const database = new URL('../../database/', import.meta.url);
const read = file => fs.readFile(new URL(file,database),'utf8');
const migrations = JSON.parse(await read('migrations.json'));
const later = (await fs.readdir(new URL('migrations/',database)))
  .filter(file => /^0(5[0-9]|6[0-9]|7[0-2])_.*\.sql$/.test(file)).sort();
const files = [...new Set([...migrations.filter(f => parseInt(f,10)<50), ...later])];
const up = await read('migrations/073_project_claim_consistency.sql');
const down = await read('rollback/rollback_073_project_claim_consistency.sql');
const db = await bootstrap({installSql:(await Promise.all(files.map(f=>read('migrations/'+f)))).join('\n')});
const q = async (sql,...args) => (await db.query(sql,args)).rows;
const one = async (sql,...args) => Object.values((await q('SELECT '+sql,...args))[0])[0];
const admin = () => db.exec('RESET ROLE');
async function login(name) {
  await admin();
  await one("set_config('request.jwt.claim.sub',$1,false)",name);
  await db.exec('SET ROLE authenticated');
}
const owner='fixture-owner', alice='fixture-alpha', bob='fixture-beta', carol='fixture-gamma';
const claim = task => one('st_claim_task($1)',task);
const submit = task => one("st_submit($1,'Synthetic contribution')",task);
const review = delivery => one("st_review($1,'changes_requested','Please revise',0,'')",delivery);
const suspend = (id,state='suspended') => one("st_set_member_state($1,$2,'Synthetic change')",id,state);
const revoke = (project,id,block=true) => one("st_set_project_block($1,$2,$3,'Synthetic project access')",project,id,block);
const role = (project,id,scope) => one('st_assign_member($1,$2,$3)',project,id,scope);
const create = title => one("st_create_project($1,'')",title);
const task = (project,title) => one("st_create_task($1,$2,'','translate')",project,title);
const lead = project => one('lead_member_id FROM st_projects WHERE id=$1',project);
const canManage = async project => (await one('st_board($1)',project)).can_manage;
const states = async id => (await q("SELECT t.state,(SELECT count(*)::int FROM st_claims c WHERE c.task_id=t.id AND released_at IS NULL) claims FROM st_tasks t WHERE id=$1",id))[0];
const history = async () => {
  const tables=['st_projects','st_project_members','st_tasks','st_claims','st_members','st_reviews',
    'st_dynamic_posts','st_dynamic_allow','st_draft_reviews','st_project_drafts',
    'st_deliveries','st_contributions','st_point_entries','st_point_adjustments','st_project_blocks'];
  return Promise.all(tables.map(name=>one('coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)),\'[]\'::jsonb) FROM '+name+' t')));
};
const defs=async()=>q("SELECT oid,proowner,proname,proacl::text,proconfig,prosecdef,prosrc FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname IN ('st_set_member_state','st_set_project_block','st_claim_project','st_create_project','st_claim_task','st_review','st_assign_member') ORDER BY 1");
const meta = definitions => definitions.map(({prosrc,...rest})=>rest);
const rejectsDDL=async(sql)=>{
  await assert.rejects(()=>db.exec(sql),/073 incompatible/);
  await db.exec('ROLLBACK');
};
let checks=0;
function ok(label){console.log('PASS',++checks,label)}

try {
  for(const name of [alice,bob,carol]){
    const id=(await q('INSERT INTO st_members(auth_subject,display_name) VALUES($1,$1) RETURNING id',name))[0].id;
    await q("INSERT INTO st_member_roles(member_id,role_code) VALUES($1,'contributor')",id);
  }
  const idOf = name => one('id FROM st_members WHERE auth_subject=$1',name);
  const [aid,bid,cid]=await Promise.all([alice,bob,carol].map(idOf));
  await login(owner);
  const p=await create('Claim compatibility');
  const blocked=await task(p,'Awaiting review');
  const normal=await task(p,'Original assignee');
  const occupied=await task(p,'Suspended member');
  const waiting=await task(p,'Submitted before suspension');
  const untouched=await task(p,'Independent');
  await login(alice);
  await claim(blocked);
  const first=await submit(blocked);
  // Existing inconsistent directories must not be "repaired" by silent promotion.
  const stale=await create('Legacy role');
  await login(owner); await role(stale,aid,'contributor');
  await admin();
  const oldPost=randomUUID(), otherPost=randomUUID(), senderKey=randomUUID();
  const send=id=>one("st_dynamic_send($1,'synthetic offline post','[]'::jsonb)",id);
  const post=id=>one("to_jsonb(p) FROM st_dynamic_posts p WHERE id=$1",id);
  const preserved=()=>q('SELECT * FROM st_dynamic_posts WHERE id<>$1 ORDER BY id',oldPost);
  const allowlist=()=>q('SELECT * FROM st_dynamic_allow ORDER BY member_id');
  const nextPost=()=>one("st_dynamic_worker($1,'claim',$2,null,null)",senderKey,randomUUID());
  await q("INSERT INTO st_draft_worker_auth(hash) VALUES(encode(sha256(convert_to($1,'UTF8')),'hex'))",senderKey);
  await login(owner);
  for(const id of [aid,bid])await one("st_publication_permission_set($1,'dynamic',true)",id);
  await login(alice);await send(oldPost);
  await login(bob);await send(otherPost);
  await admin();
  await q("INSERT INTO st_dynamic_posts(id,member_id,caption,images,state,attempt,url) SELECT gen_random_uuid(),$1,'synthetic','[]',s,gen_random_uuid(),CASE WHEN s='published' THEN 'https://t.bilibili.com/1234' END FROM unnest(ARRAY['published','unknown','blocked']) s",[aid]);
  const oldQueue=await post(oldPost), originalAllow=await allowlist();
  const before=await history(), prior=await defs();
  assert.equal(prior.length,7);
  await db.exec("GRANT EXECUTE ON FUNCTION public.st_review(uuid,text,text,integer,text) TO anon");
  await rejectsDDL(up);
  await db.exec("REVOKE EXECUTE ON FUNCTION public.st_review(uuid,text,text,integer,text) FROM anon");
  assert.deepEqual(await defs(),prior);
  ok('reject ACL drift before replacing functions');
  await rejectsDDL(up.replace('member suspended','changed by test'));
  assert.deepEqual(await defs(),prior);
  assert.equal(await one("count(*)::int FROM st_schema_migrations WHERE version='073_project_claim_consistency'"),0);
  ok('a fingerprint mismatch rolls back every replacement');
  const brokenSender = up.replace(/'56d62d928db9a760[a-f0-9]{48}'/, "'changed-by-test'");
  assert.notEqual(brokenSender, up);
  await rejectsDDL(brokenSender);
  assert.deepEqual(await defs(),prior);
  ok('073 refuses an unverified dynamic-send dependency');
  await db.exec(up);
  if (process.argv.includes('--through-075')) {
    await db.exec(await read('migrations/074_oa_empty_claim.sql'));
    await db.exec(await read('migrations/075_qq_job_scope.sql'));
    console.log('VERIFY integrated 073, 074 and 075');
  }
  const installed=await defs();
  assert.deepEqual(meta(installed),meta(prior));
  assert.deepEqual(await history(),before);
  await rejectsDDL(up);
  assert.deepEqual(await defs(),installed);
  ok('application preserves identities, privileges and existing business records');
  await db.exec('SET ROLE anon');
  await assert.rejects(()=>claim(occupied),e=>e.code==='42501');
  await login(alice);
  await assert.rejects(()=>role(p,aid,'lead'),/组长/);
  await assert.rejects(()=>suspend(bid),e=>e.code==='42501');
  await assert.rejects(()=>review(first),/审核/);
  await assert.rejects(()=>one('st_claim_project($1)',stale),/不一致/);
  assert.equal(await canManage(stale),false);
  ok('anonymous, self-review, role checks and stale directory all fail closed');

  await login(owner);await role(stale,cid,'lead');
  await admin();assert.equal(await lead(stale),cid);
  await login(owner);await revoke(p,aid);await review(first);
  await admin();
  assert.deepEqual(await states(blocked),{state:'open',claims:0});
  assert.equal(await one('count(*)::int FROM st_reviews WHERE delivery_id=$1',first),1);
  assert.equal(await one('count(*)::int FROM st_deliveries WHERE id=$1',first),1);
  await login(alice);
  await assert.rejects(()=>claim(blocked));
  await login(bob);await claim(blocked);
  await login(owner);await revoke(p,aid,false);
  ok('blocked member return reopens task and preserves prior delivery and review');

  await login(alice);
  const cid0=await claim(normal);
  assert.equal(await claim(normal),cid0);
  const second=await submit(normal);
  await login(owner);await review(second);
  await admin();assert.deepEqual(await states(normal),{state:'claimed',claims:1});
  await login(carol);await claim(untouched);
  await login(alice);await claim(occupied);await claim(waiting);const third=await submit(waiting);
  ok('eligible return retains one original claim');

  await login(owner);await suspend(aid,'active');
  await admin();assert.deepEqual(await post(oldPost),oldQueue);
  // Simulate a distinct in-flight send only after installing the migrations.
  await q("INSERT INTO st_dynamic_posts(id,member_id,caption,images,state,attempt) VALUES(gen_random_uuid(),$1,'owned','[]','processing',gen_random_uuid())",aid);
  const unaffected=await preserved();
  await login(owner);await suspend(aid);
  await admin();
  assert.deepEqual(await states(occupied),{state:'open',claims:0});
  assert.deepEqual(await states(normal),{state:'open',claims:0});
  assert.deepEqual(await states(waiting),{state:'submitted',claims:0});
  assert.deepEqual(await states(untouched),{state:'claimed',claims:1});
  assert.equal(await one("count(*)::int FROM st_claims WHERE member_id=$1 AND release_reason='member suspended'",aid),3);
  const frozen=await post(oldPost);
  assert.equal(frozen.state,'blocked');
  assert.deepEqual({...frozen,state:oldQueue.state,updated_at:oldQueue.updated_at},oldQueue);
  assert.deepEqual(await preserved(),unaffected);
  assert.deepEqual(await allowlist(),originalAllow);
  assert.equal(await one("count(*)::int FROM st_audit_events WHERE entity_table='st_members' AND entity_id=$1 AND metadata->>'frozen_dynamic_count'='1'",aid),1);
  await login(owner);await suspend(aid);
  await admin();assert.deepEqual(await post(oldPost),frozen);
  ok('only the suspended member’s queued dynamic is blocked; receipts, attempts and grants unchanged');
  await login(alice);await assert.rejects(()=>claim(occupied),e=>e.code==='42501');
  await assert.rejects(()=>create('Not allowed'),e=>e.code==='42501');
  await login(owner);await review(third);await suspend(aid,'active');
  await admin();assert.deepEqual(await states(waiting),{state:'open',claims:0});
  assert.equal(await one("count(*)::int FROM st_claims WHERE member_id=$1 AND released_at IS NULL",aid),0);
  ok('suspension releases only active claims and preserves submitted work, reactivation does not reclaim');
  assert.deepEqual(await post(oldPost),frozen);
  assert.deepEqual(await preserved(),unaffected);
  await db.exec('BEGIN');
  try {
    assert.equal((await nextPost()).id,otherPost);
    assert.deepEqual(await nextPost(),{});
    await login(alice);await send(oldPost);
    await admin();assert.deepEqual(await nextPost(),{});
    const fresh=randomUUID();
    await login(alice);await send(fresh);
    await admin();assert.equal((await nextPost()).id,fresh);
    assert.deepEqual(await post(oldPost),frozen);
    assert.deepEqual(await allowlist(),originalAllow);
  } finally {await db.exec('ROLLBACK')}
  ok('reactivation and replay cannot revive the blocked ID; new work and other members remain eligible');

  await login(bob);await claim(waiting);
  const revised=await submit(waiting);
  await login(owner);
  await one("st_review($1,'approved','approved',10,'translation')",revised);
  await assert.rejects(()=>one("st_review($1,'approved','again',10,'translation')",revised),/最新版本/);
  await admin();
  assert.deepEqual(await states(waiting),{state:'approved',claims:0});
  assert.equal(await one('sum(points)::int FROM st_point_entries'),10);
  ok('reclaimed task can complete, duplicate approval cannot award points twice');

  await login(bob);const staffed=await create('Lead role');
  await login(owner);
  await assert.rejects(()=>role(staffed,bid,'contributor'),/负责人/);
  await assert.rejects(()=>suspend(bid),/负责人/);
  await admin();
  assert.equal(await lead(staffed),bid);
  assert.equal((await post(otherPost)).state,'queued');
  assert.equal(await one("state FROM st_members WHERE id=$1",bid),'active');
  assert.deepEqual(await states(blocked),{state:'claimed',claims:1});
  await login(bob);assert.equal(await canManage(staffed),true);
  await login(owner);await role(staffed,cid,'lead');await role(staffed,bid,'contributor');
  await admin();assert.equal(await lead(staffed),cid);
  await login(bob);assert.equal(await canManage(staffed),false);
  await assert.rejects(()=>one('st_claim_project($1)',staffed),/已被认领/);
  await login(carol);assert.equal(await canManage(staffed),true);
  assert.equal(await one('st_claim_project($1)',staffed),cid);
  ok('sole lead demotion fails atomically, approved co-lead inherits the directory');
  await login(owner);await role(staffed,bid,'lead');await role(stale,bid,'lead');await suspend(cid);
  await admin();assert.equal(await lead(staffed),bid);
  await login(owner);await suspend(cid,'active');await revoke(staffed,bid);
  await admin();assert.equal(await lead(staffed),cid);
  await login(owner);await revoke(staffed,cid);
  await admin();assert.equal(await lead(staffed),null);
  await login(owner);await role(staffed,aid,'lead');
  await admin();assert.equal(await lead(staffed),aid);
  ok('alternate lead retained on suspension and revocation, explicit lead assigned to vacant project');

  await q("UPDATE st_dynamic_posts SET state='unknown' WHERE state='processing'");
  const after=await history();
  await db.exec(down);assert.deepEqual(await defs(),prior);assert.deepEqual(await history(),after);
  assert.deepEqual(await post(oldPost),frozen);
  await rejectsDDL(down);
  await db.exec(up);assert.deepEqual(await defs(),installed);assert.deepEqual(await history(),after);
  ok('rollback restores exact function bodies without rewinding business history; reapply succeeds');
  console.log('TOTAL',checks);
} finally {await db.close()}
