begin;
create table public.st_draft_allow(member_id uuid primary key references public.st_members);
create table public.st_project_drafts(
 id uuid primary key references public.st_uploads, task_id uuid not null references public.st_tasks,
 member_id uuid not null references public.st_members, title text not null, description text not null, source_url text not null,
 state text not null default 'uploading' check(state in ('uploading','queued','processing','saved','needs_check')),
 read_links jsonb, attempt uuid, updated_at timestamptz not null default now());
create table public.st_draft_worker_auth(hash text primary key);
alter table public.st_project_drafts enable row level security;
alter table public.st_draft_allow enable row level security;
alter table public.st_draft_worker_auth enable row level security;
revoke all on public.st_draft_allow,public.st_project_drafts,public.st_draft_worker_auth from public,anon,authenticated,service_role;
create trigger st_audit after insert or update on public.st_project_drafts for each row execute function public.st_audit_change();
create function public.st_draft_access(p_task uuid) returns boolean language sql stable security definer set search_path=pg_catalog as $$
 select exists(select 1 from public.st_draft_allow w join public.st_members m on m.id=w.member_id
 join public.st_tasks t on t.id=p_task where w.member_id=public.st_actor() and m.state='active' and
 t.kind='publish' and t.deleted_at is null and public.st_project_access(t.project_id))
$$;
create function public.st_draft_view(p_task uuid) returns jsonb language sql stable security definer set search_path=pg_catalog as $$
 select case when public.st_draft_access(p_task) then jsonb_build_object('allowed',true,'items',coalesce((select jsonb_agg(jsonb_build_object('id',id,'title',title,'state',state,'updated_at',updated_at) order by updated_at desc) from public.st_project_drafts where task_id=p_task and member_id=public.st_actor()),'[]'::jsonb)) else '{"allowed":false}'::jsonb end
$$;
create function public.st_draft_begin(p_task uuid,p_title text,p_description text,p_source text,p_name text,p_size bigint,p_hash text) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare t public.st_tasks; u public.st_uploads; i uuid:=gen_random_uuid(); a uuid:=public.st_actor(); begin
 select * into strict t from public.st_tasks where id=p_task for update;
 if not public.st_draft_access(p_task) or t.state in ('approved','archived') then raise exception '无权上传或任务已关闭'; end if;
 if p_description is null or length(btrim(p_description)) not between 1 and 2000 or p_source is null or length(p_source)>1024 or p_source !~ '^https://[^[:space:]]+$' or p_title is null or length(btrim(p_title)) not between 1 and 80 or p_name is null or length(p_name)>180 or lower(p_name) not like '%.mp4' or p_name ~ '[/\\[:cntrl:]]' or p_size is null or p_size not between 1 and 1073741824 or p_hash is null or p_hash !~ '^[0-9a-f]{64}$' then raise exception '视频或标题无效'; end if;
 if not exists(select 1 from public.st_claims where task_id=p_task and member_id=a and released_at is null) then raise exception '请先认领此发布任务'; end if;
 if exists(select 1 from public.st_project_drafts d join public.st_uploads u2 on u2.id=d.id where d.task_id=p_task and u2.sha256=p_hash and (d.state<>'uploading' or u2.expires_at>now())) then raise exception '此视频已登记，请检查现有记录'; end if;
 insert into public.st_uploads(id,task_id,project_id,member_id,file_name,object_path,mime_type,byte_size,sha256,chunk_size)
 values(i,t.id,t.project_id,a,p_name,t.project_id||'/'||t.id||'/'||i||'.mp4','video/mp4',p_size,p_hash,4194304) returning * into u;
 insert into public.st_project_drafts(id,task_id,member_id,title,description,source_url) values(i,t.id,a,btrim(p_title),btrim(p_description),btrim(p_source));
 return jsonb_build_object('id',i,'path',u.object_path,'chunk_size',u.chunk_size);
end $$;
create function public.st_draft_queue(p_id uuid,p_links jsonb) returns text language plpgsql security definer set search_path=pg_catalog as $$
declare d public.st_project_drafts; u public.st_uploads; begin
 select * into strict d from public.st_project_drafts where id=p_id for update;
 if not public.st_draft_access(d.task_id) or d.member_id<>public.st_actor() then raise exception '无权操作'; end if;
 if d.state<>'uploading' then return d.state; end if;
 select * into strict u from public.st_uploads where id=p_id;
 if p_links is null or jsonb_typeof(p_links)<>'array' or jsonb_array_length(p_links)<>(u.byte_size+4194303)/4194304 or octet_length(p_links::text)>1048576 then raise exception '分块不完整'; end if;
 perform public.st_upload_finish(p_id,'字幕组成品，准备保存 B 站草稿');
 update public.st_project_drafts set read_links=p_links,state='queued',updated_at=now() where id=p_id;
 return 'queued';
end $$;
create function public.st_draft_worker(p_key text,p_action text,p_attempt uuid,p_id uuid default null) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare d public.st_project_drafts; u public.st_uploads; begin
 if p_attempt is null or p_key is null or not exists(select 1 from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问'; end if;
 if p_action='claim' then
 select q.* into d from public.st_project_drafts q join public.st_tasks t on t.id=q.task_id
 join public.st_projects p on p.id=t.project_id join public.st_draft_allow w on w.member_id=q.member_id join public.st_members m on m.id=w.member_id
 where q.state='queued' and t.kind='publish' and t.deleted_at is null and t.state not in ('approved','archived') and p.deleted_at is null and p.state='active' and m.state='active'
 order by q.updated_at limit 1 for update of q skip locked;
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
revoke all on function public.st_draft_access(uuid),public.st_draft_view(uuid),public.st_draft_begin(uuid,text,text,text,text,bigint,text),public.st_draft_queue(uuid,jsonb),public.st_draft_worker(text,text,uuid,uuid) from public,anon,authenticated,service_role;
grant execute on function public.st_draft_view(uuid),public.st_draft_begin(uuid,text,text,text,text,bigint,text),public.st_draft_queue(uuid,jsonb) to authenticated;
grant execute on function public.st_draft_worker(text,text,uuid,uuid) to anon,authenticated;
insert into public.st_schema_migrations(version) values('061_project_drafts');
commit;
