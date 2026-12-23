-- Add a request-aware text submission endpoint. Keep the legacy five-argument
-- endpoint unchanged for old clients. No media, history or claim backfill.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
SELECT pg_advisory_xact_lock(hashtextextended('lighthouse:078_submit_once',0));
DO $guard$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='073_project_claim_consistency')
 OR EXISTS(SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace AND proname='st_submit_once')
 OR EXISTS(
  SELECT FROM (VALUES
   ('public.st_submit(uuid,text,text,text,text)'::regprocedure::oid,'27e4f658051528801d594e4a7af1d8f08dd80213ce9b50fe0a1233243e89abd9'),
   ('public.st_task_detail(uuid)'::regprocedure::oid,'40d77edacaed7fabc51b3885d12a4eb8bb2c307e46921b7ab5279c0b4093f673'),
   ('public.st_claim_task(uuid)'::regprocedure::oid,'014311a5ee24caee0937217144aba6d8d164bf1019bdc786a4d92026859977d3')
  ) AS expected(fn,body_sha) LEFT JOIN pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.body_sha
   OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
   OR p.proowner<>current_user::regrole OR NOT has_function_privilege('authenticated',p.oid,'EXECUTE')
   OR has_function_privilege('anon',p.oid,'EXECUTE') OR has_function_privilege('service_role',p.oid,'EXECUTE')
   OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
             WHERE a.grantee NOT IN (p.proowner,'authenticated'::regrole))
 ) THEN RAISE EXCEPTION '078 incompatible functions or permissions'; END IF;
 -- Do not silently adopt an existing table, or lose receipts after rollback.
 IF (to_regclass('public.st_submit_receipts') IS NOT NULL) IS DISTINCT FROM
   EXISTS(SELECT FROM public.st_schema_migrations WHERE version='078r_submit_once_rollback')
 THEN RAISE EXCEPTION '078 unexpected receipt store'; END IF;
END;
$guard$;

CREATE TABLE IF NOT EXISTS public.st_submit_receipts(
 member_id uuid NOT NULL,
 request_id uuid NOT NULL,
 delivery_id uuid NOT NULL UNIQUE REFERENCES public.st_deliveries(id) ON DELETE CASCADE,
 payload_hash bytea NOT NULL,
 PRIMARY KEY(member_id,request_id)
);
ALTER TABLE public.st_submit_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.st_submit_receipts FROM PUBLIC,anon,authenticated,service_role;
DO $store$
DECLARE t pg_class;
BEGIN
 SELECT * INTO STRICT t FROM pg_class WHERE oid='public.st_submit_receipts'::regclass;
 IF t.relkind<>'r' OR NOT t.relrowsecurity OR t.relforcerowsecurity OR t.relowner<>current_user::regrole
 OR EXISTS(SELECT FROM aclexplode(coalesce(t.relacl,acldefault('r',t.relowner))) a WHERE a.grantee<>t.relowner)
 OR EXISTS(SELECT FROM pg_trigger WHERE tgrelid=t.oid AND NOT tgisinternal)
 OR EXISTS(SELECT FROM pg_policy WHERE polrelid=t.oid)
 OR (SELECT array_agg(attname||':'||atttypid::regtype::text ORDER BY attnum)
     FROM pg_attribute WHERE attrelid=t.oid AND attnum>0 AND NOT attisdropped AND attnotnull)
     IS DISTINCT FROM ARRAY['member_id:uuid','request_id:uuid','delivery_id:uuid','payload_hash:bytea']
 OR NOT EXISTS(SELECT FROM pg_constraint WHERE conrelid=t.oid AND contype='p' AND conkey=ARRAY[1,2]::smallint[])
 OR NOT EXISTS(SELECT FROM pg_constraint WHERE conrelid=t.oid AND contype='u' AND conkey=ARRAY[3]::smallint[])
 OR NOT EXISTS(SELECT FROM pg_constraint WHERE conrelid=t.oid AND contype='f' AND conkey=ARRAY[3]::smallint[]
     AND confrelid='public.st_deliveries'::regclass AND confkey=ARRAY[1]::smallint[] AND confdeltype='c')
 THEN RAISE EXCEPTION '078 unsafe receipt store'; END IF;
END;
$store$;

CREATE FUNCTION public.st_submit_once(p_request uuid,p_task uuid,p_content text,
 p_source text DEFAULT 'manual',p_notes text DEFAULT '',p_model text DEFAULT '')
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $fn$
DECLARE
 a uuid:=public.st_actor(); pid uuid; t public.st_tasks;
 receipt public.st_submit_receipts; fingerprint bytea; delivery uuid;
