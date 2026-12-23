// Synthetic projects only. All roles, storage and requests live in PGlite.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const base=new URL('../../database/',import.meta.url);
const read=name=>fs.readFile(new URL(name,base),'utf8');
const core=JSON.parse(await read('migrations.json'));
const tail=(await fs.readdir(new URL('migrations/',base))).filter(n=>/^0[567]\d_.*\.sql$/.test(n)).sort();
assert.deepEqual(tail.map(n=>parseInt(n,10)),Array.from({length:30},(_,i)=>50+i));
const up=await read('migrations/080_board_paging.sql');
const down=await read('rollback/rollback_080_board_paging.sql');
const installSql=(await Promise.all([...core,...tail].map(n=>read('migrations/'+n)))).join('\n');
const db=await bootstrap({installSql});
const rows=async(sql,...args)=>(await db.query(sql,args)).rows;
const one=async(sql,...args)=>Object.values((await rows('SELECT '+sql,...args))[0])[0];
const admin=()=>db.exec('RESET ROLE');
const owner='fixture-owner',author='fixture-contributor';
async function login(subject){
 await admin();
 await one("set_config('request.jwt.claim.sub',$1,false)",subject);
 await db.exec('SET ROLE authenticated');
}
const board=p=>one('st_board($1)',p);
const page=(p,cursor,pinned=[])=>one('st_board_page($1,$2,$3)',p,cursor,pinned);
const ids=tasks=>tasks.map(t=>t.id);
const sorted=async p=>ids(await rows('SELECT id FROM st_tasks WHERE project_id=$1 AND deleted_at IS NULL ORDER BY created_at DESC,id DESC',p));
const definition=()=>rows("SELECT oid,proowner,proacl::text,proargnames,proconfig,prosrc FROM pg_proc WHERE oid='public.st_board(uuid)'::regprocedure");
async function rejectDDL(sql){
 await assert.rejects(()=>db.exec(sql),/080 board definition/);
 await db.exec('ROLLBACK');
}
async function scenario(fn){
 await admin();await db.exec('BEGIN');
 try{await fn();}finally{await db.exec('ROLLBACK');}
}
async function add(p,n,state,stamp,step=0){
 await rows("INSERT INTO st_tasks(project_id,title,kind,state,created_at) SELECT $1,'fixture '||i,'translate',$2,$3::timestamptz+i*$4::integer*interval '1 microsecond' FROM generate_series(1,$5::integer)i",p,state,stamp,step,n);
}
let count=0;
const pass=label=>console.log('PASS',++count,label);

