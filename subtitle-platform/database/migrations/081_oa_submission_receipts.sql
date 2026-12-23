-- Stop the OA consumer and resolve in-flight work first. This records evidence
-- of submission only. It does not establish public availability or backfill old rows.
begin;
set local lock_timeout='3s';
set local statement_timeout='15s';
set local search_path=pg_catalog;
select pg_advisory_xact_lock(hashtextextended('lighthouse:081_oa_submission_receipts',0));
lock table public.st_project_drafts,public.st_draft_reviews in share row exclusive mode;
do $idle$
begin
 if not exists(select from public.st_schema_migrations where version='079_oa_publish_guard')
    or exists(select from public.st_project_drafts where state='processing')
    or exists(select from public.st_draft_reviews where state='publishing')
 then raise exception '081 prerequisites or in-flight jobs'; end if;
end
$idle$;

do $guard$
begin
 if exists(
  select from (values
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'c93a9fcc77bb6cc262595cdbd5fffca02dc8adc715045ad35ee5a7a3f144ef13',true),
   ('public.st_submission_review(uuid,text)'::regprocedure::oid,'60752c4f92f03e8835565c0aa484d9807a8e8fbdc9c6651d9b933091fb81783f',false)
  ) expected(fn,body_sha,worker) left join pg_proc p on p.oid=expected.fn
  where p.oid is null or encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   or p.proowner<>current_user::regrole or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
   or p.prorettype<>'jsonb'::regtype or p.provolatile<>'v' or p.prokind<>'f'
   or has_function_privilege('anon',p.oid,'execute') is distinct from expected.worker
   or not has_function_privilege('authenticated',p.oid,'execute')
   or has_function_privilege('service_role',p.oid,'execute')
   or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             where a.grantee not in (p.proowner,'anon'::regrole,'authenticated'::regrole))
 ) or not exists(
  select from pg_proc p where p.oid='public.st_draft_access(uuid)'::regprocedure
   and encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')='f866c4643cb4f59ff7de8b0492bdeafc4ea2adf0309269e4c835980c53d80d30'
   and p.prosecdef and p.proconfig=array['search_path=pg_catalog'] and p.provolatile='s'
   and p.proowner=current_user::regrole and p.prorettype='boolean'::regtype
   and not exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a where a.grantee<>p.proowner)
 ) then raise exception '081 OA definition or ACL drift'; end if;
end
$guard$;

-- Preserve the evidence across rollback and cleanup. No media, URLs, member
-- details or foreign keys that could prevent source cleanup are stored here.
do $create$
begin
 if (to_regclass('public.st_oa_submission_receipts') is not null) is distinct from
    exists(select from public.st_schema_migrations where version='081r_oa_submission_receipts_rollback')
 then raise exception '081 unexpected receipt store'; end if;
 if to_regclass('public.st_oa_submission_receipts') is null then
  create table public.st_oa_submission_receipts(
   id uuid primary key,
   attempt uuid unique not null,
   version integer not null check(version=2),
   revision text not null check(revision collate "C" ~ '^[0-9a-f]{64}$'),
   sha256 text not null check(sha256 collate "C" ~ '^[0-9a-f]{64}$'),
   draft_id text not null check(draft_id collate "C" ~ '^[1-9][0-9]{0,17}$'),
   bvid text collate "C" unique check(bvid ~ '^BV[A-Za-z0-9]{10}$'),
   recorded_at timestamptz not null default clock_timestamp()
  );
  alter table public.st_oa_submission_receipts enable row level security;
  revoke all on public.st_oa_submission_receipts from public,anon,authenticated,service_role;
 end if;
end
$create$;

