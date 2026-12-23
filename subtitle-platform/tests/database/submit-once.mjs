// Synthetic PGlite fixtures. One connection exercises replay, not lock contention.
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const base=new URL('../../database/',import.meta.url);
const read=name=>fs.readFile(new URL(name,base),'utf8');
const core=JSON.parse(await read('migrations.json'));
const tail=(await fs.readdir(new URL('migrations/',base)))
  .filter(n=>/^0(5\d|6\d|7[0-7])_.*\.sql$/.test(n)).sort();
assert.deepEqual(tail.map(n=>parseInt(n,10)),Array.from({length:28},(_,i)=>50+i));
const up=await read('migrations/078_submit_once.sql');
const down=await read('rollback/rollback_078_submit_once.sql');
const installSql=(await Promise.all([...core,...tail].map(n=>read('migrations/'+n)))).join('\n');
const db=await bootstrap({installSql});
const q=async(sql,...args)=>(await db.query(sql,args)).rows;
const one=async(sql,...args)=>Object.values((await q('SELECT '+sql,...args))[0])[0];
const admin=()=>db.exec('RESET ROLE');
const owner='fixture-owner', author='fixture-author', other='fixture-other';
async function login(subject){
 await admin();
 await one("set_config('request.jwt.claim.sub',$1,false)",subject);
 await db.exec('SET ROLE authenticated');
}
const oldDefinitions=()=>q("SELECT oid,prosrc,proacl::text,proconfig,proowner,proargnames FROM pg_proc WHERE oid IN ('public.st_submit(uuid,text,text,text,text)'::regprocedure,'public.st_task_detail(uuid)'::regprocedure) ORDER BY proname");
const detail=task=>one('st_task_detail($1)',task);
const once=(id,task,text='same',source='manual',notes='',model='')=>
 one('st_submit_once($1,$2,$3,$4,$5,$6)',id,task,text,source,notes,model);
const count=task=>one('count(*)::int FROM st_deliveries WHERE task_id=$1',task);
const receipts=()=>q('SELECT * FROM st_submit_receipts ORDER BY request_id,member_id');
const rejectDDL=async(sql,pattern)=>{
 await assert.rejects(()=>db.exec(sql),pattern);
 await db.exec('ROLLBACK');
};
let checks=0;
const pass=label=>console.log('PASS',++checks,label);