try{
 const [original]=await definition();
 const member=(await rows('INSERT INTO st_members(auth_subject,display_name) VALUES($1,$1) RETURNING id',author))[0].id;
 await rows("INSERT INTO st_member_roles(member_id,role_code) VALUES($1,'contributor')",member);
 await login(owner);
 const p=await one("st_create_project('401 tied submissions','')");
 const q=await one("st_create_project('1003 mixed rows','')");
 const middle=await one("st_create_task($1,'middle delivery','','translate')",q);
 await login(author);
 await one('st_claim_task($1)',middle);
 const delivery=await one("st_submit($1,'synthetic submission')",middle);
 await admin();
 await add(p,401,'submitted','2030-01-01');
 await add(q,802,'open','2100-01-01',1);
 await add(q,200,'submitted','1999-01-01',1);
 const pOrder=await sorted(p),qOrder=await sorted(q);
 await login(owner);
 const first=await board(p),second=await board(q);
 assert.equal(first.tasks.length,400);
 assert.equal(second.tasks.length,400);
 assert.ok(!ids(second.tasks).includes(middle));
 await admin();
 await db.exec('GRANT EXECUTE ON FUNCTION public.st_board(uuid) TO anon');
 await rejectDDL(up);
 await db.exec('REVOKE EXECUTE ON FUNCTION public.st_board(uuid) FROM anon');
 await rejectDDL(up.replace('无效的任务分页参数','fixture drift'));
 assert.deepEqual(await definition(),[original]);
 assert.equal(await one("to_regprocedure('public.st_board_page(uuid,uuid,uuid[])')"),null);
 await db.exec(up);await rejectDDL(up);
 const [installed]=await definition();
 assert.deepEqual({...installed,prosrc:original.prosrc},original);
 pass('reject drift and repeated installation, preserve identity, signature and grants');

 await login(owner);
 const a=await board(p),b=await board(q);
 for(const [next,old] of [[a,first],[b,second]]){
  const {task_cursor,...rest}=next;
  assert.deepEqual(rest,old);
  assert.equal(task_cursor,old.tasks[199].id);
 }
 assert.equal((await board(null)).task_cursor,null);
 assert.equal((await one('st_board()')).task_cursor,null);
 assert.equal(a.task_total,401);assert.equal(a.review_total,401);
 assert.equal(b.task_total,1003);assert.equal(b.review_total,201);
 const pins=ids(a.tasks.slice(200));
 const last=await page(p,a.task_cursor,pins);
 assert.equal(last.task_cursor,null);
 assert.deepEqual(ids(last.tasks),[pOrder[200]]);
 assert.equal(new Set(ids([...a.tasks,...last.tasks])).size,401);
 assert.deepEqual(await page(p,a.task_cursor,pins),last);
 pass('077 board and totals identical except cursor, 401 equal timestamps, all review IDs exactly once');

 const fixed=ids(b.tasks.slice(200)),seen=ids(b.tasks),remaining=[];
 let after=b.task_cursor;
 for(const n of [200,200,200,3]){
  const part=await page(q,after,fixed);
  assert.equal(part.project_id,q);assert.equal(part.after,after);
  assert.equal(part.member_id,b.me.id);assert.equal(part.owner,true);
  assert.equal(part.can_manage,b.can_manage);assert.equal(part.can_review,b.can_review);
  assert.equal(part.tasks.length,n);
  assert.ok(part.tasks.every(t=>t.project_id===q&&!t.deleted_at));
  assert.equal(part.task_cursor,n===200?part.tasks.at(-1).id:null);
  after=part.task_cursor;
  remaining.push(...ids(part.tasks));
 }
 assert.deepEqual(remaining,qOrder.slice(200,803));
 assert.equal(new Set([...seen,...remaining]).size,1003);
 assert.equal(remaining.at(-1),middle);
 pass('1003 rows, four bounded continuations across microsecond ties, no duplicated pinned reviews');

 await assert.rejects(()=>page(p,b.task_cursor),/游标/);
 await assert.rejects(()=>page(p,null),/游标/);
 await assert.rejects(()=>page(p,a.task_cursor,null),/参数/);
 await assert.rejects(()=>page(p,a.task_cursor,[null]),/参数/);
 await assert.rejects(()=>page(p,a.task_cursor,[...pins,pins[0]]),/参数/);
 await assert.rejects(()=>page(null,a.task_cursor),{code:'42501'});
 await scenario(async()=>{
  await rows('UPDATE st_tasks SET deleted_at=now() WHERE id=$1',a.task_cursor);
  await login(owner);await assert.rejects(()=>page(p,a.task_cursor,pins),/游标/);
 });
 await scenario(async()=>{
  await rows('UPDATE st_tasks SET deleted_at=now() WHERE id=$1',pOrder[200]);
  await login(owner);assert.deepEqual((await page(p,a.task_cursor,pins)).tasks,[]);
 });
 await scenario(async()=>{
  await add(p,9,'submitted','2200-01-01');
  await login(owner);assert.deepEqual(await page(p,a.task_cursor,pins),last);
 });
 pass('reject foreign or invalid cursor, ignore deleted rows and inserts ahead of the boundary');

 for(const role of ['anon','service_role']){
  await db.exec('RESET ROLE; SET ROLE '+role);
  await assert.rejects(()=>page(q,b.task_cursor,fixed),{code:'42501'});
 }
 await login(author);
 const accessible=await page(q,b.task_cursor,fixed);
 assert.equal(accessible.member_id,member);assert.equal(accessible.owner,false);
 assert.equal(accessible.can_manage,false);assert.equal(accessible.can_review,false);
 assert.deepEqual(ids(accessible.tasks),remaining.slice(0,200));
 await assert.rejects(()=>page(p,a.task_cursor,pins),{code:'42501'});
 await assert.rejects(()=>one("st_review($1,'approved','ok',1,'fixture')",delivery),/审核/);
 for(const change of [
  ()=>rows('UPDATE st_projects SET deleted_at=now() WHERE id=$1',q),
  ()=>db.exec('REVOKE EXECUTE ON FUNCTION public.st_board(uuid) FROM authenticated'),
  async()=>{await login(owner);await one("st_set_project_block($1,$2,true,'fixture')",q,member);},
  async()=>{await login(owner);await one("st_set_member_state($1,'suspended','fixture')",member);}
 ])await scenario(async()=>{
  await change();await login(author);
  await assert.rejects(()=>page(q,b.task_cursor,fixed),{code:'42501'});
 });
 pass('same project roles, lost board execute, suspension, revocation, soft deletion and self-review denied');

 await login(owner);
 await one("st_review($1,'approved','ok',2,'fixture')",delivery);
 const refreshed=await board(q);
 assert.equal(refreshed.review_total,200);
 assert.ok(!ids(refreshed.tasks).includes(middle));
 assert.equal((await one('st_task_work_context($1)',middle)).task.state,'approved');
 assert.equal((await one('st_task_detail($1)',middle)).deliveries[0].id,delivery);
 await assert.rejects(()=>one("st_review($1,'approved','again',2,'fixture')",delivery),/最新版本/);
 pass('approval outside the first window still resolves current context and cannot repeat');

 await admin();
 await rejectDDL(down.replace('账号尚未由组长','fixture drift'));
 await db.exec(down);
 assert.deepEqual(await definition(),[original]);
 assert.equal(await one("to_regprocedure('public.st_board_page(uuid,uuid,uuid[])')"),null);
 assert.equal(await one('sum(points)::int FROM st_point_entries'),2);
 await login(owner);assert.deepEqual(await board(p),first);
 await admin();await db.exec(up);
 assert.deepEqual(await definition(),[installed]);
 await login(owner);assert.deepEqual(await page(p,a.task_cursor,pins),last);
 pass('rollback restores exact pre-080 board, preserves approval and credits, reinstallation succeeds');
 console.log('TOTAL',count);
}finally{await db.close();}