BEGIN
 IF p_request IS NULL OR p_content IS NULL OR length(p_content) NOT BETWEEN 1 AND 500000
    OR p_source IS NULL OR p_source NOT IN ('manual','codex')
 THEN RAISE EXCEPTION '请求编号、交付正文或来源无效'; END IF;
 -- Follow 073 lock order. Serialize retries on the task before checking
 -- receipts. A conflicting request on another task aborts at the primary key.
 PERFORM FROM public.st_members WHERE id=a AND state='active' FOR SHARE;
 IF NOT FOUND OR NOT has_function_privilege('authenticated','public.st_submit(uuid,text,text,text,text)','EXECUTE')
 THEN RAISE EXCEPTION '无提交权限' USING ERRCODE='42501'; END IF;
 SELECT project_id INTO pid FROM public.st_tasks WHERE id=p_task;
 PERFORM FROM public.st_projects WHERE id=pid AND deleted_at IS NULL AND state='active' FOR SHARE;
 IF NOT FOUND OR NOT public.st_project_access(pid) THEN RAISE EXCEPTION '无此项目权限' USING ERRCODE='42501'; END IF;
 SELECT * INTO t FROM public.st_tasks WHERE id=p_task AND project_id=pid AND deleted_at IS NULL FOR UPDATE;
 IF NOT FOUND OR t.kind IN ('clip','encode','cover') THEN RAISE EXCEPTION '任务不存在或不支持文字交付'; END IF;
 IF p_source='manual' THEN
  PERFORM FROM public.st_claims WHERE task_id=t.id AND project_id=pid AND member_id=a AND released_at IS NULL FOR SHARE;
  IF NOT FOUND OR t.state NOT IN ('claimed','submitted') THEN RAISE EXCEPTION '请先认领此任务'; END IF;
 ELSIF t.state<>'open' OR NOT public.st_project_manage(pid) THEN
  RAISE EXCEPTION '仅项目负责人可放入 Codex 待认领稿';
 END IF;

 fingerprint:=sha256(convert_to(jsonb_build_array(p_task,p_content,p_source,p_notes,p_model)::text,'UTF8'));
 SELECT * INTO receipt FROM public.st_submit_receipts WHERE member_id=a AND request_id=p_request;
 IF FOUND THEN
  IF receipt.payload_hash<>fingerprint THEN RAISE EXCEPTION '请求编号已用于其他交付'; END IF;
  RETURN receipt.delivery_id;
 END IF;
 delivery:=public.st_submit(p_task,p_content,p_source,p_notes,p_model);
 INSERT INTO public.st_submit_receipts(member_id,request_id,delivery_id,payload_hash)
 VALUES(a,p_request,delivery,fingerprint);
 RETURN delivery;
END;
$fn$;
REVOKE ALL ON FUNCTION public.st_submit_once(uuid,uuid,text,text,text,text) FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION public.st_submit_once(uuid,uuid,text,text,text,text) TO authenticated;

-- Advertise the capability in the already authorized detail response. Never
-- infer a legacy server from a failed write or a missing acknowledgement.
CREATE OR REPLACE FUNCTION public.st_task_detail(p_task uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE p uuid; BEGIN
 SELECT project_id INTO p FROM public.st_tasks WHERE id=p_task AND deleted_at IS NULL;
 IF p IS NULL OR NOT public.st_project_access(p) THEN RAISE EXCEPTION '无此任务权限'; END IF;
 RETURN jsonb_build_object('submit_once',true,'artifacts',coalesce((SELECT jsonb_agg(to_jsonb(a)) FROM public.st_artifacts a JOIN public.st_deliveries d ON d.artifact_id=a.id WHERE d.task_id=p_task),'[]'::jsonb),'deliveries',coalesce((SELECT jsonb_agg(to_jsonb(d) ORDER BY version_no DESC) FROM public.st_deliveries d WHERE task_id=p_task),'[]'::jsonb),'reviews',coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY created_at DESC) FROM public.st_reviews r WHERE task_id=p_task),'[]'::jsonb));
END; $function$
;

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
 ) THEN RAISE EXCEPTION '078 unexpected installation or permissions'; END IF;
END;
$verify$;
INSERT INTO public.st_schema_migrations(version) VALUES('078_submit_once') ON CONFLICT DO NOTHING;
COMMIT;