try {
 const before=await oldDefinitions();
 const members={};
 for(const subject of [author,other]){
  const id=members[subject]=(await q('INSERT INTO st_members(auth_subject,display_name) VALUES($1,$1) RETURNING id',subject))[0].id;
  await q("INSERT INTO st_member_roles(member_id,role_code) VALUES($1,'contributor')",id);
 }
 await login(owner);
 const project=await one("st_create_project('Submission test','')");
 const task=(name,kind='translate')=>one("st_create_task($1,$2,'',$3)",project,name,kind);
 const a=await task('A'),b=await task('B'),c=await task('Codex draft'),v=await task('Video','clip');
 await login(author);
 for(const t of [a,b,v])await one('st_claim_task($1)',t);
 const old=await one("st_submit($1,'before upgrade')",a);
 const oldDetail=await detail(a);
 await admin();
 await db.exec('GRANT EXECUTE ON FUNCTION public.st_submit(uuid,text,text,text,text) TO anon');
 await rejectDDL(up,/078 incompatible/);
 await db.exec('REVOKE EXECUTE ON FUNCTION public.st_submit(uuid,text,text,text,text) FROM anon');
 await rejectDDL(up.replace('请求编号已用于其他交付','test drift'),/078 unexpected installation/);
 assert.deepEqual(await oldDefinitions(),before);
 assert.equal(await one("to_regclass('public.st_submit_receipts')"),null);
 await db.exec(up);
 await rejectDDL(up,/078 incompatible/);
 const [legacy,updated]=await oldDefinitions();
 assert.deepEqual(legacy,before[0]);
 assert.deepEqual({...updated,prosrc:before[1].prosrc},before[1]);
 await login(author);
 assert.deepEqual(await detail(a),{...oldDetail,submit_once:true});
 pass('reject drift and repeated install, preserve legacy RPC, grants and history');

 for(const role of ['anon','service_role','authenticated']){
  await db.exec('RESET ROLE; SET ROLE '+role);
  await assert.rejects(()=>q('SELECT * FROM st_submit_receipts'),{code:'42501'});
  if(role!=='authenticated')await assert.rejects(()=>once(randomUUID(),a),{code:'42501'});
 }
 await login(author);
 await assert.rejects(()=>once(null,a),/请求编号/);
 await assert.rejects(()=>once(randomUUID(),v),/不支持文字/);
 await assert.rejects(()=>once(randomUUID(),c,'draft','codex'),/负责人/);
 await assert.rejects(()=>once(randomUUID(),c),/先认领/);
 pass('receipts private, anonymous and service access denied, media and claim gates retained');

 const id=randomUUID();
 const first=await one("st_submit_once($1,$2,'same')",id,a);
 assert.equal(await once(id,a),first);
 for(const args of [[a,'different'],[a,'same','manual','notes'],[a,'same','manual','','model'],[b]]){
  await assert.rejects(()=>once(id,...args),/请求编号已用于其他交付/);
 }
 const newer=await once(randomUUID(),a);
 assert.notEqual(newer,first);
 assert.equal(await once(id,a),first);
 assert.deepEqual((await detail(a)).deliveries.map(d=>[d.id,d.version_no,d.parent_id]),[
  [newer,3,first],[first,2,old],[old,1,null]
 ]);
 await admin();
 assert.equal(await count(b),0);
 assert.equal((await receipts()).length,2);
 assert.equal(await one("count(*)::int FROM st_audit_events WHERE entity_table='st_deliveries' AND entity_id=$1",first),1);
 pass('same request returns the original version, changed input rejected, explicit new ID preserves ancestry');

 await login(owner);
 await assert.rejects(()=>one("st_review($1,'approved','',1,'old')",first),/最新版本/);
 await one("st_review($1,'changes_requested','revise',0,'')",newer);
 await login(author);
 assert.equal(await once(id,a),first);
 await admin();
 assert.equal(await one('state FROM st_tasks WHERE id=$1',a),'claimed');
 assert.equal(await one('count(*)::int FROM st_claims WHERE task_id=$1 AND released_at IS NULL',a),1);
 await login(author);
 await one('st_release_task($1)',a);
 await assert.rejects(()=>once(id,a),/先认领/);
 await login(other);
 await one('st_claim_task($1)',a);
 const replacement=await once(id,a);
 assert.notEqual(replacement,first);
 await login(owner);
 await one("st_review($1,'approved','ok',5,'translation')",replacement);
 await login(other);
 await assert.rejects(()=>once(id,a),/先认领/);
 await admin();
 assert.equal(await count(a),4);
 assert.equal(await one('sum(points)::int FROM st_point_entries'),5);
 pass('no re-submission after review, release or approval, UUIDs scoped to the submitting member');

 await login(owner);
 const cid=randomUUID();
 const draft=await once(cid,c,'draft','codex','note','synthetic');
 assert.equal(await once(cid,c,'draft','codex','note','synthetic'),draft);
 await assert.rejects(()=>once(cid,c,'draft','codex','note','edited'),/请求编号/);
 await admin();
 assert.equal(await one('count(*)::int FROM st_agent_runs WHERE project_id=$1',project),1);
 assert.equal(await one('state FROM st_tasks WHERE id=$1',c),'open');
 pass('Codex retry retains a single imported run and leaves task open');

 await login(author);
 const bid=randomUUID();
 await db.exec('BEGIN');
 await once(bid,b);
 await db.exec('ROLLBACK');
 await admin();
 assert.equal(await count(b),0);
 assert.equal(await one('count(*)::int FROM st_submit_receipts WHERE request_id=$1',bid),0);
 await login(author);
 const saved=await once(bid,b);
 for(const mutate of [
  ()=>q('UPDATE st_tasks SET deleted_at=now() WHERE id=$1',b),
  ()=>q('UPDATE st_projects SET deleted_at=now() WHERE id=$1',project),
  ()=>db.exec('REVOKE EXECUTE ON FUNCTION public.st_submit(uuid,text,text,text,text) FROM authenticated'),
  async()=>{await login(owner);await one("st_set_project_block($1,$2,true,'synthetic')",project,members[author]);},
  async()=>{await login(owner);await one("st_set_member_state($1,'suspended','synthetic')",members[author]);}
 ]){
  await admin();
  await db.exec('BEGIN');
  try{
   await mutate();await login(author);
   await assert.rejects(()=>once(bid,b),/任务不存在|无此项目权限|无提交权限/);
  }finally{await db.exec('ROLLBACK');}
 }
 assert.equal(await count(b),1);
 pass('transaction rollback, soft deletion, revocation and suspension cannot create or disclose another version');

 const evidence=await receipts();
 await rejectDDL(down.replace('无此任务权限','test drift'),/078 rollback rejected/);
 await db.exec(down);
 assert.deepEqual(await oldDefinitions(),before);
 assert.deepEqual(await receipts(),evidence);
 await login(author);
 assert.equal((await detail(b)).submit_once,undefined);
 await assert.rejects(()=>once(bid,b),{code:'42883'});
 const legacyWrite=await one("st_submit($1,'legacy','manual','notes','model')",b);
 await admin();
 await db.exec(up);
 assert.deepEqual(await receipts(),evidence);
 await login(author);
 assert.equal(await once(bid,b),saved);
 assert.deepEqual((await detail(b)).deliveries.map(d=>d.id),[legacyWrite,saved]);
 pass('rollback restores exact old definitions, reinstallation still reconciles pre-rollback requests');
 console.log('TOTAL',checks);
} finally {await db.close();}
