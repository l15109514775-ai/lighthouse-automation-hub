// Owned, in-memory fixtures only. Never evaluates a database supplied by a caller.
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {PGlite} from '@electric-sql/pglite';
import {bootstrap} from './bootstrap.mjs';

const root = fileURLToPath(new URL('../../', import.meta.url));
const migrations = path.join(root, 'database/migrations');
const tool = path.join(root, 'tools/workbench_modules.py');
const python = process.env.PYTHON || 'python';
const args = process.argv.slice(2);
assert.equal(args.length, 2, 'Specify --through NNN for the reviewed boundary');
assert.equal(args[0], '--through');
assert.match(args[1], /^\d{3}$/);
const last = Number(args[1]);
assert(last >= 68);
const temp = path.join(root, 'build', 'test-temp');
await fs.mkdir(temp, {recursive: true});
const folder = await fs.mkdtemp(path.join(temp, 'workbench-'));
const digest = bytes => createHash('sha256').update(bytes).digest('hex');

function pythonRun(argv, success = true) {
  const child = spawnSync(python, ['-B', ...argv], {
    cwd: root, encoding: 'utf8', timeout: 45000, env: {...process.env, PYTHONUTF8: '1'}
  });
  if (child.error) throw child.error;
  if (success) assert.equal(child.status, 0, child.stderr);
  else assert.equal(child.status, 1, child.stderr);
  return child;
}

async function testGuards() {
  // Exercise the composer independently of a live CloudBase installation.
  pythonRun(['-c', String.raw`
import sys
from pathlib import Path
sys.path.insert(0, 'tools')
from configure import migration_body
from workbench_modules import migration_names
body = 'DO $fn$\nBEGIN\n-- COMMIT;\nPERFORM $$END;$$;\nEND\n$fn$;'
assert migration_body('101_fixture.sql', '-- x\nbegin;\n'+body+'\ncommit;\n') == body
for script in ['begin;select 1;', 'select 1; commit;', 'begin; commit; begin; commit;',
               'BEGIN; ROLLBACK; COMMIT;', 'begin; SELECT 1; END; COMMIT;', 'begin; COMMIT; SELECT 1;']:
    try: migration_body('101_fixture.sql',script)
    except ValueError: continue
    raise AssertionError('Nested or incomplete transaction accepted')
base = Path(sys.argv[1])
db = base/'fixture'
folder = db/'migrations'
folder.mkdir(parents=True)
(db/'migrations.json').write_text('["049_base.sql"]',encoding='utf8')
for i in range(49,69):
    if i != 52: (folder/f'{i:03}_base.sql').touch()
for expected in ['Missing migration 052', 'Ambiguous migration 052']:
    try: migration_names(db,68)
    except ValueError as exc: assert str(exc)==expected, exc
    else: raise AssertionError('Missing or duplicate migration accepted')
    if expected.startswith('Missing'):
        (folder/'052_one.sql').touch()
        (folder/'052_two.sql').touch()
`, folder]);
  console.log('PASS transaction boundaries and incomplete or ambiguous module selection');
}

async function testAtomic(sql, owner) {
  // Use base installation prerequisites only, leaving public empty for rollback checks.
  const db = new PGlite();
  try {
    await db.exec(`CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role BYPASSRLS;
      CREATE SCHEMA auth; CREATE SCHEMA storage;
      CREATE TABLE auth.users(id text primary key, username text, project text, email_verified boolean);
      INSERT INTO auth.users VALUES('fixture-owner','owner','fixture',true);
      CREATE FUNCTION auth.uid() RETURNS text LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('request.jwt.claim.sub',true),'') $$;
      GRANT USAGE ON SCHEMA auth,storage,public TO anon,authenticated,service_role;
      CREATE TABLE storage.buckets(id text PRIMARY KEY,name text UNIQUE,public boolean DEFAULT false,file_size_limit bigint,allowed_mime_types text[]);
      CREATE TABLE storage.objects(id uuid PRIMARY KEY DEFAULT gen_random_uuid(),bucket_id text REFERENCES storage.buckets(id),name text,owner_id text,metadata jsonb,created_at timestamptz DEFAULT now(),UNIQUE(bucket_id,name));
      GRANT ALL ON storage.buckets,storage.objects TO anon,authenticated,service_role;`);
    const row = async text => (await db.query(text)).rows[0];
    await db.exec("CREATE TABLE public.owned_sample(id int); INSERT INTO public.owned_sample VALUES (42)");
    await assert.rejects(() => db.exec(sql), /Only install into an empty environment/);
    await db.exec('ROLLBACK');
    assert.equal((await row('select id from public.owned_sample')).id, 42);
    await db.exec("DROP TABLE public.owned_sample; INSERT INTO storage.buckets(id) VALUES('owned')");
    await assert.rejects(() => db.exec(sql), /existing storage detected/);
    await db.exec("ROLLBACK; DELETE FROM storage.buckets WHERE id='owned'");
    const injected = sql.replace(/COMMIT;\s*$/i, 'SELECT 1/0; COMMIT;');
    assert.notEqual(injected, sql);
    await assert.rejects(() => db.exec(injected), /division by zero/);
    await db.exec('ROLLBACK');
    assert.equal((await row("SELECT to_regclass('public.st_members') AS table_id")).table_id, null);
    assert.equal((await row("SELECT count(*)::int AS n FROM storage.buckets")).n, 0);
    await db.exec(sql);
    await db.exec(owner);
    await assert.rejects(() => db.exec(owner), /owner already exists/);
    await db.exec('ROLLBACK');
    assert.equal((await row("SELECT count(*)::int AS n FROM st_member_roles WHERE role_code='owner'")).n, 1);
    await assert.rejects(() => db.exec(sql), /Only install into an empty environment/);
    await db.exec('ROLLBACK');
    console.log('PASS refuses nonempty public and storage, rolls back a late fault, installs a single owner');
  } finally { await db.close(); }
}

