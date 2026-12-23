// PGlite only. No live credentials, worker or provider calls.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import {bootstrap} from './bootstrap.mjs';
const up=await fs.readFile(new URL('../../database/migrations/071_publication_receipts.sql',import.meta.url),'utf8');
const down=await fs.readFile(new URL('../../database/rollback/rollback_071_publication_receipts.sql',import.meta.url),'utf8');
const base=new URL('../../database/',import.meta.url);
const legacy=JSON.parse(await fs.readFile(new URL('migrations.json',base),'utf8'));
const names=await fs.readdir(new URL('migrations/',base));
const selected=[...new Set([...legacy.filter(n=>parseInt(n,10)<50),
 ...names.filter(n=>/^0(5[0-9]|6[0-8])_.*\.sql$/.test(n)).sort()])];
const db=await bootstrap({installSql:(await Promise.all(selected.map(
 n=>fs.readFile(new URL('migrations/'+n,base),'utf8')))).join('\n')});
const key=randomUUID();
let passed=0;
const pass=(label)=>console.log('PASS',++passed,label);
const rows=async(sql,args=[])=> (await db.query(sql,args)).rows;
const rpc=async(name, action, attempt, id=null, secret=key, data=null)=>{
 const params=[secret,action,attempt,id];
 if(['st_submission_worker','st_dynamic_worker'].includes(name))params.push(data);
 const resp=await rows('SELECT public.'+name+'('+params.map((_,i)=>'$'+(i+1)).join(',')+') as output',params);
 return resp[0].output;
};
const draft='st_draft_worker_custom',dynamic='st_dynamic_worker',review='st_submission_worker';

