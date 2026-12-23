-- Manual read-only continuation of 077. No changes to task or review history.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
SELECT pg_advisory_xact_lock(hashtextextended('lighthouse:080_board_paging',0));
DO $guard$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='077_board_review_visibility')
 OR (SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname='st_board_page')<>0
 OR EXISTS(
  SELECT FROM (VALUES
   ('public.st_board(uuid)'::regprocedure::oid,'eef3c335e23ea1ef35aa9125a1fcdd0e48b466e79bfbcdee37d5d4353aca65ba')
  ) expected(fn,body_sha) LEFT JOIN pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
   OR p.prorettype<>'jsonb'::regtype OR p.provolatile<>'s' OR p.prokind<>'f'
   OR p.proowner<>current_user::regrole OR NOT has_function_privilege('authenticated',p.oid,'EXECUTE')
   OR has_function_privilege('anon',p.oid,'EXECUTE') OR has_function_privilege('service_role',p.oid,'EXECUTE')
   OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             WHERE a.grantee NOT IN (p.proowner,'authenticated'::regrole))
 ) THEN RAISE EXCEPTION '080 board definition, version or permissions changed'; END IF;
END;
$guard$;

CREATE OR REPLACE FUNCTION public.st_board(p_project uuid DEFAULT NULL::uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$

DECLARE a uuid:=public.st_actor(); result jsonb; BEGIN

 IF a IS NULL THEN RAISE EXCEPTION '账号尚未由组长开通成员权限，或已停用'; END IF;

 IF p_project IS NOT NULL AND NOT public.st_project_access(p_project) THEN RAISE EXCEPTION '无此项目权限'; END IF;

 -- Count the entire project, but only materialize IDs and ordering fields
 -- until the bounded window has been selected. The caller passed the
 -- original project access check above. This is not a cross-project feed.
 WITH visible AS MATERIALIZED (
  SELECT t.id,t.created_at,t.state
  FROM public.st_tasks t
  WHERE t.project_id=p_project AND t.deleted_at IS NULL
 ),
 totals AS (
  SELECT count(*) AS task_total,
         count(*) FILTER (WHERE state='submitted') AS review_total,
         count(*) FILTER (WHERE state='open') AS open_total,
         count(*) FILTER (WHERE state='claimed') AS claimed_total,
         count(*) FILTER (WHERE state='approved') AS approved_total,
         count(*) FILTER (WHERE state='archived') AS archived_total
  FROM visible
 ),
 recent AS MATERIALIZED (
  SELECT id FROM visible ORDER BY created_at DESC,id DESC LIMIT 200
 ),
 older_reviews AS (
  SELECT v.id FROM visible v
  WHERE v.state='submitted' AND NOT EXISTS (SELECT FROM recent r WHERE r.id=v.id)
  ORDER BY v.created_at,v.id LIMIT 200
 ),
 batch AS (
  SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY t.created_at DESC,t.id DESC),'[]'::jsonb) AS tasks,
         count(*) AS task_rows,count(*) FILTER (WHERE t.state='submitted') AS review_rows
  FROM (SELECT id FROM recent UNION ALL SELECT id FROM older_reviews) chosen
  JOIN public.st_tasks t ON t.id=chosen.id
  WHERE t.project_id=p_project AND t.deleted_at IS NULL
 )
 SELECT jsonb_build_object(

 'me',(SELECT jsonb_build_object('id',id,'display_name',display_name,'owner',public.st_owner()) FROM public.st_members WHERE id=a),

 'projects',coalesce((SELECT jsonb_agg(to_jsonb(p) ORDER BY p.created_at DESC) FROM public.st_projects p WHERE p.deleted_at IS NULL AND public.st_project_access(p.id)),'[]'::jsonb),

 'tasks',batch.tasks,
 -- Older reviews follow the latest 200 rows and can be non-contiguous.
 'task_cursor',CASE WHEN totals.task_total>batch.task_rows THEN batch.tasks->199->'id' END,
 'task_total',totals.task_total,
 'review_total',totals.review_total,
 -- has_more refers specifically to submitted work. Review permission and
 -- self-review exclusions are still checked independently by existing RPCs.
 'has_more',totals.review_total>batch.review_rows,
 'tasks_have_more',totals.task_total>batch.task_rows,
 'task_counts',jsonb_build_object('open',totals.open_total,'claimed',totals.claimed_total,
   'submitted',totals.review_total,'approved',totals.approved_total,'archived',totals.archived_total),

 'claims',coalesce((SELECT jsonb_agg(to_jsonb(c)) FROM public.st_claims c WHERE c.project_id=p_project AND released_at IS NULL),'[]'::jsonb),

 'members',coalesce((SELECT jsonb_agg(jsonb_build_object('id',m.id,'display_name',m.display_name,'state',m.state,'project_role',pm.role)) FROM public.st_members m LEFT JOIN public.st_project_members pm ON pm.member_id=m.id AND pm.project_id=p_project WHERE (public.st_owner() OR pm.project_id=p_project) AND m.state='active'),'[]'::jsonb),

 'contributions',coalesce((SELECT jsonb_agg(to_jsonb(c)) FROM public.st_contributions c WHERE c.project_id=p_project AND (public.st_owner() OR c.member_id=a)),'[]'::jsonb),

 'revocations',coalesce((SELECT jsonb_agg(to_jsonb(r)) FROM public.st_contribution_revocations r JOIN public.st_contributions c ON c.id=r.contribution_id WHERE c.project_id=p_project AND (public.st_owner() OR c.member_id=a)),'[]'::jsonb),

 'points',coalesce((SELECT jsonb_agg(to_jsonb(e)) FROM public.st_point_entries e JOIN public.st_contributions c ON c.id=e.contribution_id WHERE c.project_id=p_project AND (public.st_owner() OR c.member_id=a)),'[]'::jsonb),

 'can_manage',CASE WHEN p_project IS NULL THEN public.st_owner() ELSE public.st_project_manage(p_project) END,

 'can_review',CASE WHEN p_project IS NULL THEN false ELSE public.st_project_review(p_project) END

 ) INTO result FROM totals CROSS JOIN batch;
 RETURN result;

