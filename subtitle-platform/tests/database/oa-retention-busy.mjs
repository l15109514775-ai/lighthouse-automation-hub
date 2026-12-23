// Standalone PGlite check. No real file, platform request, account or remote service.
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const root = new URL('../../database/',import.meta.url);
const read = name => fs.readFile(new URL(name,root),'utf8');
const up = await read('migrations/076_oa_retention_busy.sql');
const down = await read('rollback/rollback_076_oa_retention_busy.sql');
const names = await fs.readdir(new URL('migrations/',root));
const db = await bootstrap();
const query = async (sql,args=[]) => (await db.query(sql,args)).rows;
const row = async (sql,args=[]) => (await query(sql,args))[0];
const signature = () => query(`SELECT oid,proowner,proname,proconfig::text,proacl::text,prosecdef,md5(prosrc) AS body
  FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname IN ('st_purge_busy','st_purge_not_before') ORDER BY oid`);
const acl = records => records.map(({body,...rest})=>rest);
const rejected = async (sql,pattern) => {
  await assert.rejects(()=>db.exec(sql),pattern);
  await db.exec('ROLLBACK');
};
const busy = async (kind,id) => (await row('SELECT st_purge_busy($1,$2) AS busy',[kind,id])).busy;
const state = async () => Promise.all(['st_purge_jobs','st_project_drafts','st_draft_reviews','st_source_retention','st_uploads']
  .map(t=>query('SELECT md5(to_jsonb(x)::text) AS digest FROM '+t+' x ORDER BY id')));
