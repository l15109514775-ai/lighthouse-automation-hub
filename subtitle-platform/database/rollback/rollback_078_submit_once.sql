-- Withdraw the request-aware endpoint. Preserve all receipts and history so
-- an unresolved request can be replayed after a verified re-installation.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
SELECT pg_advisory_xact_lock(hashtextextended('lighthouse:078_submit_once',0));
DO $verify$
BEGIN
 IF EXISTS(
  SELECT FROM (VALUES
   ('public.st_submit_once(uuid,uuid,text,text,text,text)'::regprocedure::oid,'0a89b7d972eabd08922e6e5a86e7159f12083ee255e2e46d45d34855e54437d6'),
   ('public.st_task_detail(uuid)'::regprocedure::oid,'4f3b32a347f50f89da1c7522357ca4594a679bbd07b7df56d62d55a876100d43')
  ) AS expected(fn,body_sha) LEFT JOIN pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
   OR p.proowner<>current_user::regrole OR NOT has_function_privilege('authenticated',p.oid,'EXECUTE')
   OR has_function_privilege('anon',p.oid,'EXECUTE') OR has_function_privilege('service_role',p.oid,'EXECUTE')
   OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             WHERE a.grantee NOT IN (p.proowner,'authenticated'::regrole))
 ) THEN RAISE EXCEPTION '078 rollback rejected definition or permission drift'; END IF;
END;
$verify$;

DROP FUNCTION public.st_submit_once(uuid,uuid,text,text,text,text);
CREATE OR REPLACE FUNCTION public.st_task_detail(p_task uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE p uuid; BEGIN
 SELECT project_id INTO p FROM public.st_tasks WHERE id=p_task AND deleted_at IS NULL;
 IF p IS NULL OR NOT public.st_project_access(p) THEN RAISE EXCEPTION '无此任务权限'; END IF;
 RETURN jsonb_build_object('artifacts',coalesce((SELECT jsonb_agg(to_jsonb(a)) FROM public.st_artifacts a JOIN public.st_deliveries d ON d.artifact_id=a.id WHERE d.task_id=p_task),'[]'::jsonb),'deliveries',coalesce((SELECT jsonb_agg(to_jsonb(d) ORDER BY version_no DESC) FROM public.st_deliveries d WHERE task_id=p_task),'[]'::jsonb),'reviews',coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY created_at DESC) FROM public.st_reviews r WHERE task_id=p_task),'[]'::jsonb));
END; $function$
;

DO $verify$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='078_submit_once')
 OR NOT EXISTS(SELECT FROM pg_proc WHERE oid='public.st_task_detail(uuid)'::regprocedure
  AND encode(sha256(convert_to(replace(prosrc,chr(13),''),'UTF8')),'hex')='40d77edacaed7fabc51b3885d12a4eb8bb2c307e46921b7ab5279c0b4093f673')
 THEN RAISE EXCEPTION '078 rollback rejected installation or target'; END IF;
END;
$verify$;
INSERT INTO public.st_schema_migrations(version) VALUES('078r_submit_once_rollback') ON CONFLICT DO NOTHING;
COMMIT;
