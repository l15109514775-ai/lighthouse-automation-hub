-- Workbench: permission changes do not revive pending sends. No data backfill.
begin;
set local lock_timeout='3s';
set local statement_timeout='15s';
set local search_path=pg_catalog;
lock table public.st_dynamic_posts,public.st_project_drafts,public.st_draft_reviews in share row exclusive mode;
do $idle$
begin
 if not exists(select from public.st_schema_migrations where version='068_oa_attempt_lookup')
 or exists(select from public.st_project_drafts where state='processing')
 or exists(select from public.st_draft_reviews where state='publishing')
 or exists(select from public.st_dynamic_posts where state='processing')
 then raise exception 'check workbench version and active submissions'; end if;
end
$idle$;
do $guard$
begin
 if exists(select from (values
   ('public.st_publication_permission_set(uuid,text,boolean)'::regprocedure::oid,'a3fd5430720aa4f1611694eeac54666b3fbd8b64f1ee5fab2e672575dd73b027',false),
   ('public.st_dynamic_send(uuid,text,jsonb)'::regprocedure::oid,'f8d4f6e3e9e49c1571108863d0870edb90a208ea19dd4ef519572003a38cee96',false),
   ('public.st_draft_worker(text,text,uuid,uuid)'::regprocedure::oid,'7377463a5ab0b85a29f156173d1d1ee2b819aec0cc28c1f226add7cc63a3136b',true),
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'4dba6138970c828578d6563a851366ae24d0a9a825d989feafbacf0ccc438434',true),
   ('public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'4daac8d893068c6fb5c3abbbb3d07e25b4b0d7bc9686b802b9c45685402c6e58',true)
 ) expected(fn,body_sha,worker) join pg_proc p on p.oid=expected.fn
 where encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
 or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
 or has_function_privilege('anon',p.oid,'execute') is distinct from expected.worker
 or not has_function_privilege('authenticated',p.oid,'execute')
 or has_function_privilege('service_role',p.oid,'execute')
 or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
           where a.grantee=0 and a.privilege_type='EXECUTE'))
 then raise exception 'publication contract changed'; end if;
end
$guard$;

create or replace function public.st_publication_permission_set(p_member uuid,p_kind text,p_enabled boolean) returns void
language plpgsql security definer set search_path=pg_catalog as $$
begin
 if not public.st_owner() then raise insufficient_privilege; end if;
 if p_enabled is null or not exists(select from public.st_members m join public.st_member_roles r on r.member_id=m.id
  where m.id=p_member and m.state='active' and r.role_code<>'bot') then raise exception '无效成员或权限值'; end if;
 -- Serialize changes with enqueue and claim. A grant never reactivates an old send.
 perform 1 from public.st_members where id=p_member and state='active' for update;
 if not found then raise exception '成员状态已改变'; end if;
 case p_kind
 when 'publish' then
  if p_enabled is distinct from exists(select from public.st_draft_allow where member_id=p_member) then
   update public.st_project_drafts set state='needs_check',updated_at=clock_timestamp()
    where member_id=p_member and state='queued'
      and exists(select from public.st_tasks t join public.st_projects p on p.id=t.project_id
          where t.id=st_project_drafts.task_id and t.deleted_at is null and p.deleted_at is null);
   update public.st_draft_reviews set state='review',approved_by=null,approved_at=null,updated_at=clock_timestamp()
    where approved_by=p_member and state='approved' and attempt is null;
  end if;
  if p_enabled then insert into public.st_draft_allow values(p_member) on conflict do nothing;
  else delete from public.st_draft_allow where member_id=p_member; end if;
 when 'dynamic' then
  if p_enabled is distinct from exists(select from public.st_dynamic_allow where member_id=p_member) then
   update public.st_dynamic_posts set state='blocked',updated_at=clock_timestamp()
    where member_id=p_member and state='queued';
  end if;
  if p_enabled then insert into public.st_dynamic_allow values(p_member) on conflict do nothing;
  else delete from public.st_dynamic_allow where member_id=p_member; end if;
 else raise exception '未知权限';
 end case;