try {
  for(let n=50;n<=75;n++) {
    const files=names.filter(name=>name.startsWith(String(n).padStart(3,'0')+'_'));
    assert.equal(files.length,1);
    await db.exec(await read('migrations/'+files[0]));
  }
  const me=(await row("SELECT id FROM st_members WHERE auth_subject='fixture-owner'")).id;
  const project=(await row("INSERT INTO st_projects(title,created_by) VALUES('fixture',$1) RETURNING id",[me])).id;
  const newTask=async title=>(await row("INSERT INTO st_tasks(project_id,title,kind,state,created_by) VALUES($1,$2,'publish','submitted',$3) RETURNING id",[project,title,me])).id;
  const task=await newTask('owned'), other=await newTask('unrelated');
  const upload=(await row(`INSERT INTO st_uploads(task_id,project_id,member_id,file_name,object_path,mime_type,byte_size,sha256)
    VALUES($1,$2,$3,'owned.mp4','owned','video/mp4',1500,repeat('0',64)) RETURNING id`,[task,project,me])).id;
  await query(`INSERT INTO st_project_drafts(id,task_id,member_id,title,description,source_url,state)
    VALUES($1,$2,$3,'owned','owned','https://example.invalid/owned','processing')`,[upload,task,me]);
  await query('UPDATE st_projects SET deleted_at=now() WHERE id=$1',[project]);
  assert.equal(await busy('project',project),false,'verify old behavior before upgrade');

  const before=await signature();
  await db.exec('GRANT EXECUTE ON FUNCTION st_purge_busy(text,uuid) TO anon');
  await rejected(up,/permission mismatch/);
  await db.exec('REVOKE EXECUTE ON FUNCTION st_purge_busy(text,uuid) FROM anon');
  await query("INSERT INTO st_purge_jobs(kind,target_id) VALUES('project',$1)",[project]);
  await rejected(up,/Reconcile active/);
  await query("UPDATE st_purge_jobs SET state='blocked' WHERE target_id=$1",[project]);
  const retained=await state();
  await db.exec(up);
  const active=await signature();
  assert.deepEqual(acl(active),acl(before));
  assert.deepEqual(await state(),retained);
  await rejected(up,/signature or permission/);
  console.log('PASS upgrade checks ACL, active purge intents and double application, preserves data and identity');

  async function holds(expected,source=null) {
    assert.equal(await busy('project',project),expected);
    assert.equal(await busy('task',task),expected);
    assert.equal(await busy('task',other),false);
    assert.equal(await busy('project',randomUUID()),false);
    if(source)assert.equal(await busy('source',source),expected);
  }
  await holds(true);
  for(const status of ['uploading','queued','processing','needs_check']) {
    await query('UPDATE st_project_drafts SET state=$1 WHERE id=$2',[status,upload]);
    await holds(true);
  }
  await query("UPDATE st_project_drafts SET state='saved' WHERE id=$1",[upload]);
  const source=(await row("SELECT id FROM st_source_retention WHERE source_kind='oa_draft' AND source_id=$1",[upload])).id;
  await query(`INSERT INTO st_draft_reviews(id,jpeg,revision,state,approved_by,approved_at)
    VALUES($1,decode(repeat('ff',1200),'hex'),repeat('b',64),'submitted',$2,now())`,[upload,me]);
  await holds(true,source);
  for(const [kind,id] of [['project',project],['task',task],['source',source]]) {
    const r=await row(`SELECT st_purge_not_before($1,$2)=delete_after AND delete_after>now() AS guarded
      FROM st_source_retention WHERE id=$3`,[kind,id,source]);
    assert(r.guarded);
  }
  const assertFinishDenied=async()=>{
    const id=(await row("UPDATE st_purge_jobs SET state='deleting' WHERE target_id=$1 RETURNING id",[project])).id;
    const snapshot=await state();
    await assert.rejects(()=>query('SELECT st_purge_finish($1)',[id]),/Purge not ready/);
    assert.deepEqual(await state(),snapshot);
    await rejected(down,/Reconcile active/);
    await query("UPDATE st_purge_jobs SET state='blocked' WHERE id=$1",[id]);
  };
  await assertFinishDenied();
  console.log('PASS project, task and source enforce the OA clock even without storage metadata');

  await query(`UPDATE st_source_retention SET uploaded_at=now()-interval '9 days',delete_after=now()-interval '2 days'
               WHERE id=$1`,[source]);
  await holds(false,source);
  for(const status of ['review','approved','publishing','unknown','blocked']) {
    await query('UPDATE st_draft_reviews SET state=$1 WHERE id=$2',[status,upload]);
    await holds(true,source);
    if(status==='publishing')await assertFinishDenied();
  }
  await db.exec('BEGIN');
  await query('DELETE FROM st_draft_reviews WHERE id=$1',[upload]);
  await holds(true,source);
  await db.exec('ROLLBACK');
  await query("UPDATE st_draft_reviews SET state='submitted' WHERE id=$1",[upload]);
  await db.exec('BEGIN');
  await query('DELETE FROM st_source_retention WHERE id=$1',[source]);
  await holds(true);
  await db.exec('ROLLBACK');
  const orphan=(await row(`INSERT INTO st_source_retention(source_kind,source_id,uploaded_at,delete_after)
    VALUES('oa_draft',gen_random_uuid(),now()-interval '10 days',now()-interval '2 days') RETURNING id`)).id;
  assert(await busy('source',orphan));
  await holds(false,source);
  console.log('PASS unresolved reviews, missing evidence and orphan sources hold without freezing unrelated work');

  // Previously installed cloud-job and exact media safeguards remain effective.
  await db.exec('BEGIN');
  const activeProject=(await row("INSERT INTO st_projects(title,created_by) VALUES('cloud',$1) RETURNING id",[me])).id;
  const activeTask=(await row("INSERT INTO st_tasks(project_id,title,kind,state,created_by) VALUES($1,'cloud','translate','open',$2) RETURNING id",[activeProject,me])).id;
  const worker=(await row(`INSERT INTO st_cloud_workers(label,key_hash,created_by)
      VALUES('owned',repeat('c',64),$1) RETURNING id`,[me])).id;
  const job=(await row(`INSERT INTO st_cloud_jobs(project_id,task_id,requested_by,worker_id,state,file_name,
      byte_size,mime_type,sha256,max_video_seconds,max_text_requests,max_secondary_requests)
      VALUES($1,$2,$3,$4,'running','owned.mp4',1500,'video/mp4',repeat('0',64),60,2,1) RETURNING id`,
      [activeProject,activeTask,me,worker])).id;
  const cloudSource=(await row(`SELECT id FROM st_source_retention
      WHERE source_kind='job' AND source_id=$1`,[job])).id;
  for(const [kind,id] of [['project',activeProject],['task',activeTask],['source',cloudSource]]) {
    assert(await busy(kind,id));
    const result=await row(`SELECT st_purge_not_before($1,$2)>=delete_after AS guarded
       FROM st_source_retention WHERE id=$3`,[kind,id,cloudSource]);
    assert(result.guarded);
  }
  assert.equal(await busy('task',task),false);
  await query("UPDATE st_cloud_jobs SET state='waiting_reconciliation' WHERE id=$1",[job]);
  assert(await busy('task',activeTask));
  await query("UPDATE st_cloud_jobs SET state='failed',lease_until=now()+interval '1 hour' WHERE id=$1",[job]);
  assert(await busy('task',activeTask));
  await db.exec('ROLLBACK');
  await db.exec('BEGIN');
  await query(`INSERT INTO storage.objects(bucket_id,name,metadata) VALUES
    ('subtitle-deliveries','owned','{"mimetype":"video/mp4"}')`);
  assert((await row("SELECT st_purge_not_before('task',$1)>now() AS guarded",[task])).guarded);
  await db.exec('ROLLBACK');
  console.log('PASS preserves live cloud jobs, lease, reconciliation and later storage-object cooldown');

  const after=await state();
  await db.exec(down);
  assert.deepEqual(await signature(),before);
  assert.deepEqual(await state(),after);
  await db.exec(up);
  assert.deepEqual(await signature(),active);
  assert.deepEqual(await state(),after);
  console.log('PASS rollback and reapply preserve both ACLs, exact function bodies and all OA evidence');
} finally {await db.close();}