async function testContracts(sql) {
  const db = await bootstrap({installSql: sql});
  const reference = await bootstrap();
  try {
    for (const name of (await fs.readdir(migrations)).sort()) {
      const number = Number(name.slice(0, 3));
      if (number >= 50 && number <= last && name.endsWith('.sql'))
        await reference.exec(await fs.readFile(path.join(migrations, name), 'utf8'));
    }
    for (const query of [
      'SELECT version FROM st_schema_migrations ORDER BY 1',
      `SELECT relname,relrowsecurity FROM pg_class WHERE relnamespace='public'::regnamespace
         AND relkind IN ('r','v') ORDER BY 1`,
      `SELECT proname,oidvectortypes(proargtypes),prosecdef,proconfig,proacl::text FROM pg_proc
         WHERE pronamespace='public'::regnamespace AND left(proname,3)='st_' ORDER BY 1,2`,
      `SELECT tablename,policyname,cmd,roles::text FROM pg_policies
         WHERE schemaname IN ('public','storage') ORDER BY 1,2`
    ]) assert.deepEqual((await db.query(query)).rows, (await reference.query(query)).rows);
    const row = async text => (await db.query(text)).rows[0];
    assert.equal((await row("SELECT count(*)::int n FROM storage.buckets WHERE public")).n, 0);
    assert.equal((await row(`SELECT count(*)::int n FROM pg_class WHERE relkind='r'
      AND relnamespace='public'::regnamespace AND NOT relrowsecurity`)).n, 0);
    assert.equal((await row(`SELECT count(*)::int n FROM pg_proc WHERE pronamespace='public'::regnamespace
       AND proname IN ('st_cloud_source_ready','st_subtitle_source_check')
       AND position('fixture-community' IN prosrc)>0`)).n, 2);
    await db.exec("SET ROLE authenticated");
    await assert.rejects(() => db.query("SELECT * FROM st_subtitle_auto_policy"));
    await db.exec("RESET ROLE; SET ROLE anon");
    await assert.rejects(() => db.query("SELECT * FROM st_members"));
    console.log('PASS matches sequential migration ledger, relations, function privileges, policies and host validation');
  } finally { await reference.close(); await db.close(); }
}

try {
  await testGuards();
  const config = path.join(folder,'fixture.json');
  const out = path.join(folder,'new-db');
  const cfg = {
    environment_id:'fixture-community',website_url:'https://fixture.tcloudbaseapp.com/',
    cloud_environment_name:'fixture-cloud',text_api_url:'https://fixture-provider.test/v1',
    text_model:'fixture-model',owner_auth_subject:'fixture-owner'
  };
  await fs.writeFile(config,JSON.stringify(cfg));
  pythonRun([tool,...args,'--check']);
  const generate = [tool,...args,'--config',config,'--out',out];
  pythonRun(generate);
  pythonRun(generate,false);
  const read = name => fs.readFile(path.join(out,name),'utf8');
  const manifest = JSON.parse(await read('bundle.json'));
  assert.equal(manifest.through,args[1]);
  const base = JSON.parse(await fs.readFile(path.join(root,'database/migrations.json'),'utf8'));
  assert.equal(manifest.sources.length,base.length + last - 49);
  for (const {name,sha256} of manifest.sources)
    assert.equal(digest(await fs.readFile(path.join(migrations,name))),sha256);
  for (const [name,sha256] of Object.entries(manifest.output_sha256))
    assert.equal(digest(await read(name)),sha256);
  const sql = await read('INSTALL_WORKBENCH.sql');
  assert(!sql.includes('example-env'));
  await testAtomic(sql,await read('SET_FIRST_OWNER.sql'));
  await testContracts(sql);
  console.log('PASS complete offline installation',manifest.sources.length,'migrations through',args[1]);
} finally {
  const relative = path.relative(temp,path.resolve(folder));
  if (!relative || relative.startsWith('..') || path.isAbsolute(relative)) throw Error('Outside test root');
  await fs.rm(folder,{recursive:true,force:true});
}