do $store$
declare t pg_class;
begin
 select * into strict t from pg_class where oid='public.st_oa_submission_receipts'::regclass;
 if t.relkind<>'r' or not t.relrowsecurity or t.relforcerowsecurity or t.relowner<>current_user::regrole
   or exists(select from aclexplode(coalesce(t.relacl,acldefault('r',t.relowner))) a where a.grantee<>t.relowner)
   or exists(select from pg_trigger where tgrelid=t.oid and not tgisinternal)
   or exists(select from pg_policy where polrelid=t.oid)
   or exists(select from pg_constraint where conrelid=t.oid and contype='f')
   or (select array_agg(attname||':'||atttypid::regtype::text||case when attnotnull then '' else '?' end order by attnum)
       from pg_attribute where attrelid=t.oid and attnum>0 and not attisdropped)
      is distinct from array['id:uuid','attempt:uuid','version:integer','revision:text','sha256:text','draft_id:text','bvid:text?','recorded_at:timestamp with time zone']
   or not exists(select from pg_constraint where conrelid=t.oid and contype='p' and conkey=array[1]::smallint[])
   or not exists(select from pg_constraint where conrelid=t.oid and contype='u' and conkey=array[2]::smallint[])
   or not exists(select from pg_constraint where conrelid=t.oid and contype='u' and conkey=array[7]::smallint[])
 then raise exception '081 unsafe receipt store'; end if;
end
$store$;

create or replace function public.st_submission_review(p_id uuid,p_approve text default null) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare d public.st_project_drafts; r public.st_draft_reviews; begin
 select * into strict d from public.st_project_drafts where id=p_id;
 if not public.st_draft_access(d.task_id) or d.member_id is distinct from public.st_actor() then raise exception '无权访问'; end if;
 select * into r from public.st_draft_reviews where id=p_id for update;
 if not found then return '{}'::jsonb; end if;
 if p_approve is not null then
  if p_approve<>r.revision or r.state<>'review' or d.state<>'saved' or
   not exists(
    select from public.st_uploads u
    join public.st_tasks t on t.id=u.task_id and t.project_id=u.project_id
    join public.st_claims c on c.task_id=t.id and c.project_id=t.project_id and c.member_id=u.member_id
    where u.id=d.id and u.task_id=d.task_id and u.member_id=d.member_id
     and c.released_at is null and c.claimed_at<=u.created_at
     and t.kind='publish' and t.state not in ('approved','archived') and t.deleted_at is null
    for share of u,t,c
   )
   then raise exception '稿件或权限已变化，请刷新'; end if;
  update public.st_draft_reviews set state='approved',approved_by=d.member_id,approved_at=now(),updated_at=now() where id=p_id;
  return '{"state":"approved"}'::jsonb;
 end if;
 return jsonb_build_object('state',r.state,'revision',r.revision,'image',replace(encode(r.jpeg,'base64'),chr(10),''))
  || coalesce((select jsonb_build_object('bvid',e.bvid) from public.st_oa_submission_receipts e
      where r.state='submitted' and e.id=r.id and e.attempt=r.attempt and e.revision=r.revision),'{}'::jsonb);
end $$;

