-- Rollback removes OA holds. Pause cleanup and resolve all outstanding work first.
-- No purge calls or changes to business rows.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
SELECT pg_advisory_xact_lock(hashtextextended('lighthouse:076_oa_retention_busy',0));
LOCK TABLE public.st_purge_jobs IN SHARE ROW EXCLUSIVE MODE;
DO $state$
BEGIN
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='076_oa_retention_busy')
   OR to_regclass('public.st_draft_reviews') IS NULL
 THEN RAISE EXCEPTION 'OA retention prerequisite missing'; END IF;
 IF EXISTS (SELECT FROM public.st_purge_jobs WHERE state IN ('queued','deleting') OR lease_until>now())
 THEN RAISE EXCEPTION 'Reconcile active purge work first'; END IF;
END
$state$;

DO $verify$
BEGIN
 IF EXISTS (
   SELECT FROM (VALUES
     ('public.st_purge_busy(text,uuid)'::regprocedure::oid,'efa32371eb8e7a134264d596701f3af7888f0804faddfe9f0d2ea1879031b175'),
     ('public.st_purge_not_before(text,uuid)'::regprocedure::oid,'3ea821164c449f0b27d56a332408f448829ae62e4df63f86eddb5fa45cec7ecc')
   ) expected(id,body_sha) JOIN pg_proc p ON p.oid=expected.id
   WHERE encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
      OR NOT p.prosecdef OR p.provolatile<>'s'
      OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
      OR has_function_privilege('anon',p.oid,'execute')
      OR has_function_privilege('authenticated',p.oid,'execute')
      OR has_function_privilege('service_role',p.oid,'execute')
      OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) acl
                  WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION 'OA retention input signature or permission mismatch'; END IF;
END
$verify$;

CREATE OR REPLACE FUNCTION public.st_purge_busy(p_kind text,p_target uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $fn$
 SELECT EXISTS(SELECT 1 FROM public.st_cloud_jobs j WHERE
 (public.st_purge_matches(p_kind,p_target,j.project_id,j.task_id) OR
  (p_kind='source' AND EXISTS(SELECT 1 FROM public.st_source_retention s WHERE s.id=p_target AND
   ((s.source_kind='job' AND s.source_id=j.id) OR (s.source_kind='request' AND EXISTS(SELECT 1 FROM public.st_subtitle_requests r WHERE r.id=s.source_id AND r.job_id=j.id))))))
 AND (j.state IN ('running','waiting_reconciliation') OR (j.lease_until IS NOT NULL AND j.lease_until>now())))

 OR EXISTS(SELECT 1 FROM public.st_source_retention s
 JOIN public.st_project_drafts d ON d.id=s.source_id
 WHERE p_kind='source' AND s.id=p_target AND s.source_kind='oa_draft'
 AND d.state<>'saved')
$fn$;

CREATE OR REPLACE FUNCTION public.st_purge_not_before(p_kind text,p_target uuid)
RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $fn$
 SELECT greatest(
  (SELECT max(s.delete_after) FROM public.st_source_retention s WHERE
    (p_kind='source' AND s.id=p_target) OR
    (s.source_kind='job' AND EXISTS(SELECT 1 FROM public.st_cloud_jobs j WHERE j.id=s.source_id AND public.st_purge_matches(p_kind,p_target,j.project_id,j.task_id))) OR
    (s.source_kind='request' AND EXISTS(SELECT 1 FROM public.st_subtitle_requests r JOIN public.st_cloud_jobs j ON j.id=r.job_id WHERE r.id=s.source_id AND public.st_purge_matches(p_kind,p_target,j.project_id,j.task_id)))),
  (SELECT max(i.created_at+interval '7 days') FROM public.st_purge_inventory(p_kind,p_target) i JOIN storage.objects o ON o.id=i.object_id WHERE i.bucket_id='subtitle-inputs' OR coalesce(o.metadata->>'mimetype','') LIKE 'video/%'))
$fn$;

DO $verify$
BEGIN
 IF EXISTS (
   SELECT FROM (VALUES
     ('public.st_purge_busy(text,uuid)'::regprocedure::oid,'1acb83773d07d4c82b60b220dfc9ff99144f91da4b53a3653284aef681e684af'),
     ('public.st_purge_not_before(text,uuid)'::regprocedure::oid,'2c6b7ecadf77a2fe318bd9b13dbf0e9f85247c937ac83f515d19643a385686b6')
   ) expected(id,body_sha) JOIN pg_proc p ON p.oid=expected.id
   WHERE encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
      OR NOT p.prosecdef OR p.provolatile<>'s'
      OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
      OR has_function_privilege('anon',p.oid,'execute')
      OR has_function_privilege('authenticated',p.oid,'execute')
      OR has_function_privilege('service_role',p.oid,'execute')
      OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) acl
                  WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION 'OA retention output signature or permission mismatch'; END IF;
END
$verify$;
INSERT INTO public.st_schema_migrations(version) VALUES('076r_oa_retention_busy_rollback') ON CONFLICT DO NOTHING;
COMMIT;
