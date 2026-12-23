// Synthetic PostgreSQL only. No CloudBase, storage credentials, worker or live sweep.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const root=new URL('../../database/',import.meta.url);
const read=name=>fs.readFile(new URL(name,root),'utf8');
const up=await read('migrations/070_subtitle_retention_guard.sql');
const down=await read('rollback/rollback_070_subtitle_retention_guard.sql');
const legacy=JSON.parse(await read('migrations.json'));
const all=await fs.readdir(new URL('migrations/',root));
const files=[...new Set([...legacy.filter(n=>parseInt(n,10)<50),
 ...all.filter(n=>/^0(5[0-9]|6[0-8])_.*\.sql$/.test(n)).sort()])];
const sql=(await Promise.all(files.map(n=>read('migrations/'+n)))).join('\n');
let db=await bootstrap({installSql:sql});
const rows=async(text,...params)=>(await db.query(text,params)).rows;
const one=async(text,...params)=>(await rows(text,...params))[0];
const sweep=async(days=30)=>(await one('select st_subtitle_retention_sweep($1) as result',days)).result;
const count=async(table)=>(await one('select count(*) n from '+table)).n;
const counts=async()=>Object.fromEntries(await Promise.all(['st_subtitle_requests','st_cloud_jobs','st_source_retention',
 'st_subtitle_auto_runs','st_subtitle_auto_policy','st_subtitle_notifications'].map(async n=>[n,await count(n)])));
