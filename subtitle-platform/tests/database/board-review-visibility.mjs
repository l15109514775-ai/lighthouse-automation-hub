// Synthetic PGlite fixtures only. No HTTP, real account or external storage.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {bootstrap} from './bootstrap.mjs';

const database = new URL('../../database/', import.meta.url);
const read = name => fs.readFile(new URL(name,database), 'utf8');
const prefix = JSON.parse(await read('migrations.json'));
const files = await fs.readdir(new URL('migrations/',database));
const tail = files.filter(s=>/^0(5[0-9]|6[0-9]|7[0-6])_.*\.sql$/.test(s)).sort();
assert.deepEqual(tail.map(s=>parseInt(s,10)),Array.from({length:27},(_,i)=>50+i));
const up = await read('migrations/077_board_review_visibility.sql');
const down = await read('rollback/rollback_077_board_review_visibility.sql');
const installSql = (await Promise.all([...prefix,...tail].map(n=>read('migrations/'+n)))).join('\n');
const db = await bootstrap({installSql});
const rows = async (sql,...p) => (await db.query(sql,p)).rows;
const one = async (field,...p) => Object.values((await rows('SELECT '+field,...p))[0])[0];
const board = project => one('st_board($1)',project);
const admin = () => db.exec('RESET ROLE');
const owner = 'fixture-owner', artist = 'fixture-contributor';
async function login(subject) {
  await admin();
  await one("set_config('request.jwt.claim.sub',$1,false)",subject);
  await db.exec('SET ROLE authenticated');
}
const identity = () => rows("SELECT oid,proowner,proacl::text,proconfig,prosecdef,provolatile,prosrc FROM pg_proc WHERE oid='public.st_board(uuid)'::regprocedure");
async function migrationFails(sql) {
  await assert.rejects(()=>db.exec(sql), /077 board definition/);
  await db.exec('ROLLBACK');
}
async function scenario(f) {
  await admin();
  await db.exec('BEGIN');
  try {await f()} finally {await db.exec('ROLLBACK')}
}
const history = () => Promise.all(['st_projects','st_project_members','st_tasks','st_deliveries','st_reviews','st_claims','st_contributions','st_point_entries'].map(
  name=>one("md5(coalesce(jsonb_agg(to_jsonb(v) order by to_jsonb(v)),'[]'::jsonb)::text) FROM "+name+" v")));
