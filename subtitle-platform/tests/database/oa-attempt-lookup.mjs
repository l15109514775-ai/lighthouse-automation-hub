// PGlite only. No live credentials, worker or provider calls.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import {bootstrap} from './bootstrap.mjs';
const up=await fs.readFile(new URL('../../database/migrations/068_oa_attempt_lookup.sql',import.meta.url),'utf8');
const down=await fs.readFile(new URL('../../database/rollback/rollback_068_oa_attempt_lookup.sql',import.meta.url),'utf8');
const base=new URL('../../database/',import.meta.url);
const legacy=JSON.parse(await fs.readFile(new URL('migrations.json',base),'utf8'));
const names=await fs.readdir(new URL('migrations/',base));
const selected=[...new Set([...legacy.filter(n=>parseInt(n,10)<50),
 ...names.filter(n=>/^0(5[0-9]|6[0-7])_.*\.sql$/.test(n)).sort()])];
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
const lookup=(channel,attempt,id=null)=>rpc(channel,'lookup_attempt',attempt,id);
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
 // Windows checkout of the old 061/066 files uses CRLF. Compare exact function
 // strings after normalizing only carriage returns, as in the verified 067 migration.
 const body=()=>rows("select oid,prosrc from pg_proc where proname in ('st_draft_worker','st_draft_worker_custom','st_dynamic_worker','st_submission_worker') order by oid");
 const baseline=await body();
 const before=await metadata(), initial=await data();
 assert.equal(before.length,4);
 await db.exec("grant execute on function public.st_dynamic_worker(text,text,uuid,uuid,text) to public");
 await failedDDL(up);
 await db.exec("revoke execute on function public.st_dynamic_worker(text,text,uuid,uuid,text) from public");
 assert.deepEqual(await metadata(),before);pass('access control drift refused');
 const tampered=up.replace('Recovery probes never','Corrupted candidate never');
 assert.notEqual(tampered,up);
 await failedDDL(tampered);
 assert.deepEqual(await metadata(),before);assert.deepEqual(await data(),initial);
 assert.equal((await rows("select count(*) n from public.st_schema_migrations where version='068_oa_attempt_lookup'"))[0].n,0);
 pass('postcondition mismatch undoes DDL and migration log');
 await db.exec(up);
 const after=await metadata();
 assert.deepEqual(acl(after),acl(before));
 assert.deepEqual(await data(),initial);pass('upgrade preserves OIDs, ACLs, owner, search path and all business rows');
 await failedDDL(up);assert.deepEqual(await metadata(),after);pass('duplicate migration refused atomically');
 for(const channel of [draft,dynamic,review]){
  await assert.rejects(()=>rpc(channel,'lookup_attempt',randomUUID(),null,randomUUID()));
  await assert.rejects(()=>rpc(channel,'lookup_attempt',null));
  assert.deepEqual(await lookup(channel,randomUUID()),{state:'not_found'});
 }
 pass('unauthorized and null attempts rejected, no match never claims');
 await db.exec('set role service_role');
 await assert.rejects(()=>lookup(draft,randomUUID()),e=>e.code==='42501');
 await db.exec('reset role; set role anon');
 assert.deepEqual(await lookup(draft,randomUUID()),{state:'not_found'});
 await db.exec('reset role');pass('existing RPC grants only');
 const a=randomUUID(),b=randomUUID(),c=randomUUID();
 const A=await rpc(draft,'claim',a);
 assert.ok(A.id&&A.links[0]==='synthetic-link');
 await db.exec('begin read only');
 assert.deepEqual(await lookup(draft,a),{state:'processing',attempt:a,id:A.id});
 await db.exec('commit');
 assert.deepEqual(await lookup('st_draft_worker',a),{state:'processing',attempt:a,id:A.id});
 assert.deepEqual(await lookup(draft,a,randomUUID()),{state:'ambiguous'});pass('lost claim response recovers only matching id and state, no read link');
 await assert.rejects(()=>rpc(draft,'claim',a),e=>e.code==='23505');
 await assert.rejects(()=>rpc(dynamic,'claim',a),e=>e.code==='23505');
 assert.equal((await rows("select count(*) n from public.st_project_drafts where state='queued'"))[0].n,1);
 pass('same attempt cannot consume another job or another lane');
 await failedDDL(down);
 assert.deepEqual(await metadata(),after);pass('cannot roll back during active draft claim');
 await rpc(draft,'saved',a,A.id);
 assert.deepEqual(await lookup(draft,a),{state:'saved',attempt:a,id:A.id});pass('existing saved receipt remains authoritative');
 const B=await rpc(dynamic,'claim',b);
 assert.ok(B.id);
 const claimed=await data();
 assert.deepEqual(await lookup(dynamic,b),{state:'processing',attempt:b,id:B.id});
 assert.deepEqual(await data(),claimed);
 await assert.rejects(()=>rpc(dynamic,'claim',b),e=>e.code==='23505');
 await rpc(dynamic,'unknown',b,B.id);
 assert.equal((await lookup(dynamic,b)).state,'unknown');pass('dynamic lost claim resolves without content, publishing or replay');
 await rows("insert into public.st_draft_reviews(id,jpeg,revision,state,approved_by,approved_at) select id,decode(repeat('ff',1200),'hex'),repeat('b',64),'approved',member_id,now() from public.st_project_drafts where id=$1",[A.id]);
 await db.exec("update public.st_projects set deleted_at=now() where title='owned team'");
 assert.equal(await rpc(review,'claim',c),null);
 await db.exec("update public.st_projects set deleted_at=null where title='owned team'");pass('067 still blocks deleted projects');
 const C=await rpc(review,'claim',c);
 assert.equal(C.id,A.id);
 assert.deepEqual(await lookup(review,c),{state:'publishing',attempt:c,id:A.id});
 await assert.rejects(()=>rpc(review,'claim',c),e=>e.code==='23505');
 await rpc(review,'unknown',c,A.id);
 assert.equal((await lookup(review,c)).state,'unknown');
 assert.equal(await rpc(review,'claim',randomUUID()),null);pass('unknown post is neither approved nor resubmitted');
 const other=randomUUID();
 const D=await rpc(draft,'claim',other);
 await rpc(draft,'needs_check',other,D.id);
 assert.equal((await lookup(draft,other)).state,'needs_check');
 await assert.rejects(()=>rpc(draft,'claim',other),e=>e.code==='23505');
 assert.deepEqual(await rpc(draft,'claim',randomUUID()),{});pass('needs_check cannot be reclaimed');
 await rows("update public.st_dynamic_posts set state='unknown',attempt=$1 where state='queued'",[b]);
 assert.deepEqual(await lookup(dynamic,b,B.id),{state:'ambiguous'});pass('duplicate rows stay ambiguous even with matching id');
 const captured=await data();
 for(const channel of [draft,dynamic,review]){
  const nonmatch=randomUUID();
  assert.deepEqual(await lookup(channel,nonmatch),{state:'not_found'});
  assert.deepEqual(await lookup(channel,nonmatch),{state:'not_found'});
 }
 assert.deepEqual(await data(),captured);pass('repeated unrecognized lookups leave all three tables unchanged');
 const final=await data();
 await db.exec(down);assert.deepEqual(await metadata(),before);
 const restored=await body();
 for (const original of baseline) {
  const current=restored.find(row=>row.oid===original.oid);
  assert.equal(current.prosrc, original.prosrc.replaceAll('\r\n','\n'));
 }
 assert.deepEqual(await data(),final);
 await assert.rejects(()=>lookup(draft,a));pass('rollback restores original definitions and preserves post-upgrade records');
 await db.exec(up);
 assert.deepEqual(await metadata(),after);assert.deepEqual(await data(),final);pass('reapply after rollback');
 await db.exec('set role authenticated');
 assert.deepEqual(await lookup(review,c),{state:'unknown',attempt:c,id:A.id});
 await db.exec('reset role');pass('authenticated client with worker credential can query unknown but no payload');
 console.log('TOTAL',passed);
} catch(e) { console.log('FAIL',e.name,e.code,String(e.message).slice(0,280),e.where?.slice(0,130));process.exitCode=1; }
finally {await db.close()}
