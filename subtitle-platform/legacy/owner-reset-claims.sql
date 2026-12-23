-- Optional, independent module for a NEW isolated installation.
-- Adapted from subtitle-collaboration-platform@94dccfc, 051_api_worker_reset_claims.
-- Does not reset any counter during installation or replace an existing function.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $gate$
BEGIN
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='049_cloud_worker_management') THEN
   RAISE EXCEPTION 'Worker management contract required';
 END IF;
 IF EXISTS (SELECT FROM pg_catalog.pg_proc WHERE pronamespace='public'::regnamespace AND proname='st_cloud_worker_reset_claims')
    OR EXISTS (SELECT FROM public.st_schema_migrations WHERE version IN ('051_api_worker_reset_claims','legacy_owner_reset_claims_v1')) THEN
   RAISE EXCEPTION 'Existing reset function requires a separate review';
 END IF;
END;
$gate$;

CREATE FUNCTION public.st_cloud_worker_reset_claims(p_worker uuid,p_reason text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO 'pg_catalog' AS $body$
DECLARE w public.st_cloud_workers;
BEGIN
 IF public.st_owner() IS NOT TRUE THEN
  RAISE EXCEPTION '仅组长可重置领取计数' USING ERRCODE='42501';
 END IF;
 IF p_reason IS NULL OR char_length(btrim(p_reason)) NOT BETWEEN 1 AND 300 OR
    p_reason ~ '^[[:space:]]*$' THEN
  RAISE EXCEPTION '请填写 1 至 300 字的操作原因';
 END IF;
 SELECT * INTO w FROM public.st_cloud_workers
  WHERE id=p_worker AND deleted_at IS NULL FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION '执行器不存在或已删除'; END IF;
 IF EXISTS (SELECT FROM public.st_cloud_jobs WHERE worker_id=w.id AND
             (state NOT IN ('failed','cancelled','succeeded') OR lease_until>now())) THEN
  RAISE EXCEPTION '执行器仍有未完成任务或有效租约';
 END IF;
 IF w.claimed_jobs<>0 THEN
  UPDATE public.st_cloud_workers SET claimed_jobs=0 WHERE id=w.id;
  INSERT INTO public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
  VALUES(auth.uid(),session_user,'st_cloud_workers',w.id::text,'UPDATE',
   jsonb_build_object('action','worker_reset_claims','before_claimed_jobs',w.claimed_jobs,
    'after_claimed_jobs',0,'max_jobs',w.max_jobs,'reason',btrim(p_reason)));
 END IF;
 RETURN jsonb_build_object('id',w.id,'claimed_jobs',0,'max_jobs',w.max_jobs);
END;
$body$;
REVOKE ALL ON FUNCTION public.st_cloud_worker_reset_claims(uuid,text) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.st_cloud_worker_reset_claims(uuid,text) TO authenticated;
INSERT INTO public.st_schema_migrations(version) VALUES('legacy_owner_reset_claims_v1');
COMMIT;
