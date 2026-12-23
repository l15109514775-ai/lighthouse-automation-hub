-- The first activation timestamp is immutable. Preserve pre-existing soft deletions.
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
 if not exists(select from public.st_schema_migrations where version='060_subtitle_retention_sweep') then
  raise exception 'Missing subtitle retention prerequisite';
 end if;
 select * into strict fn from pg_proc where oid='public.st_subtitle_retention_sweep(integer)'::regprocedure;
 source_sha:=encode(sha256(convert_to(replace(fn.prosrc,chr(13),''),'UTF8')),'hex');
 if source_sha not in ('6b4842f2fac852aa7a9c0e2a9e4c2fb911e73ee850e5dc20220cefd726f9320c',
                       'd209bfadb56368a7f478397452fc4f0eff1257bdb52351d7218fa69a486639da')
    or (source_sha='d209bfadb56368a7f478397452fc4f0eff1257bdb52351d7218fa69a486639da'
        and not exists(select from public.st_schema_migrations where version='070_subtitle_retention_guard'))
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
 activated timestamptz;
 candidate record;
 request_count integer:=0;
 job_count integer:=0;
 policy_count integer:=0;
 previous_flag text:=current_setting('subtitle.allow_request_purge',true);
begin
 if p_days is null or p_days not between 30 and 365 then
  raise exception '保留期不得少于 30 天';
 end if;
 if not pg_try_advisory_xact_lock(hashtextextended('subtitle.retention.sweep',0)) then
  raise exception 'Subtitle retention busy' using errcode='55P03';
 end if;
 select applied_at into strict activated from public.st_schema_migrations
  where version='070_subtitle_retention_guard';
 cutoff:=now()-make_interval(days=>p_days);

 -- Preserve items already in the recycle bin at rollout, including enabled
 -- policies. Never infer permission to purge old entries from a software update.
 delete from public.st_subtitle_auto_policy
  where deleted_at>activated and deleted_at<=cutoff and not enabled;
 get diagnostics policy_count=row_count;

 -- Process a linked pair together. Recheck under row locks in the same order
 -- as st_subtitle_request_set_deleted, and leave locked pairs for a later sweep.
 for candidate in
  select req.id as req_id,req.job_id as job_id from public.st_subtitle_requests req
   where req.deleted_at>activated and req.deleted_at<=cutoff
  union all
  select null::uuid,job.id from public.st_cloud_jobs job
   where job.deleted_at>activated and job.deleted_at<=cutoff
    and not exists(select from public.st_subtitle_requests linked where linked.job_id=job.id)
  order by 1,2
 loop
  if candidate.req_id is not null then
   perform 1 from public.st_subtitle_requests req
    where req.id=candidate.req_id and req.job_id is not distinct from candidate.job_id
      and req.deleted_at>activated and req.deleted_at<=cutoff
      and (req.state='withdrawn' or (req.state='approved' and req.job_id is not null))
    for update skip locked;
   if not found then continue; end if;
  end if;
  if candidate.job_id is not null then
   perform 1 from public.st_cloud_jobs job where job.id=candidate.job_id
    and job.deleted_at>activated and job.deleted_at<=cutoff
    and job.state in ('succeeded','failed','cancelled')
    and (job.lease_until<=now() or (job.lease_id is null and job.lease_until is null))
    and not exists(select from public.st_purge_jobs op where op.state<>'completed'
      and ((op.kind='project' and op.target_id=job.project_id)
        or (op.kind='task' and op.target_id=job.task_id)))
    for update skip locked;
   if not found then continue; end if;
   -- A launch or an immutable request reservation still references the job.
   if exists(select from public.st_cloud_launches where job_id=candidate.job_id)
    or exists(select from public.st_cloud_request_reservations where job_id=candidate.job_id)
    or exists(select from public.st_subtitle_requests linked
              where linked.job_id=candidate.job_id and linked.id is distinct from candidate.req_id)
   then continue; end if;
  end if;

  -- The separate object cleanup must have acknowledged both source records.
  -- A missing receipt is never interpreted as an empty bucket.
  if candidate.req_id is not null then
   perform 1 from public.st_source_retention src
    where src.source_kind='request' and src.source_id=candidate.req_id
      and src.cleaned_at is not null and src.delete_after<=now()
      and not exists(select from public.st_purge_jobs op
                     where op.kind='source' and op.target_id=src.id and op.state<>'completed')
    for update skip locked;
   if not found then continue; end if;
  end if;
  if candidate.job_id is not null then
   perform 1 from public.st_source_retention src
    where src.source_kind='job' and src.source_id=candidate.job_id
      and src.cleaned_at is not null and src.delete_after<=now()
      and not exists(select from public.st_purge_jobs op
                     where op.kind='source' and op.target_id=src.id and op.state<>'completed')
    for update skip locked;
   if not found then continue; end if;
  end if;

  if exists(select from public.st_subtitle_auto_runs run
    where (run.request_id=candidate.req_id or run.job_id=candidate.job_id)
     and (run.request_id is distinct from candidate.req_id or run.job_id is distinct from candidate.job_id))
  then continue; end if;

  if candidate.req_id is not null then
   perform set_config('subtitle.allow_request_purge','on',true);
   delete from public.st_subtitle_notifications where request_id=candidate.req_id;
   perform set_config('subtitle.allow_request_purge',coalesce(previous_flag,'off'),true);
   delete from public.st_subtitle_auto_runs where request_id=candidate.req_id;
   delete from public.st_source_retention where source_kind='request' and source_id=candidate.req_id;
   delete from public.st_subtitle_requests where id=candidate.req_id;
   if not found then raise exception 'Retention request changed'; end if;
   request_count:=request_count+1;
  end if;
  if candidate.job_id is not null then
   delete from public.st_source_retention where source_kind='job' and source_id=candidate.job_id;
   delete from public.st_cloud_jobs where id=candidate.job_id;
   if not found then raise exception 'Retention job changed'; end if;
   job_count:=job_count+1;
  end if;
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
    'd209bfadb56368a7f478397452fc4f0eff1257bdb52351d7218fa69a486639da'
    or jsonb_build_array(fn.oid,fn.proowner,fn.proacl,fn.prosecdef,fn.proconfig)::text
       is distinct from current_setting('subtitle.retention_identity')
 then raise exception 'Subtitle retention verification failed'; end if;
end
$verify$;

insert into public.st_schema_migrations(version,applied_at)
 values ('070_subtitle_retention_guard',clock_timestamp()) on conflict do nothing;
commit;
