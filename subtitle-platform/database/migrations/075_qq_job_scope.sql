-- Preserve signatures, original function owners, grant lists and historical events.
-- Pause the sole bot consumer before changing this contract.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
DO $guard$
BEGIN
 IF EXISTS(
  SELECT 1 FROM (VALUES
    ('public.st_qq_job_feed(text,text,timestamptz,uuid,uuid[])'::regprocedure::oid,'b4cd9f4bed2eb4f2d03d394c4930516accb08c7f67ca67fb7fe5bbfc24f5b78b'),
    ('public.st_qq_member_lookup(text,text)'::regprocedure::oid,'bbbc06a79b46c4ad049644957dda83c084a9dd0022b93f15e2e164c913846762')
  ) expected(fn,source_sha)
  LEFT JOIN pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
     OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.source_sha
     OR NOT has_function_privilege('anon',p.oid,'execute')
     OR has_function_privilege('authenticated',p.oid,'execute')
     OR has_function_privilege('service_role',p.oid,'execute')
     OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
               WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION 'QQ notification SQL or access changed'; END IF;
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='058_qq_member_lookup')
    OR NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='059_soft_delete_items')
    OR (EXISTS(SELECT FROM public.st_schema_migrations WHERE version='075_qq_job_scope') AND NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='075r_qq_job_scope_rollback'))
 THEN RAISE EXCEPTION 'QQ notification migration state changed'; END IF;
END
$guard$;

CREATE OR REPLACE FUNCTION public.st_qq_job_feed(p_key text,p_sender text,p_after timestamptz DEFAULT NULL,
 p_after_id uuid DEFAULT NULL,p_ids uuid[] DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE g uuid; result jsonb; first_allowed timestamptz; selected_owner uuid;
BEGIN
 g:=public.st_qq_notification_access(p_key,p_sender);
 SELECT s.owner_id,greatest(s.activated_at,s.approval_activated_at,l.linked_at)
 INTO selected_owner,first_allowed
 FROM public.st_qq_notification_settings s
 JOIN public.st_qq_links l ON l.gateway_id=s.gateway_id AND l.member_id=s.owner_id AND l.sender_hash=p_sender
 WHERE s.gateway_id=g AND s.enabled AND s.approval_enabled AND s.approval_activated_at IS NOT NULL;
 IF first_allowed IS NULL THEN
  RAISE EXCEPTION 'Job notification access disabled' USING ERRCODE='42501';
 END IF;
 IF (p_after IS NULL)<>(p_after_id IS NULL) OR p_after>now()+interval '1 minute' OR cardinality(p_ids)>10
 THEN RAISE EXCEPTION 'Invalid cursor or event ids'; END IF;
 SELECT jsonb_build_object('enabled',true,'events',coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.created_at,x.id),'[]'::jsonb)) INTO result
 FROM (
  SELECT n.id,n.request_id,n.event,n.created_at,r.requested_by AS member_id,m.display_name AS member_name,
   r.stream_title,r.timestamp_label,r.job_id,j.state AS job_state,
   o.id AS owner_id,o.display_name AS owner_name,
   EXISTS(SELECT FROM public.st_qq_links x WHERE x.gateway_id=g AND x.member_id=m.id
          AND x.linked_at<=n.created_at) AS member_eligible
  FROM public.st_subtitle_notifications n
  JOIN public.st_subtitle_requests r ON r.id=n.request_id AND r.deleted_at IS NULL AND r.state='approved'
  JOIN public.st_members m ON m.id=r.requested_by AND m.state='active'
  JOIN public.st_cloud_jobs j ON j.id=r.job_id AND j.deleted_at IS NULL
  JOIN public.st_projects p ON p.id=j.project_id AND p.deleted_at IS NULL AND p.state='active'
  JOIN public.st_tasks t ON t.id=j.task_id AND t.project_id=p.id AND t.deleted_at IS NULL
  JOIN public.st_members o ON o.id=selected_owner AND o.state='active'
  WHERE n.event IN ('started','completed','failed') AND n.created_at>=first_allowed
   AND (p_after IS NULL OR (n.created_at,n.id)>(p_after,p_after_id))
   AND (p_ids IS NULL OR n.id=ANY(p_ids))
  ORDER BY n.created_at,n.id LIMIT 50
 ) x;
 RETURN result;
END; $$;

CREATE OR REPLACE FUNCTION public.st_qq_member_lookup(p_key text,p_sender text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE g uuid; m uuid;
BEGIN
 IF p_key IS NULL OR p_key !~ '^[0-9a-f]{64}$' OR p_sender IS NULL OR p_sender !~ '^[0-9a-f]{64}$' THEN
  RAISE EXCEPTION 'Notification access denied' USING ERRCODE='42501';
 END IF;
 SELECT q.id INTO g FROM public.st_qq_gateways q
  WHERE q.active AND q.key_hash=encode(sha256(convert_to(p_key,'UTF8')),'hex');
 IF g IS NULL THEN RAISE EXCEPTION 'Notification access denied' USING ERRCODE='42501'; END IF;
 SELECT l.member_id INTO m FROM public.st_qq_links l
  JOIN public.st_members mbr ON mbr.id=l.member_id AND mbr.state='active'
  WHERE l.gateway_id=g AND l.sender_hash=p_sender;
 RETURN jsonb_build_object('member_id',m);
END; $$;

INSERT INTO public.st_schema_migrations(version) VALUES('075_qq_job_scope') ON CONFLICT DO NOTHING;
DO $guard$
BEGIN
 IF EXISTS(
  SELECT 1 FROM (VALUES
    ('public.st_qq_job_feed(text,text,timestamptz,uuid,uuid[])'::regprocedure::oid,'d8290b0929a347543f2ce1d0a7a293931664ed603ee4566f67f121df5ee4f357'),
    ('public.st_qq_member_lookup(text,text)'::regprocedure::oid,'d33c1a7a1f3c14669739adc25b1e83dcd7b852f949d2aa51aebae5a5dc85fbc7')
  ) expected(fn,source_sha)
  LEFT JOIN pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
     OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.source_sha
     OR NOT has_function_privilege('anon',p.oid,'execute')
     OR has_function_privilege('authenticated',p.oid,'execute')
     OR has_function_privilege('service_role',p.oid,'execute')
     OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
               WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION 'QQ notification SQL or access changed'; END IF;
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='058_qq_member_lookup')
    OR NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='059_soft_delete_items')
    OR NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='075_qq_job_scope')
 THEN RAISE EXCEPTION 'QQ notification migration state changed'; END IF;
END
$guard$;
COMMIT;
