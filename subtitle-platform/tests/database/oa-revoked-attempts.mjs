// In-memory only. The RPCs, browser authorization checks and receipts are synthetic.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {randomUUID, createHash} from 'node:crypto';
import {bootstrap} from './bootstrap.mjs';

const base=new URL('../../database/',import.meta.url);
const read=file=>fs.readFile(new URL(file,base),'utf8');
const legacy=JSON.parse(await read('migrations.json'));
const updates=(await fs.readdir(new URL('migrations/',base)))
  .filter(f=>/^0(5[0-9]|6[0-9]|7[0-9]|8[01])_.*\.sql$/.test(f)).sort();
const paths=[...legacy.filter(f=>parseInt(f,10)<50),...updates];
const up=await read('migrations/082_oa_revoked_attempts.sql');
const down=await read('rollback/rollback_082_oa_revoked_attempts.sql');
const db=await bootstrap({installSql:(await Promise.all(paths.map(f=>read('migrations/'+f)))).join('\n')});
const rows=async(sql,...args)=>(await db.query(sql,args)).rows;
const one=async(sql,...args)=>Object.values((await rows(sql,...args))[0])[0];
const key=randomUUID();
const owner='fixture-owner';
const rpc=async(subject,call,...args)=>{
  await one("select set_config('request.jwt.claim.sub',$1,false)",subject);
  await db.exec('set role authenticated');
  try { return await one('select '+call,...args); }
  finally { await db.exec('reset role'); }
};
const grant=(member,kind,enabled)=>rpc(owner,'st_publication_permission_set($1,$2,$3)',member.id,kind,enabled);
const suspend=(member,state)=>rpc(owner,"st_set_member_state($1,$2,'Fixture status')",member.id,state);
const block=(project,member,status)=>rpc(owner,"st_set_project_block($1,$2,$3,'Fixture scope')",project,member.id,status);
const call=(lane,action,attempt,id=null,data=null)=>one('select public.'+
  (lane==='review'?'st_submission_worker':'st_dynamic_worker')+'($1,$2,$3,$4,$5)',key,action,attempt,id,data);
const send=(job,action,data)=>call(job.lane,action,job.attempt,job.id,data);
const expect=async(job,allowed)=>assert.deepEqual(await send(job,'check_publish',job.revision),{allowed});
const proofs=()=>rows('select * from public.st_oa_revoked_attempts order by attempt');
const definitions=()=>rows(`select oid,proowner,proacl::text,proconfig,prosecdef,proname,prosrc from pg_proc
 where pronamespace='public'::regnamespace and proname in ('st_submission_worker','st_dynamic_worker',
 'st_set_member_state','st_publication_permission_set','st_set_project_block','st_submission_review') order by oid`);
const meta=list=>list.map(({prosrc,...other})=>other);
const snapshot=()=>Promise.all(['st_project_drafts','st_draft_reviews','st_dynamic_posts','st_oa_empty_claims',
 'st_draft_allow','st_dynamic_allow','st_claims','st_members','st_project_members','st_project_blocks']
 .map(table=>rows('select to_jsonb(t) from '+table+' t order by 1')));
