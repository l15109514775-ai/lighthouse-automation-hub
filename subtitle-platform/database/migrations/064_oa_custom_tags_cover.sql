begin;
create table public.st_draft_extras(
 id uuid primary key references public.st_project_drafts on delete cascade,
 tags text[], cover bytea
);
alter table public.st_draft_extras enable row level security;
revoke all on public.st_draft_extras from public,anon,authenticated,service_role;
create function public.st_draft_begin_custom(p_task uuid,p_title text,p_description text,p_source text,p_name text,p_size bigint,p_hash text,p_tags text[],p_cover text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare v jsonb; pic bytea; begin
 if p_tags is not null and (cardinality(p_tags) not between 1 and 10 or array_ndims(p_tags)<>1 or exists(select from unnest(p_tags) t where t is null or length(t) not between 1 and 20 or btrim(t)<>t or t ~ '[[:cntrl:],，、]') or (select count(distinct t) from unnest(p_tags)t)<>cardinality(p_tags)) then raise exception '标签无效或重复'; end if;
 if p_cover is not null then
  if length(p_cover)>2800000 then raise exception '封面过大'; end if;
  pic=decode(p_cover,'base64');
  if octet_length(pic) not between 4 and 2097152 or substring(pic from 1 for 3)<>decode('ffd8ff','hex') or substring(pic from length(pic)-1)<>decode('ffd9','hex') then raise exception '封面格式无效'; end if;
 end if;
 v=public.st_draft_begin(p_task,p_title,p_description,p_source,p_name,p_size,p_hash);
 insert into public.st_draft_extras values((v->>'id')::uuid,p_tags,pic);
 return v;
end $$;
create function public.st_draft_worker_custom(p_key text,p_action text,p_attempt uuid,p_id uuid) returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare v jsonb; extra public.st_draft_extras; begin
 v=public.st_draft_worker(p_key,p_action,p_attempt,p_id);
 if p_action='claim' and v ? 'id' then
  select * into extra from public.st_draft_extras where id=(v->>'id')::uuid;
  v=v||jsonb_build_object('tags',extra.tags,'cover',encode(extra.cover,'base64'),'cover_hash',encode(sha256(extra.cover),'hex'));
 end if;
 return v;
end $$;
revoke all on function public.st_draft_begin_custom(uuid,text,text,text,text,bigint,text,text[],text),public.st_draft_worker_custom(text,text,uuid,uuid) from public,anon,authenticated,service_role;
grant execute on function public.st_draft_begin_custom(uuid,text,text,text,text,bigint,text,text[],text) to authenticated;
grant execute on function public.st_draft_worker_custom(text,text,uuid,uuid) to anon,authenticated;
insert into public.st_schema_migrations(version) values('064_oa_custom_tags_cover');
commit;