const metadata=async()=>rows("SELECT oid,proname,proacl::text,proowner,proconfig::text,prosecdef,encode(sha256(convert_to(replace(prosrc,chr(13),''),'UTF8')),'hex') AS h FROM pg_proc WHERE proname IN ('st_draft_worker','st_draft_worker_custom','st_dynamic_worker','st_submission_worker') ORDER BY oid");
const acl=data=>data.map(({h,...row})=>row);
const data=async()=>Promise.all(['st_project_drafts','st_draft_reviews','st_dynamic_posts'].map(t=>rows('select md5(to_jsonb(x)::text) d from public.'+t+' x order by id')));
const failedDDL=async(sql)=>{await assert.rejects(()=>db.exec(sql));await db.exec('ROLLBACK')};
try {
 await db.exec("do $f$ declare me uuid; team uuid; task uuid; upload uuid; begin "+
 "select id into strict me from public.st_members where auth_subject='fixture-owner';"+
 "insert into public.st_projects(title,created_by) values('owned team',me) returning id into team;"+
 "insert into public.st_draft_allow(member_id) values(me) on conflict do nothing;"+
 "insert into public.st_dynamic_allow(member_id) values(me) on conflict do nothing;"+
 "for i in 1..2 loop "+
 "insert into public.st_tasks(project_id,title,kind,state,created_by) values(team,'synthetic work '||i,'publish','submitted',me) returning id into task;"+
 "insert into public.st_claims(project_id,task_id,member_id) values(team,task,me);"+
 "insert into public.st_uploads(task_id,project_id,member_id,file_name,object_path,mime_type,byte_size,sha256) values(task,team,me,'owned.mp4','owned-'||i,'video/mp4',1500,repeat('0',64)) returning id into upload;"+
 "insert into public.st_project_drafts(id,task_id,member_id,title,description,source_url,state,read_links) values(upload,task,me,'owned','owned','https://example.invalid/owned','queued','[\"synthetic-link\"]'::jsonb);"+
 "insert into public.st_dynamic_posts(id,member_id,caption,images) values(gen_random_uuid(),me,'owned caption','[]'::jsonb);"+
 "end loop; end $f$;");
 await rows("insert into public.st_draft_worker_auth(hash) values(encode(sha256(convert_to($1,'UTF8')),'hex'))",[key]);

 const before=await data(), old=await metadata();
 await db.exec(up);
 assert.deepEqual(await data(),before);
 assert.deepEqual(acl(await metadata()),acl(old)); pass('existing jobs, OIDs and ACL preserved');
 await failedDDL(up);pass('out of order DDL stopped');
 await db.exec("select set_config('request.jwt.claim.sub','fixture-owner',false)");
 const owner=(await rows("select id from st_members where auth_subject='fixture-owner'"))[0].id;
 const allow=(kind,value)=>rows("select st_publication_permission_set($1,$2,$3)",[owner,kind,value]);
 const a=randomUUID(),first=await rpc(draft,'claim',a);
 assert.ok(first.id);await failedDDL(down);pass('in-flight rollback refused');
 await rpc(draft,'saved',a,first.id);
 await rows("insert into st_draft_reviews(id,jpeg,revision,state,approved_by,approved_at) select id,decode(repeat('ff',1200),'hex'),repeat('b',64),'approved',member_id,now() from st_project_drafts where id=$1",[first.id]);
 const trial=async(cmd)=>{await db.exec("BEGIN");try{await cmd()}finally{await db.exec("ROLLBACK")}};
 await trial(async()=>{
  await rows("update st_claims set released_at=now()");
  assert.deepEqual(await rpc(draft,'claim',randomUUID()),{});
  assert.equal(await rpc(review,'claim',randomUUID()),null);
 });pass('released claims cannot go to draft or submission');
 await trial(async()=>{
  await rows("update st_project_drafts set updated_at=now()-interval '25 hours' where state='queued'");
  assert.deepEqual(await rpc(draft,'claim',randomUUID()),{});
  assert.equal((await rows("select count(*)::int n from st_project_drafts where state='needs_check' and attempt is null"))[0].n,1);
 });pass('expired link is visible for review');
 await trial(async()=>{
  await rows("update st_claims set claimed_at=now()+interval '1 minute'");
  assert.deepEqual(await rpc(draft,'claim',randomUUID()),{});
  assert.equal(await rpc(review,'claim',randomUUID()),null);
 });pass('re-claim does not authorize a former draft or review');
 await trial(async()=>{
  await allow('publish',false);await allow('publish',true);
  assert.equal(await rpc(review,'claim',randomUUID()),null);
  assert.deepEqual(await rpc(draft,'claim',randomUUID()),{});
  assert.equal((await rows("select state from st_draft_reviews"))[0].state,'review');
 });pass('restoring rights cannot restore earlier approval');
 await trial(async()=>{
  const attempt=randomUUID(),ready=await rpc(review,'claim',attempt);
  assert.equal(ready.id,first.id);await rpc(review,'submitted',attempt,ready.id);
 });pass('current approval still valid');
 await allow('dynamic',true);
 const token=randomUUID(),j=await rpc(dynamic,'claim',token);
 assert.ok(j.id);const url='https://t.bilibili.com/123456';
 await rpc(dynamic,'published',token,j.id,key,url);
 await rpc(dynamic,'published',token,j.id,key,url);
 await assert.rejects(()=>rpc(dynamic,'published',token,j.id,key,url+'9'));
 assert.equal((await rows('select url from st_dynamic_posts where id=$1',[j.id]))[0].url,url);
 pass('identical receipt replay accepted, contradictory receipt rejected');
 await allow('dynamic',false);await allow('dynamic',true);
 assert.deepEqual(await rpc(dynamic,'claim',randomUUID()),{});
 assert.equal((await rows("select count(*)::int n from st_dynamic_posts where state='blocked'"))[0].n,1);
 pass('restoring dynamic rights does not revive old posts');
 const id=randomUUID();
 await rows("select st_dynamic_send($1,'fresh','[]'::jsonb)",[id]);
 const token2=randomUUID();assert.equal((await rpc(dynamic,'claim',token2)).id,id);
 await rpc(dynamic,'unknown',token2,id);
 assert.deepEqual(await rpc(dynamic,'claim',randomUUID()),{});
 pass('new content accepted, unknown does not requeue');
 const snapshot=await data();await db.exec(down);
 assert.deepEqual(await metadata(),old);assert.deepEqual(await data(),snapshot);
 await db.exec(up); assert.deepEqual(await data(),snapshot);pass('DDL rollback and reapply without business rollback');
}finally{await db.close()}