END; $function$
;

CREATE FUNCTION public.st_board_page(p_project uuid,p_after uuid,p_pinned uuid[] DEFAULT '{}'::uuid[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $page$
DECLARE a uuid:=public.st_actor(); boundary timestamptz; result jsonb;
BEGIN
 IF a IS NULL OR p_project IS NULL OR NOT public.st_project_access(p_project)
    OR NOT has_function_privilege('authenticated','public.st_board(uuid)','EXECUTE')
 THEN RAISE EXCEPTION '无此项目权限' USING ERRCODE='42501'; END IF;

 -- The only exclusions are IDs of up to 200 older reviews already displayed
 -- by 077. Exclusions can narrow a page, never authorize a task.
 IF p_pinned IS NULL OR cardinality(p_pinned)>200 OR array_ndims(p_pinned)>1
 THEN RAISE EXCEPTION '无效的任务分页参数'; END IF;
 IF array_position(p_pinned,NULL::uuid) IS NOT NULL
 THEN RAISE EXCEPTION '无效的任务分页参数'; END IF;
 -- Resolve the timestamp in PostgreSQL to retain microseconds. Reject a
 -- deleted cursor and never look up a boundary outside the selected project.
 SELECT created_at INTO boundary FROM public.st_tasks
 WHERE project_id=p_project AND id=p_after AND deleted_at IS NULL;
 IF NOT FOUND THEN RAISE EXCEPTION '任务游标已失效，请刷新项目'; END IF;
 WITH candidates AS MATERIALIZED (
  SELECT id,created_at FROM public.st_tasks
  WHERE project_id=p_project AND deleted_at IS NULL
    AND (created_at,id)<(boundary,p_after) AND NOT (id=ANY(p_pinned))
  ORDER BY created_at DESC,id DESC LIMIT 201
 ), batch AS MATERIALIZED (
  SELECT id,created_at FROM candidates ORDER BY created_at DESC,id DESC LIMIT 200
 )
 SELECT jsonb_build_object(
  'project_id',p_project,'after',p_after,'member_id',a,'owner',public.st_owner(),
  'can_manage',public.st_project_manage(p_project),'can_review',public.st_project_review(p_project),
  'task_cursor',CASE WHEN (SELECT count(*) FROM candidates)>200
    THEN (SELECT id FROM batch ORDER BY created_at,id LIMIT 1) END,
  'tasks',coalesce(jsonb_agg(to_jsonb(t) ORDER BY t.created_at DESC,t.id DESC),'[]'::jsonb)
 ) INTO result
 FROM batch b JOIN public.st_tasks t ON t.id=b.id
 WHERE t.project_id=p_project AND t.deleted_at IS NULL;
 RETURN result;
END;
$page$;
REVOKE ALL ON FUNCTION public.st_board_page(uuid,uuid,uuid[]) FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION public.st_board_page(uuid,uuid,uuid[]) TO authenticated;

DO $guard$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='077_board_review_visibility')
 OR (SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname='st_board_page')<>1
 OR EXISTS(
  SELECT FROM (VALUES
   ('public.st_board(uuid)'::regprocedure::oid,'d3a50295dc22279719e4e9d550f5969e7d0eb8bb4b07fb6ad1441bfe737dddbd'),
   ('public.st_board_page(uuid,uuid,uuid[])'::regprocedure::oid,'f124ec9a10bd62fe77edf986cd6d04373b0682606eed41e4e6244592030c2621')
  ) expected(fn,body_sha) LEFT JOIN pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
   OR p.prorettype<>'jsonb'::regtype OR p.provolatile<>'s' OR p.prokind<>'f'
   OR p.proowner<>current_user::regrole OR NOT has_function_privilege('authenticated',p.oid,'EXECUTE')
   OR has_function_privilege('anon',p.oid,'EXECUTE') OR has_function_privilege('service_role',p.oid,'EXECUTE')
   OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             WHERE a.grantee NOT IN (p.proowner,'authenticated'::regrole))
 ) THEN RAISE EXCEPTION '080 board definition, version or permissions changed'; END IF;
END;
$guard$;
INSERT INTO public.st_schema_migrations(version) VALUES('080_board_paging') ON CONFLICT DO NOTHING;
COMMIT;
