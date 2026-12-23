// PGlite only. No real identity, object storage, gateway or external messages.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';
const base=new URL('../../database/',import.meta.url);
const read=async p=>fs.readFile(new URL(p,base),'utf8');
const initial=JSON.parse(await read('migrations.json')).filter(n=>parseInt(n,10)<50);
const more=(await fs.readdir(new URL('migrations/',base))).filter(n=>/^0(5[0-9]|6[0-8])_.*\.sql$/.test(n)).sort();
const db=await bootstrap({installSql:(await Promise.all([...initial,...more].map(n=>read('migrations/'+n)))).join('\n')});
const up=await read('migrations/075_qq_job_scope.sql');
const down=await read('rollback/rollback_075_qq_job_scope.sql');
const rows=async(sql,args=[])=> (await db.query(sql,args)).rows;
const definitions=()=>rows(`select proname,oid,proowner,proacl::text,proconfig::text,prosecdef,md5(prosrc) h
 from pg_proc where pronamespace='public'::regnamespace and proname in ('st_qq_job_feed','st_qq_member_lookup') order by 1`);
const permissions=defs=>defs.map(({h,...rest})=>rest);
const events=()=>rows('select id,request_id,event,created_at from st_subtitle_notifications order by id');
const feed=async(sender='b',ids=null)=> (await rows(
 "select st_qq_job_feed(repeat('a',64),repeat($1,64),null,null,$2::uuid[]) result",[sender,ids]))[0].result.events;
const member=async()=> (await rows("select st_qq_member_lookup(repeat('a',64),repeat('c',64)) result"))[0].result.member_id;
const blocked=async ddl=>{await assert.rejects(()=>db.exec(ddl));await db.exec('ROLLBACK')};
try {
 await db.exec(`do $$
 declare owner_id uuid; person uuid; team uuid; t uuid; w uuid; j uuid; r uuid; g uuid;
 begin
 select id into strict owner_id from st_members where auth_subject='fixture-owner';
 insert into st_members(auth_subject,display_name) values('fixture-person','Synthetic member') returning id into person;
 insert into st_member_roles(member_id,role_code) values(person,'contributor');
 insert into st_qq_gateways(app_id,key_hash) values('12345',encode(sha256(convert_to(repeat('a',64),'UTF8')),'hex')) returning id into g;
 insert into st_qq_links(gateway_id,sender_hash,member_id) values(g,repeat('b',64),owner_id),(g,repeat('c',64),person);
 insert into st_qq_notification_settings(gateway_id,owner_id,enabled,approval_enabled,approval_activated_at)
 values(g,owner_id,true,true,now());
 insert into st_projects(title,created_by) values('Synthetic team',owner_id) returning id into team;
 insert into st_tasks(project_id,title,kind,state,created_by) values(team,'Synthetic task','translate','open',owner_id) returning id into t;
 insert into st_cloud_workers(label,key_hash,created_by) values('Synthetic',repeat('f',64),owner_id) returning id into w;
 insert into st_cloud_jobs(project_id,task_id,requested_by,worker_id,file_name,byte_size,mime_type,sha256,max_video_seconds,max_text_requests,max_secondary_requests,state)
 values(team,t,person,w,'synthetic.mp4',100,'video/mp4',repeat('0',64),10,1,1,'running') returning id into j;
 insert into st_subtitle_requests(requested_by,stream_title,timestamp_label,file_name,mime_type,byte_size,sha256,declared_seconds,state,job_id,review_note)
 values(person,'Synthetic','00:00','synthetic.mp4','video/mp4',100,repeat('0',64),10,'approved',j,'test') returning id into r;
 insert into st_subtitle_notifications(request_id,event,created_at) values(r,'started',now()),(r,'failed',now()-interval '1 day');
 end $$;`);
 const original=await definitions(), history=await events();
 assert.equal((await feed()).length,2);
 await db.exec('GRANT EXECUTE ON FUNCTION st_qq_member_lookup(text,text) TO authenticated');
 await blocked(up);
 await db.exec('REVOKE EXECUTE ON FUNCTION st_qq_member_lookup(text,text) FROM authenticated');
 assert.deepEqual(await definitions(),original);
 await db.exec(up);
 assert.deepEqual(permissions(await definitions()),permissions(original));
 await blocked(up);
 await db.exec('SET ROLE anon');
 const current=await feed();
 assert.equal(current.length,1);
 assert.equal(current[0].member_eligible,true);
 assert.equal(await member(),current[0].member_id);
 assert(!JSON.stringify(current).includes('sender_hash'));
 assert.equal((await feed('b',[current[0].id])).length,1);
 assert.equal((await feed('b',[history.find(x=>x.event==='failed').id])).length,0);
 await assert.rejects(()=>feed('c'),/denied/);
 await db.exec('RESET ROLE');
 for (const sql of [
  "update st_projects set deleted_at=now()",
  "update st_tasks set deleted_at=now()",
  "update st_subtitle_requests set deleted_at=now()",
  "update st_cloud_jobs set deleted_at=now()",
  "update st_qq_notification_settings set approval_activated_at=now()+interval '1 day'",
  "update st_qq_notification_settings set activated_at=now()+interval '1 day'",
  "update st_qq_links set linked_at=now()+interval '1 day' where sender_hash=repeat('b',64)",
  "update st_members set state='suspended' where auth_subject='fixture-person'"
 ]) {
  await db.exec('BEGIN;'+sql);
  assert.deepEqual(await feed(),[]);
  if(sql.includes('suspended'))assert.equal(await member(),null);
  await db.exec('ROLLBACK');
 }
 await db.exec("BEGIN;delete from st_qq_links where sender_hash=repeat('c',64)");
 assert.equal((await feed())[0].member_eligible,false);
 assert.equal(await member(),null);
 await db.exec("ROLLBACK;BEGIN;update st_qq_links set linked_at=now()+interval '1 day' where sender_hash=repeat('c',64)");
 assert.equal((await feed())[0].member_eligible,false);
 await db.exec("ROLLBACK;BEGIN;delete from st_qq_links where sender_hash=repeat('b',64)");
 await assert.rejects(()=>feed(),/denied/);
 await db.exec('ROLLBACK');
 await db.exec(down);
 assert.deepEqual(await definitions(),original);
 assert.deepEqual(await events(),history);
 await blocked(down);
 await db.exec(up);
 assert.deepEqual(permissions(await definitions()),permissions(original));
 assert.deepEqual(await events(),history);
 console.log('PASS 075 scope, role ACL, cutoff, binding, rollback and reapply');
}finally{await db.close()}
