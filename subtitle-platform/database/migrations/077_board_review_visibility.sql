-- Project board only. Preserve the function identity, grants and all task history.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
SELECT pg_advisory_xact_lock(hashtextextended('lighthouse:077_board_review_visibility',0));
DO $guard$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='046_credit_legacy_scope')
 OR NOT EXISTS(
   SELECT FROM pg_catalog.pg_proc p
   WHERE p.oid='public.st_board(uuid)'::regprocedure
     AND encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')='dadabd2523c4c6fa3f7e07e22a5fdee34b7b2ca7a94de2ef1f7dc4966d0c6ba5'
     AND p.prokind='f' AND p.provolatile='s' AND p.prosecdef
     AND p.prorettype='jsonb'::regtype AND p.proconfig=ARRAY['search_path=pg_catalog']
     AND has_function_privilege('authenticated',p.oid,'EXECUTE')
     AND NOT has_function_privilege('anon',p.oid,'EXECUTE')
     AND NOT has_function_privilege('service_role',p.oid,'EXECUTE')
     AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                     WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '077 board definition, version or permissions changed'; END IF;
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

DO $guard$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='046_credit_legacy_scope')
 OR NOT EXISTS(
   SELECT FROM pg_catalog.pg_proc p
   WHERE p.oid='public.st_board(uuid)'::regprocedure
     AND encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')='eef3c335e23ea1ef35aa9125a1fcdd0e48b466e79bfbcdee37d5d4353aca65ba'
     AND p.prokind='f' AND p.provolatile='s' AND p.prosecdef
     AND p.prorettype='jsonb'::regtype AND p.proconfig=ARRAY['search_path=pg_catalog']
     AND has_function_privilege('authenticated',p.oid,'EXECUTE')
     AND NOT has_function_privilege('anon',p.oid,'EXECUTE')
     AND NOT has_function_privilege('service_role',p.oid,'EXECUTE')
     AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                     WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '077 board definition, version or permissions changed'; END IF;
END;
$guard$;

INSERT INTO public.st_schema_migrations(version) VALUES('077_board_review_visibility') ON CONFLICT DO NOTHING;
COMMIT;
