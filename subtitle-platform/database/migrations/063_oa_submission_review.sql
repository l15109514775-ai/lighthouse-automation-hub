begin;
create table public.st_draft_reviews (
 id uuid primary key references public.st_project_drafts,
 jpeg bytea not null check(octet_length(jpeg) between 1000 and 2000000),
 revision text not null, state text not null default 'review'
 check(state in ('review','approved','publishing','submitted','unknown','blocked')),
 approved_by uuid references public.st_members, approved_at timestamptz, attempt uuid,
 updated_at timestamptz not null default now()
);
alter table public.st_draft_reviews enable row level security;
revoke all on public.st_draft_reviews from public,anon,authenticated,service_role;

create function public.st_submission_review(p_id uuid,p_approve text default null) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare d public.st_project_drafts; r public.st_draft_reviews; begin
 select * into strict d from public.st_project_drafts where id=p_id;
 if not public.st_draft_access(d.task_id) or d.member_id is distinct from public.st_actor() then raise exception '无权访问'; end if;
 select * into r from public.st_draft_reviews where id=p_id for update;
 if not found then return '{}'::jsonb; end if;
 if p_approve is not null then
  if p_approve<>r.revision or r.state<>'review' or d.state<>'saved' or
   not exists(select 1 from public.st_claims where task_id=d.task_id and member_id=d.member_id and released_at is null) or
   not exists(select 1 from public.st_tasks where id=d.task_id and state not in ('approved','archived') and deleted_at is null)
   then raise exception '稿件或权限已变化，请刷新'; end if;
  update public.st_draft_reviews set state='approved',approved_by=d.member_id,approved_at=now(),updated_at=now() where id=p_id;
  return '{"state":"approved"}'::jsonb;
 end if;
 return jsonb_build_object('state',r.state,'revision',r.revision,'image',replace(encode(r.jpeg,'base64'),chr(10),''));
end $$;

create function public.st_submission_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text)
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
   where v.state='approved' and v.approved_by=d.member_id and m.state='active' and d.state='saved'
   and t.deleted_at is null and t.state not in ('approved','archived')
   and exists(select 1 from public.st_claims c where c.member_id=d.member_id and c.task_id=d.task_id and c.released_at is null)
   order by v.approved_at limit 1 for update of v skip locked;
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
revoke all on function public.st_submission_review(uuid,text),public.st_submission_worker(text,text,uuid,uuid,text) from public,anon,authenticated,service_role;
grant execute on function public.st_submission_review(uuid,text) to authenticated;
grant execute on function public.st_submission_worker(text,text,uuid,uuid,text) to anon,authenticated;
commit;