async function refused(sql,reason){
  await assert.rejects(()=>db.exec(sql),reason);
  await db.exec('rollback');
}
async function trial(test){
  await db.exec('begin');
  try { await test(); }
  finally { await db.exec('rollback'); }
}
async function member(subject){
  const id=await one('insert into st_members(auth_subject,display_name) values($1,$1) returning id',subject);
  await rows("insert into st_member_roles(member_id,role_code) values($1,'contributor')",id);
  const m={id,subject};
  for(const kind of ['publish','dynamic'])await grant(m,kind,true);
  return m;
}
const jpeg=Buffer.from('ffd8ff'+'ab'.repeat(1100)+'ffd9','hex');
const revision=createHash('sha256').update(jpeg).digest('hex');
async function review(m,project){
  const task=await one(`insert into st_tasks(project_id,title,kind,state,created_by)
    values($1,'Sample','publish','submitted',$2) returning id`,project,m.id);
  await rows("insert into st_claims(project_id,task_id,member_id,claimed_at) values($1,$2,$3,now()-interval '1 hour')",project,task,m.id);
  const id=await one(`insert into st_uploads(task_id,project_id,member_id,file_name,object_path,mime_type,byte_size,sha256,created_at)
    values($1,$2,$3,'sample.mp4',$4,'video/mp4',1500,repeat('a',64),now()-interval '30 minutes') returning id`,task,project,m.id,randomUUID());
  await rows(`insert into st_project_drafts(id,task_id,member_id,title,description,source_url,state)
    values($1,$2,$3,'sample','sample','https://example.invalid/sample','queued')`,id,task,m.id);
  const baseAttempt=randomUUID();
  const found=await one("select st_draft_worker_custom($1,'claim',$2,null)",key,baseAttempt);
  assert.equal(found.id,id);
  await one("select st_draft_worker_custom($1,'saved',$2,$3)",key,baseAttempt,id);
  await call('review','preview',baseAttempt,id,jpeg.toString('base64'));
  assert.deepEqual(await rpc(m.subject,'st_submission_review($1,$2)',id,revision),{state:'approved'});
  const attempt=randomUUID();
  const job=await call('review','claim',attempt);
  assert.equal(job.id,id); assert.equal(job.revision,revision);
  return {lane:'review',attempt,id,revision};
}
async function dynamic(m){
  const id=randomUUID(),attempt=randomUUID();
  await rpc(m.subject,"st_dynamic_send($1,'example','[]')",id);
  assert.equal((await call('dynamic','claim',attempt)).id,id);
  return {lane:'dynamic',id,attempt};
}
let passed=0;
const pass=label=>console.log('PASS',++passed,label);
try {
  await rows("insert into st_draft_worker_auth(hash) values(encode(sha256(convert_to($1,'UTF8')),'hex'))",key);
  const a=await member('fixture-alpha'),b=await member('fixture-beta');
  const projects=[];
  for(const title of ['Sample P','Sample Q']){
    const id=await rpc(owner,"st_create_project($1,'')",title);
    for(const m of [a,b])await rpc(owner,"st_assign_member($1,$2,'contributor')",id,m.id);
    projects.push(id);
  }
  const [p,q]=projects;
  const previous=await definitions(),before=await snapshot();
  await refused(up.replace('and not exists(select from public.st_oa_revoked_attempts where attempt=p_attempt)','and true'),/082 OA/);
  assert.equal(await one("select to_regclass('public.st_oa_revoked_attempts')"),null);
  assert.deepEqual(await definitions(),previous);
  await db.exec(up);
  const installed=await definitions();
  assert.deepEqual(meta(installed),meta(previous));
  assert.deepEqual(await snapshot(),before);
  assert.deepEqual(await proofs(),[]);
  await refused(up,/082 OA/);
  pass('atomic cutover only changes final authorization checks and new private objects');

  for(const role of ['anon','authenticated','service_role']){
    await db.exec('set role '+role);
    try {
      await assert.rejects(proofs,{code:'42501'});
      await assert.rejects(()=>rows('delete from public.st_oa_revoked_attempts'),{code:'42501'});
      assert.equal(await one("select has_function_privilege('public.st_oa_note_revocation_082()','execute')"),false);
    } finally { await db.exec('reset role'); }
  }
  pass('revocations remain inaccessible to application roles');

  const ap=await review(a,p),aq=await review(a,q),bp=await review(b,p);
  const ad=await dynamic(a),bd=await dynamic(b);
  const jobs=[ap,aq,bp,ad,bd];
  async function denied(...stopped){
    for(const job of jobs)await expect(job,!stopped.includes(job));
    const expected=stopped.map(({attempt,lane,id})=>[attempt,lane,id]).sort();
    assert.deepEqual((await proofs()).map(x=>[x.attempt,x.lane,x.job_id]).sort(),expected);
  }
  await denied();
  await refused(down,/in-flight/);
  await trial(async()=>{
    await grant(a,'publish',true);
    await grant(a,'dynamic',true);
    await suspend(a,'active');
    await denied();
    await grant(a,'publish',false);
    await grant(a,'publish',true);
    await denied(ap,aq);
    const first=await proofs();
    await grant(a,'publish',false);
    await grant(a,'publish',true);
    assert.deepEqual(await proofs(),first);
    await denied(ap,aq);
  });
  await denied();
  pass('restoring publish access cannot revive an attempt, repeated grants and rollbacks are harmless');
  await trial(async()=>{
    await grant(a,'dynamic',false);
    await grant(a,'dynamic',true);
    await denied(ad);
  });
  await trial(async()=>{
    await suspend(a,'suspended');
    await suspend(a,'active');
    await denied(ap,aq,ad);
  });
  pass('independent dynamic access and account suspension respect member and lane boundaries');
  await trial(async()=>{
    await block(p,a,true);
    await block(p,a,true);
    await block(p,a,false);
    await denied(ap);
  });
  await trial(async()=>{
    await rpc(owner,"st_delete_project($1,'Sample P')",p);
    await rpc(owner,'st_restore_project($1)',p);
    await denied(ap,bp);
  });
  pass('project revocation and project restoration only close attempts inside their scope');

  await grant(a,'publish',false);
  await grant(a,'dynamic',false);
  const receipt={version:2,sha256:'a'.repeat(64),draft_id:'847',revision,bvid:'BV0123456789'};
  const url='https://t.bilibili.com/12345';
  for(let i=0;i<2;i++){
    assert.deepEqual(await send(ap,'submitted_v2',JSON.stringify(receipt)),{state:'submitted',bvid:receipt.bvid});
    await send(ad,'published',url);
  }
  await assert.rejects(()=>send(ap,'submitted_v2',JSON.stringify({...receipt,bvid:null})),/conflict/);
  await assert.rejects(()=>send(ad,'published',url+'6'));
  await send(aq,'unknown');
  await send(bp,'blocked');
  await send(bd,'unknown');
  await grant(a,'publish',true);
  await grant(a,'dynamic',true);
  for(const job of jobs)await expect(job,false);
  assert.equal(await call('review','claim',randomUUID()),null);
  assert.deepEqual(await call('dynamic','claim',randomUUID()),{});
  assert.equal((await send(ap,'lookup_attempt')).state,'submitted');
  assert.equal((await send(ad,'lookup_attempt')).state,'published');
  const closed=await proofs();
  assert.equal(closed.length,3);
  await grant(b,'publish',false);
  await grant(b,'dynamic',false);
  assert.deepEqual(await proofs(),closed);
  pass('revoked in-flight work accepts exact receipts, rejects conflict, never requeues, and terminal work is untouched');

  const freshDraft=await review(a,p),freshPost=await dynamic(a);
  await expect(freshDraft,true);
  await expect(freshPost,true);
  await send(freshDraft,'submitted_v2',JSON.stringify({...receipt,draft_id:'848',bvid:null}));
  await send(freshPost,'blocked');
  assert.deepEqual(await proofs(),closed);
  pass('newly authorized work remains independent, including a receipt without BV');

  const records=await snapshot();
  const confirmed=()=>rows('select * from public.st_oa_submission_receipts order by id');
  const evidence=await confirmed();
  assert.equal(evidence.length,2);
  await refused(down.replace('Recovery probes never','Changed recovery text'),/082 OA/);
  assert.deepEqual(await definitions(),installed);
  await db.exec('alter table public.st_members disable trigger st_oa_revoked_082');
  await refused(down,/082 trigger drift/);
  await db.exec('alter table public.st_members enable trigger st_oa_revoked_082');
  await db.exec(down);
  assert.deepEqual(await definitions(),previous);
  assert.deepEqual(await snapshot(),records);
  assert.deepEqual(await proofs(),closed);
  assert.deepEqual(await confirmed(),evidence);
  assert.equal(await one("select to_regprocedure('public.st_oa_note_revocation_082()')"),null);
  await db.exec('grant select on public.st_oa_revoked_attempts to authenticated');
  await refused(up,/082 unsafe revocation store/);
  await db.exec('revoke select on public.st_oa_revoked_attempts from authenticated');
  await db.exec(up);
  assert.deepEqual(await definitions(),installed);
  assert.deepEqual(await proofs(),closed);
  assert.deepEqual(await confirmed(),evidence);
  assert.deepEqual(await snapshot(),records);
  pass('rollback and reinstall restore both exact worker versions, preserving decisions and all evidence');
  await db.exec(down);
  await db.exec(await read('rollback/rollback_081_oa_submission_receipts.sql'));
  assert.deepEqual(await proofs(),closed);
  assert.deepEqual(await confirmed(),evidence);
  await db.exec(await read('migrations/081_oa_submission_receipts.sql'));
  await db.exec(up);
  assert.deepEqual(await definitions(),installed);
  assert.deepEqual(await proofs(),closed);
  assert.deepEqual(await confirmed(),evidence);
  assert.deepEqual(await snapshot(),records);
  pass('ordered rollback through 081 and reinstallation retain both evidence stores and all jobs');
  console.log('TOTAL',passed);
} catch(error) {
  console.error(error.code,error.message.slice(0,240),error.where,error.stack?.split('\n').slice(-3));
  process.exitCode=1;
} finally { await db.close(); }