create or replace function public.st_submission_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare evidence json; pic bytea; r public.st_draft_reviews; begin
 if p_attempt is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
 -- A read-only check for this exact click. Ambiguous attempts authorize nothing.
 if p_action='check_publish' then
  return jsonb_build_object('allowed',exists(
   select from public.st_draft_reviews v join public.st_project_drafts d on d.id=v.id
   join public.st_draft_allow w on w.member_id=v.approved_by join public.st_members m on m.id=w.member_id
   join public.st_tasks t on t.id=d.task_id
   join public.st_projects p on p.id=t.project_id
   join public.st_uploads u on u.id=d.id and u.member_id=d.member_id and u.task_id=t.id and u.project_id=p.id
   join public.st_claims c on c.task_id=t.id and c.project_id=p.id and c.member_id=d.member_id
    and c.released_at is null and c.claimed_at<=u.created_at and c.claimed_at<=v.approved_at
   where v.id=p_id and v.attempt=p_attempt and v.state='publishing' and v.revision=p_data
   and v.approved_by=d.member_id and m.state='active' and d.state='saved'
   and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived')
   and p.deleted_at is null and p.state='active'
   and not exists(select from public.st_project_blocks b where b.project_id=p.id and b.member_id=d.member_id)
   and (exists(select from public.st_project_members pm where pm.project_id=p.id and pm.member_id=d.member_id)
        or exists(select from public.st_member_roles mr where mr.member_id=d.member_id and mr.role_code='owner'))
   and not exists(select from public.st_oa_empty_claims where attempt=p_attempt)
   and not exists(select from public.st_project_drafts where attempt=p_attempt)
   and not exists(select from public.st_dynamic_posts where attempt=p_attempt)
   and not exists(select from public.st_draft_reviews where attempt=p_attempt and id<>p_id)
  ));
 end if;
 -- Recovery probes never claim, clear, requeue or disclose payloads.
 if p_action in ('claim','lookup_attempt') then
  if not pg_try_advisory_xact_lock(hashtextextended('oa-claim:' || p_attempt::text,0)) then
   if p_action='lookup_attempt' then return jsonb_build_object('state','busy'); end if;
   raise exception 'claim attempt busy' using errcode='55P03';
  end if;
  -- A lane-specific committed receipt is the only evidence of an empty poll.
  -- Keep the UUID reserved after the proof expires. A delayed lookup must not
  -- release a claim that has since acquired any contradictory business row.
  if p_action='lookup_attempt' and (
     exists(select from public.st_project_drafts where attempt=p_attempt) or
     exists(select from public.st_dynamic_posts where attempt=p_attempt)) then
   return jsonb_build_object('state','ambiguous');
  end if;
  if exists(select from public.st_oa_empty_claims where attempt=p_attempt) then
   if p_action='claim' then
    raise exception 'claim attempt already used' using errcode='23505';
   end if;
   if p_id is not null or exists(select from public.st_draft_reviews where attempt=p_attempt) then
    return jsonb_build_object('state','ambiguous');
   end if;
   if exists(select from public.st_oa_empty_claims where attempt=p_attempt and lane='review'
           and recorded_at>clock_timestamp()-interval '168 hours' and recorded_at<=clock_timestamp()) then
    return jsonb_build_object('state','empty','lane','review','attempt',p_attempt);
   end if;
   return jsonb_build_object('state','not_found');
  end if;
  if p_action='lookup_attempt' then
   return (
    select case
      when count(*)=0 then jsonb_build_object('state','not_found')
      when count(*)<>1 or not bool_and(x.state in ('publishing','submitted','unknown','blocked')
           and (p_id is null or x.id=p_id)) then jsonb_build_object('state','ambiguous')
      else jsonb_build_object('id',min(x.id::text),'attempt',p_attempt,'state',min(x.state))
    end
    from (select id,state from public.st_draft_reviews where attempt=p_attempt limit 2) x
   );
  end if;
  if exists(select 1 from public.st_project_drafts where attempt=p_attempt)
     or exists(select 1 from public.st_draft_reviews where attempt=p_attempt)
     or exists(select 1 from public.st_dynamic_posts where attempt=p_attempt) then
   raise exception 'claim attempt already used' using errcode='23505';
  end if;
 end if;
 if p_action='preview' then
  if p_data is null or length(p_data)>2700000 or not exists(select 1 from public.st_project_drafts where id=p_id and attempt=p_attempt and state='saved') then raise exception 'invalid preview'; end if;
  pic=decode(p_data,'base64');
  if substring(pic from 1 for 3)<>decode('ffd8ff','hex') then raise exception 'invalid jpeg'; end if;
  -- Identical evidence for the same saved attempt survives later revocation.
  if exists(select from public.st_draft_reviews where id=p_id and revision=encode(sha256(pic),'hex') and jpeg=pic)
  then return '{}'::jsonb; end if;
  -- A saved receipt can refresh updated_at. Bind the claim to the original
  -- upload as well, and keep authorization stable through the first insert.
  perform 1 from public.st_project_drafts d
   join public.st_uploads u on u.id=d.id and u.task_id=d.task_id and u.member_id=d.member_id
   join public.st_draft_allow w on w.member_id=d.member_id join public.st_members m on m.id=w.member_id
   join public.st_tasks t on t.id=d.task_id and t.project_id=u.project_id
   join public.st_projects p on p.id=t.project_id
   join public.st_claims c on c.task_id=t.id and c.member_id=d.member_id and c.released_at is null
   where d.id=p_id and d.attempt=p_attempt and d.state='saved' and m.state='active'
   and c.claimed_at<=u.created_at and c.claimed_at<=d.updated_at
   and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived')
   and p.deleted_at is null and p.state='active'
   and not exists(select from public.st_project_blocks b where b.project_id=p.id and b.member_id=d.member_id)
   and (exists(select from public.st_project_members pm where pm.project_id=p.id and pm.member_id=d.member_id)
        or exists(select from public.st_member_roles mr where mr.member_id=d.member_id and mr.role_code='owner'))
   for share of d,u,w,m,t,p,c;
  if not found then raise exception 'invalid preview'; end if;
  insert into public.st_draft_reviews(id,jpeg,revision) values(p_id,pic,encode(sha256(pic),'hex')) on conflict(id) do nothing;
  if not exists(select 1 from public.st_draft_reviews where id=p_id and revision=encode(sha256(pic),'hex') and jpeg=pic) then raise exception 'preview conflict'; end if;
 elsif p_action='claim' then
  select v.* into r from public.st_draft_reviews v join public.st_project_drafts d on d.id=v.id
   join public.st_draft_allow w on w.member_id=v.approved_by join public.st_members m on m.id=w.member_id
   join public.st_tasks t on t.id=d.task_id
   join public.st_projects p on p.id=t.project_id
   join public.st_uploads u on u.id=d.id and u.member_id=d.member_id and u.task_id=t.id and u.project_id=p.id
   join public.st_claims c on c.task_id=t.id and c.project_id=p.id and c.member_id=d.member_id
    and c.released_at is null and c.claimed_at<=u.created_at and c.claimed_at<=v.approved_at
   where v.state='approved' and v.approved_by=d.member_id and m.state='active' and d.state='saved'
   and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived')
   and p.deleted_at is null and p.state='active'
   order by v.approved_at limit 1 for update of v,d,p,t,c,m,w,u skip locked;
  if not found then
   insert into public.st_oa_empty_claims(attempt,lane) values(p_attempt,'review');
   return null;
  end if;
  update public.st_draft_reviews set state='publishing',attempt=p_attempt,updated_at=now() where id=r.id;
  return jsonb_build_object('id',r.id,'revision',r.revision);
 elsif p_action='submitted_v2' then
  -- Use json, not jsonb, to count every key including duplicates. No coercion
  -- of numeric draft IDs, quoted versions, nulls or alternate field names.
  if p_id is null or p_data is null or octet_length(p_data)>2048 then raise exception 'invalid submission receipt'; end if;
  evidence:=p_data::json;
  if json_typeof(evidence)<>'object' then raise exception 'invalid submission receipt'; end if;
  if (select array_agg(k order by k collate "C") from json_object_keys(evidence) k)
       is distinct from array['bvid','draft_id','revision','sha256','version']
   or json_typeof(evidence->'version')<>'number' or evidence->>'version'<>'2'
   or json_typeof(evidence->'revision')<>'string' or (evidence->>'revision') collate "C" !~ '^[0-9a-f]{64}$'
   or json_typeof(evidence->'sha256')<>'string' or (evidence->>'sha256') collate "C" !~ '^[0-9a-f]{64}$'
   or json_typeof(evidence->'draft_id')<>'string' or (evidence->>'draft_id') collate "C" !~ '^[1-9][0-9]{0,17}$'
   or json_typeof(evidence->'bvid') not in ('string','null')
   or (evidence->>'bvid') collate "C" !~ '^BV[A-Za-z0-9]{10}$'
  then raise exception 'invalid submission receipt'; end if;

  -- A receipt records an action already taken. Do not make reconciliation
  -- depend on grants or task visibility that may have changed after the click.
  select * into r from public.st_draft_reviews where id=p_id and attempt=p_attempt for update;
  if not found or r.state not in ('publishing','submitted') or r.revision<>evidence->>'revision'
   or exists(select from public.st_draft_reviews where attempt=p_attempt and id<>p_id)
   or exists(select from public.st_project_drafts where attempt=p_attempt)
   or exists(select from public.st_dynamic_posts where attempt=p_attempt)
   or exists(select from public.st_oa_empty_claims where attempt=p_attempt)
  then raise exception 'submission attempt mismatch'; end if;
  if r.state='submitted' then
   -- Historical successes without v2 evidence cannot acquire a BV by retry.
   if not exists(select from public.st_oa_submission_receipts e
    where e.id=r.id and e.attempt=r.attempt and e.version=2 and e.revision=r.revision
     and e.sha256=evidence->>'sha256' and e.draft_id=evidence->>'draft_id'
     and e.bvid is not distinct from (evidence->>'bvid'))
   then raise exception 'submission receipt conflict'; end if;
  else
   perform 1 from public.st_project_drafts d
    join public.st_uploads u on u.id=d.id and u.member_id=d.member_id and u.task_id=d.task_id
    join public.st_tasks t on t.id=d.task_id and t.project_id=u.project_id
    where d.id=r.id and d.state='saved' and d.member_id=r.approved_by and u.sha256=evidence->>'sha256'
    for share of d,u,t;
   if not found then raise exception 'submission source mismatch'; end if;
   insert into public.st_oa_submission_receipts(id,attempt,version,revision,sha256,draft_id,bvid)
    values(r.id,r.attempt,2,r.revision,evidence->>'sha256',evidence->>'draft_id',evidence->>'bvid')
    on conflict do nothing;
   if not found then raise exception 'submission receipt conflict'; end if;
   update public.st_draft_reviews set state='submitted',updated_at=now()
    where id=p_id and attempt=p_attempt and state='publishing';
   if not found then raise exception 'submission attempt mismatch'; end if;
  end if;
  return jsonb_build_object('state','submitted','bvid',evidence->>'bvid');
 elsif p_action in ('submitted','unknown','blocked') then
  if p_action='submitted' then
   if p_data is not null then raise exception 'unexpected legacy receipt data'; end if;
   select * into r from public.st_draft_reviews where id=p_id and attempt=p_attempt for update;
   if found and r.state='submitted' then return '{}'::jsonb; end if;
  end if;
  update public.st_draft_reviews set state=p_action,updated_at=now() where id=p_id and attempt=p_attempt and state in ('publishing',p_action);
  if not found then raise exception 'attempt mismatch'; end if;
 elsif p_action='recover' then
  -- Caller holds the exclusive Bilibili worker lock. Never replay a lost click.
  update public.st_draft_reviews set state='unknown',updated_at=now() where state='publishing';
 else raise exception 'unknown action'; end if;
 return '{}'::jsonb;
