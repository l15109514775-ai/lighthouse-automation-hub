-- Pause the cleanup caller before reverting to 060. It has known PL/pgSQL conflicts.
-- This transaction never invokes a sweep or modifies a business record.
begin;
set local lock_timeout='3s';
set local statement_timeout='15s';
set local search_path=pg_catalog;

do $guard$
declare
 fn pg_proc;
 source_sha text;
begin
 if not pg_try_advisory_xact_lock(hashtextextended('subtitle.retention.sweep',0)) then
  raise exception 'Subtitle retention busy' using errcode='55P03';
 end if;
 if not exists(select from public.st_schema_migrations where version='060_subtitle_retention_sweep')
    or not exists(select from public.st_schema_migrations where version='070_subtitle_retention_guard') then
  raise exception 'Missing subtitle retention prerequisite';
 end if;
 select * into strict fn from pg_proc where oid='public.st_subtitle_retention_sweep(integer)'::regprocedure;
 source_sha:=encode(sha256(convert_to(replace(fn.prosrc,chr(13),''),'UTF8')),'hex');
 if source_sha not in ('d209bfadb56368a7f478397452fc4f0eff1257bdb52351d7218fa69a486639da',
                       '6b4842f2fac852aa7a9c0e2a9e4c2fb911e73ee850e5dc20220cefd726f9320c')
    or (source_sha='6b4842f2fac852aa7a9c0e2a9e4c2fb911e73ee850e5dc20220cefd726f9320c'
        and not exists(select from public.st_schema_migrations where version='070r_subtitle_retention_guard_rollback'))
    or not fn.prosecdef or fn.proconfig is distinct from array['search_path=pg_catalog']
    or has_function_privilege('anon',fn.oid,'execute')
    or has_function_privilege('authenticated',fn.oid,'execute')
    or has_function_privilege('service_role',fn.oid,'execute')
    or exists(select from aclexplode(coalesce(fn.proacl,acldefault('f',fn.proowner))) a
              where a.grantee=0 and a.privilege_type='EXECUTE')
 then raise exception 'Subtitle retention function or ACL drift'; end if;
 if not exists(select from pg_proc p
  where p.oid='public.st_subtitle_retention_worker(text,text,integer)'::regprocedure
   and encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')=
       '53319586775fc71c9e8800c245a72412403aeb9af85725ecefde10639b2e5b5b'
   and p.prosecdef and p.proconfig=array['search_path=pg_catalog']
   and has_function_privilege('anon',p.oid,'execute')
   and has_function_privilege('authenticated',p.oid,'execute')
   and not has_function_privilege('service_role',p.oid,'execute')
   and not exists(select from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                  where a.grantee=0 and a.privilege_type='EXECUTE'))
 then raise exception 'Subtitle retention caller or ACL drift'; end if;
 perform set_config('subtitle.retention_identity',
  jsonb_build_array(fn.oid,fn.proowner,fn.proacl,fn.prosecdef,fn.proconfig)::text,true);
end
$guard$;

create or replace function public.st_subtitle_retention_sweep(p_days integer default 30)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare
  cutoff timestamptz;
  r record;
  j record;
  request_count integer:=0;
  job_count integer:=0;
  policy_count integer:=0;
begin
  if p_days is null or p_days not between 1 and 365 then
    raise exception '保留天数无效';
  end if;
  cutoff:=now()-make_interval(days=>p_days);

  delete from public.st_subtitle_auto_policy
   where deleted_at is not null and deleted_at<=cutoff;
  get diagnostics policy_count=row_count;

  perform set_config('subtitle.allow_request_purge','on',true);
  for r in select id,job_id from public.st_subtitle_requests
           where deleted_at is not null and deleted_at<=cutoff loop
    if r.job_id is not null and exists(
      select 1 from public.st_cloud_jobs j where j.id=r.job_id and j.deleted_at is null
    ) then
      continue;
    end if;
    delete from public.st_subtitle_notifications where request_id=r.id;
    delete from public.st_subtitle_auto_runs where request_id=r.id;
    delete from public.st_source_retention where source_kind='request' and source_id=r.id;
    delete from public.st_subtitle_requests where id=r.id;
    request_count:=request_count+1;
  end loop;
  perform set_config('subtitle.allow_request_purge','off',true);

  for j in select id from public.st_cloud_jobs
           where deleted_at is not null and deleted_at<=cutoff loop
    if exists(select 1 from public.st_subtitle_requests r where r.job_id=j.id and r.deleted_at is null) then
      continue;
    end if;
    delete from public.st_subtitle_auto_runs where job_id=j.id;
    delete from public.st_source_retention where source_kind='job' and source_id=j.id;
    delete from public.st_cloud_jobs where id=j.id;
    job_count:=job_count+1;
  end loop;

  insert into public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
  values('system:retention',session_user,'st_subtitle_retention','bulk','DELETE',
    jsonb_build_object('days',p_days,'requests',request_count,'jobs',job_count,'policies',policy_count));
  return jsonb_build_object('days',p_days,'requests',request_count,'jobs',job_count,'policies',policy_count);
end; $$;

do $verify$
declare fn pg_proc;
begin
 select * into strict fn from pg_proc where oid='public.st_subtitle_retention_sweep(integer)'::regprocedure;
 if encode(sha256(convert_to(replace(fn.prosrc,chr(13),''),'UTF8')),'hex')<>
    '6b4842f2fac852aa7a9c0e2a9e4c2fb911e73ee850e5dc20220cefd726f9320c'
    or jsonb_build_array(fn.oid,fn.proowner,fn.proacl,fn.prosecdef,fn.proconfig)::text
       is distinct from current_setting('subtitle.retention_identity')
 then raise exception 'Subtitle retention verification failed'; end if;
end
$verify$;

insert into public.st_schema_migrations(version,applied_at)
 values ('070r_subtitle_retention_guard_rollback',clock_timestamp()) on conflict do nothing;
commit;
