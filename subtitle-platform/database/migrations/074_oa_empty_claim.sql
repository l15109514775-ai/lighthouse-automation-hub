-- Pause the single consumer and resolve open intents before changing claim RPCs.
-- Empty receipts contain no payload. A claim keeps its original empty response
-- ({} or SQL NULL). Only a later lookup can read the proof, for seven days.
begin;
set local lock_timeout='3s';
set local statement_timeout='15s';
set local search_path=pg_catalog;
lock table public.st_project_drafts,public.st_draft_reviews,public.st_dynamic_posts in share row exclusive mode;
do $idle$
begin
 if not exists(select from public.st_schema_migrations where version='071_publication_receipts')
    or exists(select from public.st_project_drafts where state='processing')
    or exists(select from public.st_draft_reviews where state='publishing')
    or exists(select from public.st_dynamic_posts where state='processing')
 then raise exception '074 prerequisites or in-flight jobs'; end if;
end
$idle$;
do $guard$
begin
 if exists(
  select from (values
   ('public.st_draft_worker(text,text,uuid,uuid)'::regprocedure::oid,'f835a852b4bc4cd7637e0d6b4f3c3b37b073aa3c54268a0f66bf67b92471c34e'),
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'eda731f32671c2578eec90fb41945351d57018607c6dbcee979298eb095ef8ff'),
   ('public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'7ef06dc3816a3d351961f9c4c16826276e3cb18ea5a32a580da16cec90c4bb72'),
   ('public.st_draft_worker_custom(text,text,uuid,uuid)'::regprocedure::oid,'df9d07d6ba9e22652a0485ec7fa66c5dfe7cbeb97bce53a7430fb1566795c912')
  ) expected(fn,body_sha) left join pg_proc p on p.oid=expected.fn
  where p.oid is null or encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
   or p.prorettype<>'jsonb'::regtype or p.provolatile<>'v' or p.prokind<>'f'
   or not has_function_privilege('anon',p.oid,'execute')
   or not has_function_privilege('authenticated',p.oid,'execute')
   or has_function_privilege('service_role',p.oid,'execute')
   or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             where a.grantee=0 and a.privilege_type='EXECUTE')
 ) then raise exception '074 OA definition or ACL drift'; end if;
end
$guard$;
do $fresh$
begin
 if to_regclass('public.st_oa_empty_claims') is not null and not exists(
   select from public.st_schema_migrations where version='074r_oa_empty_claim_rollback')
 then raise exception '074 unexpected receipt store'; end if;
end
$fresh$;

-- Append only on a committed empty claim. The retained UUID prevents reuse
-- after expiry; old rows are never used to clear intents or republish jobs.
create table if not exists public.st_oa_empty_claims(
 attempt uuid primary key,
 lane text not null check(lane in ('draft','review','dynamic')),
 recorded_at timestamptz not null default clock_timestamp()
);
alter table public.st_oa_empty_claims enable row level security;
revoke all on table public.st_oa_empty_claims from public,anon,authenticated,service_role;
do $store$
declare
 t pg_class;
