begin;
create table public.st_dynamic_allow(member_id uuid primary key references public.st_members);
alter table public.st_dynamic_allow enable row level security;
revoke all on public.st_dynamic_allow from public,anon,authenticated,service_role;
insert into public.st_dynamic_allow select member_id from public.st_draft_allow;

create function public.st_publication_permissions() returns jsonb
language plpgsql stable security definer set search_path=pg_catalog as $$
begin
 if not public.st_owner() then raise insufficient_privilege; end if;
 return (select coalesce(jsonb_agg(jsonb_build_object('id',m.id,'name',m.display_name,
  'publish',p.member_id is not null,'dynamic',d.member_id is not null) order by m.display_name,m.id),'[]'::jsonb)
  from public.st_members m left join public.st_draft_allow p on p.member_id=m.id
  left join public.st_dynamic_allow d on d.member_id=m.id
  where m.state='active' and exists(select from public.st_member_roles r where r.member_id=m.id and r.role_code<>'bot'));
end $$;
create function public.st_publication_permission_set(p_member uuid,p_kind text,p_enabled boolean) returns void
language plpgsql security definer set search_path=pg_catalog as $$
begin
 if not public.st_owner() then raise insufficient_privilege; end if;
 if p_enabled is null or not exists(select from public.st_members m join public.st_member_roles r on r.member_id=m.id
  where m.id=p_member and m.state='active' and r.role_code<>'bot') then raise exception '无效成员或权限值'; end if;
 case p_kind
 when 'publish' then
  if p_enabled then insert into public.st_draft_allow values(p_member) on conflict do nothing;
  else delete from public.st_draft_allow where member_id=p_member; end if;
 when 'dynamic' then
  if p_enabled then insert into public.st_dynamic_allow values(p_member) on conflict do nothing;
  else delete from public.st_dynamic_allow where member_id=p_member; end if;
 else raise exception '未知权限';
 end case;
end $$;
revoke all on function public.st_publication_permissions(),public.st_publication_permission_set(uuid,text,boolean) from public,anon,authenticated,service_role;
grant execute on function public.st_publication_permissions(),public.st_publication_permission_set(uuid,text,boolean) to authenticated;
create or replace function public.st_dynamic_view() returns jsonb language sql stable security definer set search_path=pg_catalog as $$
 select case when exists(select from public.st_dynamic_allow where member_id=public.st_actor()) then
 jsonb_build_object('allowed',true,'posts',coalesce((select jsonb_agg(to_jsonb(p) order by created_at desc) from
 (select id,left(caption,60) as caption,state,url,created_at from public.st_dynamic_posts where member_id=public.st_actor() order by created_at desc limit 15)p),'[]'::jsonb))
 else '{"allowed":false}'::jsonb end
$$;
create or replace function public.st_dynamic_send(p_id uuid,p_caption text,p_images jsonb) returns void language plpgsql security definer set search_path=pg_catalog as $$
declare a uuid:=public.st_actor(); img jsonb; b bytea; begin
 if not exists(select from public.st_dynamic_allow where member_id=a) then raise exception '无发布权限';end if;
 if p_id is null or p_caption is null or length(btrim(p_caption)) not between 1 and 2000 or p_images is null or jsonb_typeof(p_images)<>'array' or jsonb_array_length(p_images)>9 or octet_length(p_images::text)>4194304 then raise exception '正文或图片超出限制';end if;
 for img in select value from jsonb_array_elements(p_images) loop
  if jsonb_typeof(img)<>'string' then raise exception '图片格式无效';end if;
  b=decode(img#>>'{}','base64');
  if length(b)<4 or substring(b from 1 for 3)<>decode('ffd8ff','hex') or substring(b from length(b)-1)<>decode('ffd9','hex') then raise exception '图片格式无效';end if;
 end loop;
 insert into public.st_dynamic_posts(id,member_id,caption,images) values(p_id,a,p_caption,p_images) on conflict(id) do nothing;
 if not exists(select from public.st_dynamic_posts where id=p_id and member_id=a and caption=p_caption and images=p_images) then raise exception '提交编号冲突';end if;
end $$;
create or replace function public.st_dynamic_worker(p_key text,p_action text,p_attempt uuid,p_id uuid,p_data text) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare j public.st_dynamic_posts;begin
 if p_attempt is null or not exists(select from public.st_draft_worker_auth where hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')) then raise exception '拒绝访问';end if;
 if p_action='claim' then
  update public.st_dynamic_posts set state='unknown',updated_at=now() where state='processing' and updated_at<now()-interval '15 minutes';
  select p.* into j from public.st_dynamic_posts p join public.st_dynamic_allow a on a.member_id=p.member_id join public.st_members m on m.id=a.member_id where p.state='queued' and m.state='active' order by p.created_at limit 1 for update of p skip locked;
  if not found then return '{}'::jsonb;end if;
  update public.st_dynamic_posts set state='processing',attempt=p_attempt,updated_at=now() where id=j.id;
  return jsonb_build_object('id',j.id,'caption',j.caption,'images',j.images);
 elsif p_action in ('published','blocked','unknown') then
  if p_action='published' and (p_data is null or p_data !~ '^https://t[.]bilibili[.]com/[1-9][0-9]{0,24}$') then raise exception '回执无效';end if;
  update public.st_dynamic_posts set state=p_action,url=p_data,updated_at=now() where id=p_id and attempt=p_attempt and state in ('processing','unknown',p_action);
  if not found then raise exception '任务不匹配';end if;
 else raise exception '未知操作';end if;
 return '{}'::jsonb;
end $$;
insert into public.st_schema_migrations(version) values('066_oa_allowlists');
commit;