const metadata=()=>rows("select oid,proowner,proacl::text,proconfig,prosecdef,prosrc from pg_proc where proname in ('st_subtitle_retention_worker','st_subtitle_retention_sweep') order by oid");
const applied=()=>one("select applied_at::text at from st_schema_migrations where version='070_subtitle_retention_guard'");
const caller=async()=>one("select count(*) n from st_audit_events where entity_table='st_subtitle_retention'");
const zero={requests:0,jobs:0,policies:0,days:30};
let passes=0;
const pass=name=>console.log('PASS',++passes,name);
const badMigration=async text=>{
 await assert.rejects(()=>db.exec(text));
 await db.exec('rollback');
};
let member,team,task,worker;
const sample=async({requestAge=31,jobAge=31,state='cancelled',standalone=false,lease=null}={})=>{
 const job=(await one(`insert into st_cloud_jobs(project_id,task_id,requested_by,worker_id,state,file_name,byte_size,mime_type,sha256,
 max_video_seconds,max_text_requests,max_secondary_requests,max_openai_requests,deleted_at,lease_id,lease_until)
 values($1,$2,$3,$4,$5,'owned.mp4',200,'video/mp4',repeat('0',64),20,1,1,1,case when $6::int is not null then now()-make_interval(days=>$6) end,case when $7::text is not null then gen_random_uuid() end,case when $7='active' then now()+interval '5 minutes' end) returning id`,
 team,task,member,worker,state,jobAge,lease)).id;
 let request=null;
 if(!standalone){
  request=(await one(`insert into st_subtitle_requests(requested_by,stream_title,timestamp_label,file_name,mime_type,byte_size,sha256,
  declared_seconds,state,job_id,review_note,deleted_at) values($1,'owned','00:00','owned.mp4','video/mp4',200,repeat('0',64),
  20,'approved',$2,'synthetic fixture',case when $3::int is not null then now()-make_interval(days=>$3) end) returning id`,member,job,requestAge)).id;
  await rows("insert into st_subtitle_auto_runs(request_id,member_id,job_id,seconds) values($1,$2,$3,20)",request,member,job);
  await rows("insert into st_subtitle_notifications(request_id,event) values($1,'approved')",request);
 }
 await rows(`update st_source_retention set uploaded_at=now()-interval '45 days',delete_after=now()-interval '38 days',
 cleaned_at=now()-interval '37 days' where source_id=$1 or source_id=$2`,job,request);
 return {job,request};
};
const savepoint=async test=>{
 await db.exec('BEGIN');
 try{await test()}finally{await db.exec('ROLLBACK')}
};
const auth=async()=>{
 await db.exec("select set_config('request.jwt.claim.sub','fixture-owner',false);set role authenticated");
 worker=(await one("select st_cloud_worker_create('synthetic') as record")).record.id;
 await db.exec('reset role');
 member=(await one("select id from st_members where auth_subject='fixture-owner'")).id;
 team=(await one("insert into st_projects(title,created_by) values('owned',$1) returning id",member)).id;
 task=(await one("insert into st_tasks(project_id,title,kind,created_by) values($1,'owned','translate',$2) returning id",team,member)).id;
};
try{
 await auth();
 const pre=await metadata();
 await db.exec('grant execute on function st_subtitle_retention_sweep(integer) to public');
 await badMigration(up);
 await db.exec('revoke execute on function st_subtitle_retention_sweep(integer) from public');
 assert.deepEqual(await metadata(),pre);pass('public grant drift refused');
 const tampered=up.replace('if p_days is null','if false');
 assert.notEqual(tampered,up);
 await badMigration(tampered);
 assert.deepEqual(await metadata(),pre);assert.equal(await applied(),undefined);
 pass('definition drift rolls back DDL and marker');
 // Real first installation and retained historical rows. No marker time manipulation here.
 await sample({jobAge:null});
 await sample();
 await rows("insert into st_subtitle_auto_policy(member_id,enabled,deleted_at) values($1,false,now()-interval '40 days')",member);
 const before=await counts(), noCalls=await caller();
 await db.exec(up);
 assert.deepEqual(await caller(),noCalls);assert.deepEqual(await counts(),before);
 const post=await metadata();
 assert.deepEqual(post.map(({prosrc,...info})=>info),pre.map(({prosrc,...info})=>info));
 assert.notEqual(post[0].prosrc,pre[0].prosrc);
 assert.equal(post[1].prosrc,pre[1].prosrc);
 pass('no business writes, no sweep, identical OIDs, ACL, owner, search path and caller');
 const epoch=await applied();
 await db.exec(up);assert.deepEqual(await applied(),epoch);
 assert.deepEqual(await sweep(),zero);assert.deepEqual(await counts(),before);
 pass('pre-activation pairs and policies remain frozen across repeated installation');
 for(const n of [1,29,366,null])await assert.rejects(()=>sweep(n));
 pass('public caller cannot shorten the 30 day minimum');
 await db.exec(down);await db.exec(down);
 assert.deepEqual(await metadata(),pre);assert.deepEqual(await counts(),before);
 await db.exec(up);assert.deepEqual(await metadata(),post);assert.deepEqual(await applied(),epoch);
 pass('exact rollback and reapplication preserve the activation cutoff');
 // Fresh in-memory database with an immutable synthetic activation 90 days ago.
 // Run the same migration to exercise soft deletions made after that date.
 await db.close();
 db=await bootstrap({installSql:sql});
 await auth();
 await db.exec("insert into st_schema_migrations(version,applied_at) values ('070_subtitle_retention_guard',now()-interval '90 days'),('070r_subtitle_retention_guard_rollback',now()-interval '89 days')");
 await db.exec(up);
 await savepoint(async()=>{
  for(const opts of [{jobAge:null},{requestAge:null},{requestAge:29},{jobAge:29},
                     {requestAge:92},{jobAge:92},{requestAge:0},{jobAge:0}])await sample(opts);
  const snap=await counts();
  assert.deepEqual(await sweep(),zero);
  assert.deepEqual(await counts(),snap);
 });pass('both sides must independently satisfy the cutoff and activation window');
 await savepoint(async()=>{
  for(const state of ['uploading','queued','waiting_reconciliation','waiting_configuration'])await sample({state});
  await sample({state:'failed',lease:'active'});
  await sample({lease:'unknown'});
  const snap=await counts();
  assert.deepEqual(await sweep(),zero);assert.deepEqual(await counts(),snap);
 });pass('nonterminal states, active leases and incomplete leases remain held');
 await savepoint(async()=>{
  const a=await sample(),b=await sample(),c=await sample();
  await rows("update st_source_retention set cleaned_at=null where source_id=$1",a.request);
  await rows("delete from st_source_retention where source_id=$1",b.job);
  await rows("insert into st_purge_jobs(kind,target_id,state) select 'source',id,'deleting' from st_source_retention where source_id=$1",c.job);
  const snap=await counts();
  assert.deepEqual(await sweep(),zero);assert.deepEqual(await counts(),snap);
 });pass('unverified, missing and busy source evidence hold the whole pair');
 await savepoint(async()=>{
  await sample();
  await rows("insert into st_purge_jobs(kind,target_id,state) values('project',$1,'blocked')",team);
  const snap=await counts();
  assert.deepEqual(await sweep(),zero);assert.deepEqual(await counts(),snap);
 });pass('unsettled project purge holds related records');
 await savepoint(async()=>{
  const a=await sample(),b=await sample();
  await rows("insert into st_cloud_launches(job_id,request_id,requested_by,state) values($1,gen_random_uuid(),$2,'unknown')",a.job,member);
  await rows("insert into st_cloud_request_reservations(job_id,request_id,provider,lease_id,ordinal) values($1,gen_random_uuid(),'text',gen_random_uuid(),1)",b.job);
  const snap=await counts();
  assert.deepEqual(await sweep(),zero);assert.deepEqual(await counts(),snap);
  const c=await sample();
  assert.deepEqual(await sweep(),{...zero,requests:1,jobs:1});
  assert.deepEqual(await counts(),snap);
  assert.equal((await rows("select from st_cloud_jobs where id=$1",c.job)).length,0);
 });pass('immutable references prevent deletion without blocking another eligible pair');
 await savepoint(async()=>{
  await sample({jobAge:30,requestAge:30});
  assert.deepEqual(await sweep(31),{...zero,days:31});
  assert.deepEqual(await sweep(),{...zero,requests:1,jobs:1});
  assert.ok(Object.values(await counts()).every(v=>v===0));
  assert.deepEqual(await sweep(),zero);
  assert.notEqual((await one("select current_setting('subtitle.allow_request_purge',true) as flag")).flag,'on');
  assert.equal((await caller()).n,3);
 });pass('exact boundary, extended wait, audit, repeat and mutation gate are safe');
 await savepoint(async()=>{
  await sample({standalone:true});
  const item=await one("insert into st_subtitle_requests(requested_by,stream_title,timestamp_label,file_name,mime_type,byte_size,sha256,declared_seconds,state,deleted_at) values($1,'test','00:00','owned.mp4','video/mp4',100,repeat('0',64),20,'withdrawn',now()-interval '31 days') returning id",member);
  await rows("update st_source_retention set uploaded_at=now()-interval '62 days',delete_after=now()-interval '55 days',cleaned_at=now()-interval '54 days' where source_id=$1",item.id);
  await rows("insert into st_subtitle_auto_policy(member_id,enabled,deleted_at) values($1,false,now()-interval '31 days')",member);
  assert.deepEqual(await sweep(),{...zero,requests:1,jobs:1,policies:1});
  assert.ok(Object.values(await counts()).every(v=>v===0));
 });pass('standalone terminal job, withdrawn request and disabled policy obey the same window');
 await savepoint(async()=>{
  await sample();
  const snap=await counts();
  await db.exec("create function public.fail_test_delete() returns trigger language plpgsql as $$ begin raise exception 'synthetic interruption'; end $$; create trigger fail_test_delete before delete on st_cloud_jobs for each row execute function public.fail_test_delete()");
  await db.exec('savepoint check_fail');
  await assert.rejects(()=>sweep(),/synthetic interruption/);
  await db.exec('rollback to check_fail');
  assert.deepEqual(await counts(),snap);
  assert.equal((await caller()).n,0);
 });pass('failure deleting the second row rolls back request, job, links and counts');
 console.log('TOTAL',passes);
}finally{await db.close()}
