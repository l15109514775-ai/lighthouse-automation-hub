-- Optional compatibility module for a NEW isolated installation.
-- Adapted from subtitle-collaboration-platform@94dccfc, 050_api_worker_aliases.
-- Never replace a deployed API alias or copy an older GRANT over a local ACL.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $gate$
BEGIN
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='049_cloud_worker_management')
    OR NOT has_function_privilege('anon','public.st_cloud_worker_call(text,text,uuid,jsonb)','EXECUTE')
    OR NOT has_function_privilege('authenticated','public.st_cloud_worker_call(text,text,uuid,jsonb)','EXECUTE') THEN
   RAISE EXCEPTION 'Existing worker contract required';
 END IF;
 IF to_regclass('public.st_api_workers') IS NOT NULL
    OR EXISTS (SELECT FROM pg_catalog.pg_proc WHERE pronamespace='public'::regnamespace AND proname='st_api_worker_call')
    OR EXISTS (SELECT FROM public.st_schema_migrations WHERE version IN ('050_api_worker_aliases','legacy_api_worker_aliases_v1')) THEN
   RAISE EXCEPTION 'Existing API alias requires a separate review';
 END IF;
END;
$gate$;

-- Preserve column shape for old maintenance tools. Never duplicate the credential hash.
CREATE VIEW public.st_api_workers WITH (security_invoker=true) AS
 SELECT id,label,NULL::text AS key_hash,created_by,active,created_at,expires_at,
        max_jobs,claimed_jobs,deleted_at,deleted_by FROM public.st_cloud_workers;
REVOKE ALL ON public.st_api_workers FROM PUBLIC, anon, authenticated, service_role;

-- The calling role must independently have the current RPC permission.
CREATE FUNCTION public.st_api_worker_call(
 p_key text,p_action text,p_job uuid DEFAULT NULL,p_payload jsonb DEFAULT '{}'::jsonb)
RETURNS jsonb LANGUAGE sql SECURITY INVOKER SET search_path TO 'pg_catalog'
AS $$ SELECT public.st_cloud_worker_call(p_key,p_action,p_job,p_payload) $$;
REVOKE ALL ON FUNCTION public.st_api_worker_call(text,text,uuid,jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.st_api_worker_call(text,text,uuid,jsonb) TO anon, authenticated;
INSERT INTO public.st_schema_migrations(version) VALUES('legacy_api_worker_aliases_v1');
COMMIT;