end $$;

create or replace function public.st_dynamic_send(p_id uuid,p_caption text,p_images jsonb) returns void language plpgsql security definer set search_path=pg_catalog as $$
declare a uuid:=public.st_actor(); img jsonb; b bytea; begin
 perform 1 from public.st_members where id=a and state='active' for share;
 if not found or not exists(select from public.st_dynamic_allow where member_id=a) then raise exception '无发布权限';end if;
 if p_id is null or p_caption is null or length(btrim(p_caption)) not between 1 and 2000 or p_images is null or jsonb_typeof(p_images)<>'array' or jsonb_array_length(p_images)>9 or octet_length(p_images::text)>4194304 then raise exception '正文或图片超出限制';end if;
 for img in select value from jsonb_array_elements(p_images) loop
  if jsonb_typeof(img)<>'string' then raise exception '图片格式无效';end if;
  b=decode(img#>>'{}','base64');
  if length(b)<4 or substring(b from 1 for 3)<>decode('ffd8ff','hex') or substring(b from length(b)-1)<>decode('ffd9','hex') then raise exception '图片格式无效';end if;
 end loop;
 insert into public.st_dynamic_posts(id,member_id,caption,images) values(p_id,a,p_caption,p_images) on conflict(id) do nothing;
 if not exists(select from public.st_dynamic_posts where id=p_id and member_id=a and caption=p_caption and images=p_images) then raise exception '提交编号冲突';end if;
end $$;

create or replace function public.st_draft_worker(p_key text,p_action text,p_attempt uuid,p_id uuid default null) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare d public.st_project_drafts; u public.st_uploads; begin
 if p_attempt is null or p_key is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
 -- Recovery probes never claim, clear, requeue or disclose payloads.
 if p_action in ('claim','lookup_attempt') then
  if not pg_try_advisory_xact_lock(hashtextextended('oa-claim:' || p_attempt::text,0)) then
   if p_action='lookup_attempt' then return jsonb_build_object('state','busy'); end if;
   raise exception 'claim attempt busy' using errcode='55P03';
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
 if d.id is null then return '{}'::jsonb; end if;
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
  if not found then return null; end if;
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
  if not found then return '{}'::jsonb;end if;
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
 if exists(select from (values
   ('public.st_publication_permission_set(uuid,text,boolean)'::regprocedure::oid,'be9f06cf2ae9ec1b53daa0b7f41db73da66b5ede8a9f6b3363b6f2696d0e5899',false),
   ('public.st_dynamic_send(uuid,text,jsonb)'::regprocedure::oid,'56d62d928db9a760664796257ed00fc21aa53225dc1425b28a0ff47db4d1ca49',false),
   ('public.st_draft_worker(text,text,uuid,uuid)'::regprocedure::oid,'f835a852b4bc4cd7637e0d6b4f3c3b37b073aa3c54268a0f66bf67b92471c34e',true),
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'eda731f32671c2578eec90fb41945351d57018607c6dbcee979298eb095ef8ff',true),
   ('public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'7ef06dc3816a3d351961f9c4c16826276e3cb18ea5a32a580da16cec90c4bb72',true)
 ) expected(fn,body_sha,worker) join pg_proc p on p.oid=expected.fn
 where encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
 or not p.prosecdef or p.proconfig is distinct from array['search_path=pg_catalog']
 or has_function_privilege('anon',p.oid,'execute') is distinct from expected.worker
 or not has_function_privilege('authenticated',p.oid,'execute')
 or has_function_privilege('service_role',p.oid,'execute')
 or exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
           where a.grantee=0 and a.privilege_type='EXECUTE'))
 then raise exception 'publication contract changed'; end if;
end
$guard$;
insert into public.st_schema_migrations(version) values('071_publication_receipts') on conflict do nothing;
commit;