const ids = tasks=>tasks.map(t=>t.id);
let index=0;
function pass(label){console.log('PASS',++index,label)}
try {
  const contributor=(await rows('INSERT INTO st_members(auth_subject,display_name) VALUES($1,$1) RETURNING id',artist))[0].id;
  await rows("INSERT INTO st_member_roles(member_id,role_code) VALUES($1,'contributor')",contributor);
  await login(owner);
  const firstProject=await one("st_create_project('A','')");
  const secondProject=await one("st_create_project('B','')");
  const old=await one("st_create_task($1,'old pending','','translate')",firstProject);
  await login(artist);
  await one('st_claim_task($1)',old);
  const delivery=await one("st_submit($1,'synthetic approval candidate')",old);
  await admin();
  const add=async(project,n,state,time)=>{
    await rows("INSERT INTO st_tasks(project_id,title,kind,state,created_at) SELECT $1,'fixture '||i,'translate',$2,$3::timestamptz+interval '1 second'*i FROM generate_series(1,$4::int) i",project,state,time,n);
  };
  await add(firstProject,200,'open','2100-01-01');
  await add(secondProject,7,'submitted','2110-01-01');
  const previous=await identity();
  const records=await history();
  await login(owner);
  const legacy=await board(firstProject);
  assert.equal(legacy.tasks.length,200);
  assert.ok(!legacy.tasks.some(t=>t.id===old));
  assert.equal((await one('st_my_work()')).summary.review,1);
  pass('reproduced 201st task missing before migration');

  await admin();
  await db.exec('GRANT EXECUTE ON FUNCTION public.st_board(uuid) TO anon');
  await migrationFails(up);
  await db.exec('REVOKE EXECUTE ON FUNCTION public.st_board(uuid) FROM anon');
  await migrationFails(up.replace('batch.review_rows,','batch.review_rows + 1,'));
  assert.deepEqual(await identity(),previous);
  pass('ACL drift and unexpected definition roll back without partial installation');
  await db.exec(up);
  const installed=await identity();
  assert.deepEqual(installed.map(({prosrc,...rest})=>rest),previous.map(({prosrc,...rest})=>rest));
  await migrationFails(up);
  assert.deepEqual(await history(),records);
  pass('preserve function identity, grants and existing rows, reject repeated migration');

  await login(owner);
  const observed=await board(firstProject);
  assert.equal(observed.task_total,201);
  assert.equal(observed.review_total,1);
  assert.equal(observed.has_more,false);
  assert.equal(observed.tasks_have_more,false);
  assert.deepEqual(observed.task_counts,{open:200,claimed:0,submitted:1,approved:0,archived:0});
  assert.deepEqual(observed.tasks.slice(0,200),legacy.tasks);
  assert.deepEqual(ids(observed.tasks.filter(t=>t.state==='submitted')),[old]);
  assert.ok(observed.tasks.every(t=>t.project_id===firstProject));
  assert.equal((await one('st_task_detail($1)',old)).deliveries[0].id,delivery);
  assert.equal((await board(secondProject)).review_total,7);
  assert.equal(observed.can_review,true);
  pass('retain latest 200 and recover oldest submission, restricted to selected project');

  const unselected=await one('st_board()');
  assert.equal(unselected.task_total,0);
  assert.equal(unselected.review_total,0);
  assert.deepEqual(unselected.tasks,[]);
  assert.equal(unselected.can_review,false);
  await login(artist);
  assert.equal((await board(firstProject)).can_review,false);
  await assert.rejects(()=>board(secondProject),/无此项目权限/);
  await assert.rejects(()=>one("st_review($1,'approved','',1,'self')",delivery),/审核/);
  await db.exec('RESET ROLE;SET ROLE anon');
  await assert.rejects(()=>board(firstProject),e=>e.code==='42501');
  pass('null, anonymous, non-reviewer, self-review and cross-project safeguards unchanged');

  await scenario(async()=>{
    await rows('UPDATE st_tasks SET deleted_at=now() WHERE id=$1',old);
    await add(firstProject,30,'approved','2000-01-01');
    await login(owner);
    const hidden=await board(firstProject);
    assert.equal(hidden.tasks.length,200);
    assert.equal(hidden.task_total,230);
    assert.equal(hidden.review_total,0);
    assert.equal(hidden.has_more,false);
    assert.equal(hidden.tasks_have_more,true);
    assert.deepEqual(hidden.task_counts,{open:200,claimed:0,submitted:0,approved:30,archived:0});
    await admin();
    await rows('UPDATE st_projects SET deleted_at=now() WHERE id=$1',firstProject);
    await login(owner);
    await assert.rejects(()=>board(firstProject),/无此项目权限/);
  });
  pass('soft deletes excluded and review truncation distinct from task truncation');

  await scenario(async()=>{
    await add(firstProject,203,'submitted','1999-01-01');
    await add(firstProject,2,'submitted','2101-01-01');
    await login(owner);
    const partial=await board(firstProject);
    assert.equal(partial.task_total,406);
    assert.equal(partial.review_total,206);
    assert.equal(partial.tasks.length,400);
    assert.equal(partial.tasks.filter(t=>t.state==='submitted').length,202);
    assert.equal(new Set(ids(partial.tasks)).size,400);
    assert.equal(partial.has_more,true);
    assert.equal(partial.tasks_have_more,true);
    assert.ok(partial.tasks.every(t=>t.project_id===firstProject));
    assert.deepEqual(ids(partial.tasks.slice(2,200)),ids(legacy.tasks.slice(0,198)));
    assert.equal(partial.tasks.at(-1).title,'fixture 1');
    assert.equal(partial.tasks.at(-1).state,'submitted');
  });
  pass('display 200 recent and 200 oldest unlisted submissions, count full backlog without duplicates');

  await scenario(async()=>{
    await add(secondProject,405,'submitted','2025-01-01');
    await rows("UPDATE st_tasks SET created_at='2025-01-01' WHERE project_id=$1",secondProject);
    const ordered=(await rows('SELECT id FROM st_tasks WHERE project_id=$1 ORDER BY id DESC',secondProject)).map(r=>r.id);
    await login(owner);
    const first=await board(secondProject);
    assert.equal(first.review_total,412);
    assert.deepEqual(ids(first.tasks),[...ordered.slice(0,200),...ordered.slice(-200)]);
    assert.deepEqual(ids((await board(secondProject)).tasks),ids(first.tasks));
  });
  pass('timestamp ties have stable UUID ordering and a fixed upper bound');

  await scenario(async()=>{
    await login(owner);
    await one("st_review($1,'approved','accept',1,'typed')",delivery);
    const refreshed=await board(firstProject);
    assert.equal(refreshed.review_total,0);
    assert.equal(refreshed.task_counts.approved,1);
    assert.equal(refreshed.tasks.length,200);
    assert.equal(refreshed.has_more,false);
    assert.equal(refreshed.tasks_have_more,true);
    await one("st_set_project_block($1,$2,true,'blocked')",firstProject,contributor);
    await login(artist);
    await assert.rejects(()=>board(firstProject),/无此项目权限/);
  });
  pass('completed reviews leave the queue and project revocation removes visibility');

  await admin();
  await db.exec(down);
  assert.deepEqual(await identity(),previous);
  assert.deepEqual(await history(),records);
  await migrationFails(down);
  await db.exec(up);
  assert.deepEqual(await identity(),installed);
  assert.deepEqual(await history(),records);
  pass('rollback and reapply preserve all task, delivery and credit history');
  console.log('TOTAL',index);
} finally {await db.close()}
