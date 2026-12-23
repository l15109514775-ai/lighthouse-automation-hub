-- Pause the single OA consumer and resolve open intents before switching.
-- A revocation permanently closes the final check on that attempt. It must
-- never invalidate a real result, change an approval, or cause another click.
begin;
set local lock_timeout='3s';
set local statement_timeout='15s';
set local search_path=pg_catalog;
select pg_advisory_xact_lock(hashtextextended('lighthouse:082_oa_revoked_attempts',0));
lock table public.st_members,public.st_projects,public.st_draft_allow,public.st_dynamic_allow,public.st_project_blocks,
 public.st_project_drafts,public.st_draft_reviews,public.st_dynamic_posts in share row exclusive mode;
do $idle$
begin
 if not exists(select from public.st_schema_migrations where version='081_oa_submission_receipts')
    or exists(select from public.st_project_drafts where state='processing')
    or exists(select from public.st_draft_reviews where state='publishing')
    or exists(select from public.st_dynamic_posts where state='processing')
 then raise exception '082 prerequisites or in-flight jobs'; end if;
end
$idle$;
do $guard$
begin
 if exists(
  select from (values
   ('public.st_draft_worker(text,text,uuid,uuid)'::regprocedure::oid,'4f01f8587732fbe324c49eb1564dbcc3663182ca434597004bd73f3b56fb8c71'),
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'c29dd03f5f5ee3011879c273cbb5930d6d52cecc47bd0be3dbc0c6ee4e6f015c'),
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
             where a.grantee not in (p.proowner,'anon'::regrole,'authenticated'::regrole))
 ) then raise exception '082 OA definition or ACL drift'; end if;
end
$guard$;
do $fresh$
begin
 if to_regclass('public.st_oa_revoked_attempts') is not null then
  if not exists(select from public.st_schema_migrations where version='082r_oa_revoked_attempts_rollback')
  then raise exception '082 unexpected revocation store'; end if;
  lock table public.st_oa_revoked_attempts in share row exclusive mode;
 else
  create table public.st_oa_revoked_attempts(
   attempt uuid primary key,
   lane text not null check(lane in ('review','dynamic')),
   job_id uuid not null,
   revoked_at timestamptz not null
  );
  alter table public.st_oa_revoked_attempts enable row level security;
  revoke all on public.st_oa_revoked_attempts from public,anon,authenticated,service_role;
 end if;
end
$fresh$;
do $store$
declare t pg_class;
begin
 select * into strict t from pg_class where oid='public.st_oa_revoked_attempts'::regclass;
 if t.relkind<>'r' or t.relpersistence<>'p' or not t.relrowsecurity or t.relforcerowsecurity
   or t.relowner<>current_user::regrole::oid
   or t.relowner<>(select relowner from pg_class where oid='public.st_oa_empty_claims'::regclass)
   or exists(select from aclexplode(coalesce(t.relacl,acldefault('r',t.relowner))) acl where acl.grantee<>t.relowner)
   or exists(select from pg_trigger where tgrelid=t.oid and not tgisinternal)
   or exists(select from pg_policy where polrelid=t.oid)
   or exists(select from pg_rewrite where ev_class=t.oid)
   or not exists(select from pg_constraint where conrelid=t.oid and contype='p' and conkey=array[1]::smallint[])
   or (select array_agg(attname||':'||atttypid::regtype::text order by attnum)
       from pg_attribute where attrelid=t.oid and attnum>0 and not attisdropped)
      is distinct from array['attempt:uuid','lane:text','job_id:uuid','revoked_at:timestamp with time zone']
   or exists(select from pg_attribute where attrelid=t.oid and attnum>0 and not attisdropped
      and (not attnotnull or atthasdef or attacl is not null))
 then raise exception '082 unsafe revocation store'; end if;
end
$store$;

