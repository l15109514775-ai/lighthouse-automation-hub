-- Pause OA consumption and resolve in-flight attempts before switching worker RPCs.
-- Replace only the review and dynamic workers. No grants, queue or receipt rewrites.
begin;
set local lock_timeout='3s';
set local statement_timeout='15s';
set local search_path=pg_catalog;
select pg_advisory_xact_lock(hashtextextended('lighthouse:079_oa_publish_guard',0));
lock table public.st_project_drafts,public.st_draft_reviews,public.st_dynamic_posts in share row exclusive mode;
do $idle$
begin
 if not exists(select from public.st_schema_migrations where version='074_oa_empty_claim')
    or exists(select from public.st_project_drafts where state='processing')
    or exists(select from public.st_draft_reviews where state='publishing')
    or exists(select from public.st_dynamic_posts where state='processing')
 then raise exception '079 prerequisites or in-flight jobs'; end if;
end
$idle$;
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
   or p.proowner<>(select relowner from pg_class where oid='public.st_oa_empty_claims'::regclass)
   or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
   or p.prorettype<>'jsonb'::regtype or p.provolatile<>'v' or p.prokind<>'f'
   or not has_function_privilege('anon',p.oid,'execute')
   or not has_function_privilege('authenticated',p.oid,'execute')
   or has_function_privilege('service_role',p.oid,'execute')
   or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             where a.grantee=0 and a.privilege_type='EXECUTE')
 ) then raise exception '079 OA definition or ACL drift'; end if;
end
$guard$;

create or replace function public.st_submission_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare pic bytea; r public.st_draft_reviews; begin
 if p_attempt is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
 -- A read-only check for this exact click. Ambiguous attempts authorize nothing.
 if p_action='check_publish' then
  return jsonb_build_object('allowed',exists(
   select from public.st_draft_reviews v join public.st_project_drafts d on d.id=v.id
   join public.st_draft_allow w on w.member_id=v.approved_by join public.st_members m on m.id=w.member_id
   join public.st_tasks t on t.id=d.task_id
   join public.st_projects p on p.id=t.project_id
   join public.st_claims c on c.task_id=t.id and c.member_id=d.member_id and c.released_at is null and c.claimed_at<=v.approved_at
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
 -- A dynamic post has its own allowlist and no project or review revision.
 if p_action='check_publish' then
  return jsonb_build_object('allowed',exists(
   select from public.st_dynamic_posts p
   join public.st_dynamic_allow a on a.member_id=p.member_id join public.st_members m on m.id=a.member_id
   where p.id=p_id and p.attempt=p_attempt and p.state='processing' and p_data is null
   and m.state='active' and p.url is null
   and not exists(select from public.st_oa_empty_claims where attempt=p_attempt)
   and not exists(select from public.st_project_drafts where attempt=p_attempt)
   and not exists(select from public.st_draft_reviews where attempt=p_attempt)
   and not exists(select from public.st_dynamic_posts where attempt=p_attempt and id<>p_id)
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
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'c93a9fcc77bb6cc262595cdbd5fffca02dc8adc715045ad35ee5a7a3f144ef13'),
   ('public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'51d6f221d8e8963aed2ac71b8c68afe0b03192e6d9dced3cd19f8868a5fb0a82'),
   ('public.st_draft_worker_custom(text,text,uuid,uuid)'::regprocedure::oid,'df9d07d6ba9e22652a0485ec7fa66c5dfe7cbeb97bce53a7430fb1566795c912')
  ) expected(fn,body_sha) left join pg_proc p on p.oid=expected.fn
  where p.oid is null or encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   or p.proowner<>(select relowner from pg_class where oid='public.st_oa_empty_claims'::regclass)
   or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
   or p.prorettype<>'jsonb'::regtype or p.provolatile<>'v' or p.prokind<>'f'
   or not has_function_privilege('anon',p.oid,'execute')
   or not has_function_privilege('authenticated',p.oid,'execute')
   or has_function_privilege('service_role',p.oid,'execute')
   or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             where a.grantee=0 and a.privilege_type='EXECUTE')
 ) then raise exception '079 OA definition or ACL drift'; end if;
end
$guard$;
insert into public.st_schema_migrations(version) values('079_oa_publish_guard') on conflict do nothing;
commit;