begin
 select * into strict t from pg_class where oid='public.st_oa_empty_claims'::regclass;
 if t.relkind<>'r' or not t.relrowsecurity or t.relforcerowsecurity
   or t.relowner<>(current_user::regrole)::oid
   or exists(select from aclexplode(coalesce(t.relacl,acldefault('r',t.relowner))) a
             where a.grantee=0 or a.grantee in ('anon'::regrole,'authenticated'::regrole,'service_role'::regrole))
   or exists(select from pg_trigger where tgrelid=t.oid and not tgisinternal)
   or not exists(select from pg_constraint where conrelid=t.oid and contype='p' and conkey=array[1]::smallint[])
   or (select array_agg(attname||':'||atttypid::regtype::text order by attnum)
       from pg_attribute where attrelid=t.oid and attnum>0 and not attisdropped and attnotnull)
      is distinct from array['attempt:uuid','lane:text','recorded_at:timestamp with time zone']
   or exists(select from pg_proc where oid in (
       'public.st_draft_worker(text,text,uuid,uuid)'::regprocedure,
       'public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure,
       'public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure) and proowner<>t.relowner)
 then raise exception '074 unsafe receipt store or unexpected owner'; end if;
end
$store$;

create or replace function public.st_draft_worker(p_key text,p_action text,p_attempt uuid,p_id uuid default null) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare d public.st_project_drafts; u public.st_uploads; begin
 if p_attempt is null or p_key is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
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
     exists(select from public.st_draft_reviews where attempt=p_attempt) or
     exists(select from public.st_dynamic_posts where attempt=p_attempt)) then
   return jsonb_build_object('state','ambiguous');
  end if;
  if exists(select from public.st_oa_empty_claims where attempt=p_attempt) then
   if p_action='claim' then
    raise exception 'claim attempt already used' using errcode='23505';
   end if;
   if p_id is not null or exists(select from public.st_project_drafts where attempt=p_attempt) then
    return jsonb_build_object('state','ambiguous');
   end if;
   if exists(select from public.st_oa_empty_claims where attempt=p_attempt and lane='draft'
           and recorded_at>clock_timestamp()-interval '168 hours' and recorded_at<=clock_timestamp()) then
    return jsonb_build_object('state','empty','lane','draft','attempt',p_attempt);
   end if;
   return jsonb_build_object('state','not_found');
  end if;
  if p_action='lookup_attempt' then
   return (
    select case
      when count(*)=0 then jsonb_build_object('state','not_found')
      when count(*)<>1 or not bool_and(x.state in ('processing','saved','needs_check')
           and (p_id is null or x.id=p_id)) then jsonb_build_object('state','ambiguous')
      else jsonb_build_object('id',min(x.id::text),'attempt',p_attempt,'state',min(x.state))
    end
    from (select id,state from public.st_project_drafts where attempt=p_attempt limit 2) x
   );
  end if;
  if exists(select 1 from public.st_project_drafts where attempt=p_attempt)
     or exists(select 1 from public.st_draft_reviews where attempt=p_attempt)
     or exists(select 1 from public.st_dynamic_posts where attempt=p_attempt) then
   raise exception 'claim attempt already used' using errcode='23505';
  end if;
 end if;
 if p_action='claim' then
 -- Only untouched work on active projects can expire here. Preserve source and attempt.
 update public.st_project_drafts q set state='needs_check',updated_at=clock_timestamp()
 from public.st_tasks t join public.st_projects p on p.id=t.project_id
 where t.id=q.task_id and q.state='queued' and q.attempt is null and t.kind='publish'
   and t.deleted_at is null and p.deleted_at is null and p.state='active'
   and q.updated_at<=clock_timestamp()-interval '23 hours';
 select q.* into d from public.st_project_drafts q join public.st_tasks t on t.id=q.task_id
 join public.st_projects p on p.id=t.project_id join public.st_draft_allow w on w.member_id=q.member_id join public.st_members m on m.id=w.member_id
 join public.st_claims c on c.task_id=t.id and c.member_id=q.member_id and c.released_at is null and c.claimed_at<=q.updated_at
 where q.state='queued' and q.updated_at>clock_timestamp()-interval '23 hours' and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived') and p.deleted_at is null and p.state='active' and m.state='active'
 order by q.updated_at limit 1 for update of q,t,p,w,m,c skip locked;
 if d.id is null then
   insert into public.st_oa_empty_claims(attempt,lane) values(p_attempt,'draft');
   return '{}'::jsonb;
  end if;
 select * into strict u from public.st_uploads where id=d.id;
 update public.st_project_drafts set attempt=p_attempt,state='processing',read_links=null,updated_at=now() where id=d.id;
 return jsonb_build_object('id',d.id,'title',d.title,'description',d.description,'source',d.source_url,'path',u.object_path,'sha256',u.sha256,'bytes',u.byte_size,'links',d.read_links);
 elsif p_action in ('saved','needs_check') then
 update public.st_project_drafts set state=p_action,updated_at=now() where id=p_id and attempt=p_attempt and state in ('processing',p_action);
 if not found then raise exception '任务不匹配'; end if;
 return jsonb_build_object('state',p_action);
 end if;
 raise exception '未知操作';
end $$;

create or replace function public.st_submission_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare pic bytea; r public.st_draft_reviews; begin
 if p_attempt is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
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
  if length(p_data)>2700000 or not exists(select 1 from public.st_project_drafts where id=p_id and attempt=p_attempt and state='saved') then raise exception 'invalid preview'; end if;
  pic=decode(p_data,'base64');
  if substring(pic from 1 for 3)<>decode('ffd8ff','hex') then raise exception 'invalid jpeg'; end if;
  insert into public.st_draft_reviews(id,jpeg,revision) values(p_id,pic,encode(sha256(pic),'hex')) on conflict(id) do nothing;
  if not exists(select 1 from public.st_draft_reviews where id=p_id and revision=encode(sha256(pic),'hex')) then raise exception 'preview conflict'; end if;
 elsif p_action='claim' then
  select v.* into r from public.st_draft_reviews v join public.st_project_drafts d on d.id=v.id
   join public.st_draft_allow w on w.member_id=v.approved_by join public.st_members m on m.id=w.member_id
   join public.st_tasks t on t.id=d.task_id
   join public.st_projects p on p.id=t.project_id
   join public.st_claims c on c.task_id=t.id and c.member_id=d.member_id and c.released_at is null and c.claimed_at<=v.approved_at
   where v.state='approved' and v.approved_by=d.member_id and m.state='active' and d.state='saved'
   and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived')
   and p.deleted_at is null and p.state='active'
   order by v.approved_at limit 1 for update of v,d,p,t,c,m,w skip locked;
  if not found then
   insert into public.st_oa_empty_claims(attempt,lane) values(p_attempt,'review');
   return null;
  end if;
  update public.st_draft_reviews set state='publishing',attempt=p_attempt,updated_at=now() where id=r.id;
  return jsonb_build_object('id',r.id,'revision',r.revision);
 elsif p_action in ('submitted','unknown','blocked') then
  update public.st_draft_reviews set state=p_action,updated_at=now() where id=p_id and attempt=p_attempt and state in ('publishing',p_action);
  if not found then raise exception 'attempt mismatch'; end if;
 elsif p_action='recover' then
  -- Caller holds the exclusive Bilibili worker lock. Never replay a lost click.
  update public.st_draft_reviews set state='unknown',updated_at=now() where state='publishing';
 else raise exception 'unknown action'; end if;
 return '{}'::jsonb;
end $$;

create or replace function public.st_dynamic_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare j public.st_dynamic_posts;begin
 if p_attempt is null or not exists(select from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问';end if;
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
     exists(select from public.st_draft_reviews where attempt=p_attempt)) then
   return jsonb_build_object('state','ambiguous');
  end if;
  if exists(select from public.st_oa_empty_claims where attempt=p_attempt) then
   if p_action='claim' then
    raise exception 'claim attempt already used' using errcode='23505';
   end if;
   if p_id is not null or exists(select from public.st_dynamic_posts where attempt=p_attempt) then
    return jsonb_build_object('state','ambiguous');
   end if;
   if exists(select from public.st_oa_empty_claims where attempt=p_attempt and lane='dynamic'
           and recorded_at>clock_timestamp()-interval '168 hours' and recorded_at<=clock_timestamp()) then
    return jsonb_build_object('state','empty','lane','dynamic','attempt',p_attempt);
   end if;
   return jsonb_build_object('state','not_found');
  end if;
  if p_action='lookup_attempt' then
   return (
    select case
      when count(*)=0 then jsonb_build_object('state','not_found')
      when count(*)<>1 or not bool_and(x.state in ('processing','published','unknown','blocked')
           and (p_id is null or x.id=p_id)) then jsonb_build_object('state','ambiguous')
      else jsonb_build_object('id',min(x.id::text),'attempt',p_attempt,'state',min(x.state))
    end
    from (select id,state from public.st_dynamic_posts where attempt=p_attempt limit 2) x
   );
  end if;
  if exists(select 1 from public.st_project_drafts where attempt=p_attempt)
     or exists(select 1 from public.st_draft_reviews where attempt=p_attempt)
     or exists(select 1 from public.st_dynamic_posts where attempt=p_attempt) then
   raise exception 'claim attempt already used' using errcode='23505';
  end if;
 end if;
 if p_action='claim' then
  update public.st_dynamic_posts set state='unknown',updated_at=now() where state='processing' and updated_at<now()-interval '15 minutes';
  select p.* into j from public.st_dynamic_posts p join public.st_dynamic_allow a on a.member_id=p.member_id join public.st_members m on m.id=a.member_id where p.state='queued' and m.state='active' order by p.created_at limit 1 for update of p,a,m skip locked;
  if not found then
   insert into public.st_oa_empty_claims(attempt,lane) values(p_attempt,'dynamic');
   return '{}'::jsonb;
  end if;
  update public.st_dynamic_posts set state='processing',attempt=p_attempt,updated_at=now() where id=j.id;
  return jsonb_build_object('id',j.id,'caption',j.caption,'images',j.images);
 elsif p_action in ('published','blocked','unknown') then
  if p_action='published' and (p_data is null or p_data !~ '^https://t[.]bilibili[.]com/[1-9][0-9]{0,24}$') then raise exception '回执无效';end if;
  if p_action<>'published' and p_data is not null then raise exception '回执状态不符'; end if;
  select p.* into j from public.st_dynamic_posts p where id=p_id and attempt=p_attempt for update;
  if not found then raise exception '任务不匹配'; end if;
  if j.state=p_action and j.url is not distinct from p_data then return '{}'::jsonb; end if;
  if j.state in ('published','blocked') or j.url is not null then raise exception '已确认的回执不能覆盖'; end if;
  update public.st_dynamic_posts set state=p_action,url=p_data,updated_at=now() where id=p_id and attempt=p_attempt and state in ('processing','unknown');
  if not found then raise exception '任务不匹配';end if;
 else raise exception '未知操作';end if;
 return '{}'::jsonb;
end $$;

do $guard$
begin
 if exists(
  select from (values
   ('public.st_draft_worker(text,text,uuid,uuid)'::regprocedure::oid,'4f01f8587732fbe324c49eb1564dbcc3663182ca434597004bd73f3b56fb8c71'),
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'e4815b4f90a94470975b40c02330a54ea411e20297524d07c3c3362c6df97772'),
   ('public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'c83a9a987cdc2b384cb6b748b675fe30c8aef7a9ca2ea6f979da101121569201'),
   ('public.st_draft_worker_custom(text,text,uuid,uuid)'::regprocedure::oid,'df9d07d6ba9e22652a0485ec7fa66c5dfe7cbeb97bce53a7430fb1566795c912')
  ) expected(fn,body_sha) left join pg_proc p on p.oid=expected.fn
  where p.oid is null or encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
   or p.prorettype<>'jsonb'::regtype or p.provolatile<>'v' or p.prokind<>'f'
   or not has_function_privilege('anon',p.oid,'execute')
   or not has_function_privilege('authenticated',p.oid,'execute')
   or has_function_privilege('service_role',p.oid,'execute')
   or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             where a.grantee=0 and a.privilege_type='EXECUTE')
 ) then raise exception '074 OA definition or ACL drift'; end if;
end
$guard$;
insert into public.st_schema_migrations(version) values('074_oa_empty_claim') on conflict do nothing;
commit;