-- The existing permission/state routines lock the same member/project as
-- claim. An aborted permission change also rolls back the revocation record.
-- Use their privileges, without granting a separate callable RPC.
create function public.st_oa_note_revocation_082() returns trigger
language plpgsql security invoker set search_path=pg_catalog as $$
declare affected uuid; scope uuid; review_lane boolean:=true; dynamic_lane boolean:=true;
begin
 case tg_relid
 when 'public.st_draft_allow'::regclass then
  affected:=old.member_id; dynamic_lane:=false;
 when 'public.st_dynamic_allow'::regclass then
  affected:=old.member_id; review_lane:=false;
 when 'public.st_members'::regclass then
  if old.state<>'active' or new.state='active' then return null; end if;
  affected:=old.id;
 when 'public.st_project_blocks'::regclass then
  affected:=new.member_id; scope:=new.project_id; dynamic_lane:=false;
 when 'public.st_projects'::regclass then
  if not (old.state='active' and old.deleted_at is null) or (new.state='active' and new.deleted_at is null)
  then return null; end if;
  scope:=old.id; dynamic_lane:=false;
 else raise exception '082 unexpected trigger source';
 end case;
 if review_lane then
  insert into public.st_oa_revoked_attempts(attempt,lane,job_id,revoked_at)
  select v.attempt,'review',v.id,clock_timestamp()
   from public.st_draft_reviews v
   join public.st_project_drafts d on d.id=v.id
   join public.st_tasks t on t.id=d.task_id
   where v.state='publishing' and v.attempt is not null and (affected is null or d.member_id=affected)
     and (scope is null or t.project_id=scope)
  on conflict(attempt) do nothing;
 end if;
 if dynamic_lane then
  insert into public.st_oa_revoked_attempts(attempt,lane,job_id,revoked_at)
  select p.attempt,'dynamic',p.id,clock_timestamp() from public.st_dynamic_posts p
   where p.state='processing' and p.attempt is not null and p.member_id=affected
  on conflict(attempt) do nothing;
 end if;
 return null;
end $$;
revoke all on function public.st_oa_note_revocation_082() from public,anon,authenticated,service_role;
create trigger st_oa_revoked_082 after delete on public.st_draft_allow
 for each row execute function public.st_oa_note_revocation_082();
create trigger st_oa_revoked_082 after delete on public.st_dynamic_allow
 for each row execute function public.st_oa_note_revocation_082();
create trigger st_oa_revoked_082 after update of state on public.st_members
 for each row execute function public.st_oa_note_revocation_082();
create trigger st_oa_revoked_082 after insert or update on public.st_project_blocks
 for each row execute function public.st_oa_note_revocation_082();
create trigger st_oa_revoked_082 after update of state,deleted_at on public.st_projects
 for each row execute function public.st_oa_note_revocation_082();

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
   and not exists(select from public.st_oa_revoked_attempts where attempt=p_attempt)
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
   and not exists(select from public.st_oa_revoked_attempts where attempt=p_attempt)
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
   ('public.st_submission_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'d591ebf9a50f2fbaa0780785a2d30415280a825f799816b99dec3935ac026bcb'),
   ('public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure::oid,'2c0317da1187a6dd5a9302669011f53887e5bd64e1a8645ed1ff308bb083876c'),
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
             where a.grantee not in (p.proowner,'anon'::regrole,'authenticated'::regrole))
 ) then raise exception '082 OA definition or ACL drift'; end if;
end
$guard$;
do $installed$
declare f pg_proc;
begin
 select * into strict f from pg_proc where oid='public.st_oa_note_revocation_082()'::regprocedure;
 if f.prosecdef or f.proconfig is distinct from array['search_path=pg_catalog']
   or f.proowner<>current_user::regrole::oid
   or encode(sha256(convert_to(replace(f.prosrc,chr(13),''),'UTF8')),'hex')<>'102e5fc2e2c14d7ff2cfa023014074540478303e00df19e19357f29c421d9ce2'
   or exists(select from aclexplode(coalesce(f.proacl,acldefault('f',f.proowner))) acl where acl.grantee<>f.proowner)
   or exists(
    select from (values ('public.st_draft_allow'::regclass,9),('public.st_dynamic_allow'::regclass,9),
      ('public.st_members'::regclass,17),('public.st_project_blocks'::regclass,21),('public.st_projects'::regclass,17)
    ) e(rel,kind) left join pg_trigger t on t.tgrelid=e.rel and t.tgname='st_oa_revoked_082'
    where t.oid is null or t.tgtype<>e.kind or t.tgfoid<>f.oid or t.tgenabled<>'O' or t.tgqual is not null
   ) then raise exception '082 trigger drift'; end if;
end
$installed$;
insert into public.st_schema_migrations(version) values('082_oa_revoked_attempts') on conflict do nothing;
commit;
