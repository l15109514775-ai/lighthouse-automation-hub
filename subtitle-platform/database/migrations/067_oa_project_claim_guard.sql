begin;
set local lock_timeout='3s';
do $guard$
begin
 if not exists (
     select 1 from pg_proc
     where oid='public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure
       and encode(sha256(convert_to(replace(prosrc,chr(13),''),'UTF8')),'hex')='14f76a31f046d5957ecfefd5ce3a7574c312b92e6ebd12099c9285578a6c5f7f'
       and prosecdef and proconfig @> array['search_path=pg_catalog']
 ) then raise exception 'st_submission_worker implementation changed'; end if;
end
$guard$;
create or replace function public.st_submission_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare pic bytea; r public.st_draft_reviews; begin
 if p_attempt is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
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
   where v.state='approved' and v.approved_by=d.member_id and m.state='active' and d.state='saved'
   and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived')
   and p.deleted_at is null and p.state='active'
   and exists(select 1 from public.st_claims c where c.member_id=d.member_id and c.task_id=d.task_id and c.released_at is null)
   order by v.approved_at limit 1 for update of v, p, t skip locked;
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
do $guard$
begin
 if not exists (
     select 1 from pg_proc
     where oid='public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure
       and encode(sha256(convert_to(replace(prosrc,chr(13),''),'UTF8')),'hex')='f6327484e047714bdfca45a692bdd434185bf173387af52c0857113efa991f97'
       and prosecdef and proconfig @> array['search_path=pg_catalog']
 ) then raise exception 'st_submission_worker implementation changed'; end if;
end
$guard$;
insert into public.st_schema_migrations(version) values ('067_oa_project_claim_guard') on conflict do nothing;
commit;