end $$;

do $guard$
begin
 if exists(
  select from (values
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'c29dd03f5f5ee3011879c273cbb5930d6d52cecc47bd0be3dbc0c6ee4e6f015c',true),
   ('public.st_submission_review(uuid,text)'::regprocedure::oid,'695251ba79c132dab2a150592e49336427b202cf5a4d68ee14dab9a2d6f2ea38',false)
  ) expected(fn,body_sha,worker) left join pg_proc p on p.oid=expected.fn
  where p.oid is null or encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   or p.proowner<>current_user::regrole or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
   or p.prorettype<>'jsonb'::regtype or p.provolatile<>'v' or p.prokind<>'f'
   or has_function_privilege('anon',p.oid,'execute') is distinct from expected.worker
   or not has_function_privilege('authenticated',p.oid,'execute')
   or has_function_privilege('service_role',p.oid,'execute')
   or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             where a.grantee not in (p.proowner,'anon'::regrole,'authenticated'::regrole))
 ) or not exists(
  select from pg_proc p where p.oid='public.st_draft_access(uuid)'::regprocedure
   and encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')='f866c4643cb4f59ff7de8b0492bdeafc4ea2adf0309269e4c835980c53d80d30'
   and p.prosecdef and p.proconfig=array['search_path=pg_catalog'] and p.provolatile='s'
   and p.proowner=current_user::regrole and p.prorettype='boolean'::regtype
   and not exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a where a.grantee<>p.proowner)
 ) then raise exception '081 OA definition or ACL drift'; end if;
end
$guard$;

insert into public.st_schema_migrations(version) values('081_oa_submission_receipts') on conflict do nothing;
commit;
