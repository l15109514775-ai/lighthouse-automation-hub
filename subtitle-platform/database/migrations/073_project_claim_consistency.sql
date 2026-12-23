-- Project claims and role consistency. No backfill, grants or historical rewrites.
-- Apply only after checking current release fingerprints and taking a rollback snapshot.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='20s';
SET LOCAL search_path=pg_catalog;
SELECT pg_advisory_xact_lock(hashtextextended('lighthouse:073_project_claim_consistency',0));
-- Both supported publication workers lock the author at claim time.
-- A historical 071 migration row alone cannot prove those locks still exist.
DO $publication$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='071_publication_receipts')
 OR NOT EXISTS(
  SELECT FROM pg_proc WHERE oid='public.st_dynamic_send(uuid,text,jsonb)'::regprocedure
  AND encode(sha256(convert_to(replace(prosrc,chr(13),''),'UTF8')),'hex')=
    '56d62d928db9a760664796257ed00fc21aa53225dc1425b28a0ff47db4d1ca49')
 OR NOT EXISTS(
  SELECT FROM pg_proc WHERE oid='public.st_dynamic_worker(text,text,uuid,uuid,text)'::regprocedure
  AND encode(sha256(convert_to(replace(prosrc,chr(13),''),'UTF8')),'hex') IN (
    '7ef06dc3816a3d351961f9c4c16826276e3cb18ea5a32a580da16cec90c4bb72',
    'c83a9a987cdc2b384cb6b748b675fe30c8aef7a9ca2ea6f979da101121569201'))
 THEN RAISE EXCEPTION '073 incompatible dynamic publication boundary'; END IF;
END;
$publication$;
DO $assert$
BEGIN
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='068_oa_attempt_lookup') THEN
  RAISE EXCEPTION '073 requires the 068 baseline';
 END IF;
 IF EXISTS(
  SELECT FROM (VALUES
   ('public.st_create_project(text,text)'::regprocedure::oid,'14b37712045d5973d01119dd4d0bd04776876f84c7b7881fca3e7cb39e65dae7'),
   ('public.st_claim_project(uuid)'::regprocedure::oid,'8f7b2976fba6b622442eb8aa151e579f56e186286e7d95929fcd96255602349e'),
   ('public.st_claim_task(uuid)'::regprocedure::oid,'db5a65c3690276e94b264679f3a373d056ff810bf17a2ace5af3749ab1f5fdb4'),
   ('public.st_assign_member(uuid,uuid,text)'::regprocedure::oid,'0d283fad8a32339d1db61d066f1c5c123bc00b44fa3d0d26b0d8ef54c298fdaa'),
   ('public.st_review(uuid,text,text,integer,text)'::regprocedure::oid,'ad5ca4506119141e216fefaaa5d9f2b53ff6402f73a13dc75c1f548cafb15f91'),
   ('public.st_set_member_state(uuid,text,text)'::regprocedure::oid,'6ba42b68dd9ccfbf949e7b18d792f3af13de0da1c651d07c28628a10189aeee6'),
   ('public.st_set_project_block(uuid,uuid,boolean,text)'::regprocedure::oid,'9c2996aa167c8d57627542e6701f1ad39fd96f8bad0ff4769074acf7c4b95793')
  ) AS expected(fn,source_sha)
  LEFT JOIN pg_catalog.pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL
   OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.source_sha
   OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
   OR NOT has_function_privilege('authenticated',p.oid,'execute')
   OR has_function_privilege('anon',p.oid,'execute')
   OR has_function_privilege('service_role',p.oid,'execute')
   OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
     WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '073 incompatible project function or ACL'; END IF;
END;
$assert$;

CREATE OR REPLACE FUNCTION public.st_create_project(p_title text, p_description text DEFAULT ''::text)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE p uuid; a uuid:=public.st_actor(); BEGIN
 -- Share the member lock through the claim. Suspension takes a conflicting
 -- NO KEY UPDATE before visiting projects, tasks and their active claims.
 PERFORM 1 FROM public.st_members WHERE id=a AND state='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '成员已停用，请刷新页面' USING ERRCODE='42501'; END IF;
 IF NOT public.st_formal_member() THEN RAISE EXCEPTION '仅正式组员可新建项目'; END IF;
 INSERT INTO public.st_projects(title,description,created_by,origin,lead_member_id) VALUES(p_title,p_description,a,'manual',a) RETURNING id INTO p;
 INSERT INTO public.st_project_members(project_id,member_id,role) VALUES(p,a,'lead'); RETURN p;
END; $function$
;

CREATE OR REPLACE FUNCTION public.st_claim_project(p_project uuid)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE p public.st_projects; a uuid:=public.st_actor(); BEGIN
 -- Share the member lock through the claim. Suspension takes a conflicting
 -- NO KEY UPDATE before visiting projects, tasks and their active claims.
 PERFORM 1 FROM public.st_members WHERE id=a AND state='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '成员已停用，请刷新页面' USING ERRCODE='42501'; END IF;
 IF NOT public.st_formal_member() THEN RAISE EXCEPTION '仅正式组员可认领项目'; END IF;
 SELECT * INTO p FROM public.st_projects WHERE id=p_project FOR UPDATE;
 IF p.id IS NULL OR p.deleted_at IS NOT NULL OR p.state<>'active' THEN RAISE EXCEPTION '项目已关闭或不存在'; END IF;
 IF p.lead_member_id IS NOT NULL THEN
  IF p.lead_member_id=a THEN
   IF NOT EXISTS(SELECT FROM public.st_project_members
       WHERE project_id=p.id AND member_id=a AND role='lead') OR NOT public.st_project_access(p.id)
   THEN RAISE EXCEPTION '负责人记录和项目权限不一致，请联系组长核对'; END IF;
   RETURN a;
  END IF;
  RAISE EXCEPTION '项目已被认领，请刷新列表';
 END IF;
 INSERT INTO public.st_project_members(project_id,member_id,role) VALUES(p.id,a,'lead') ON CONFLICT(project_id,member_id) DO UPDATE SET role='lead';
 UPDATE public.st_projects SET lead_member_id=a WHERE id=p.id;
 RETURN a;
END; $function$
;

CREATE OR REPLACE FUNCTION public.st_claim_task(p_task uuid)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE t public.st_tasks; p public.st_projects; c uuid; a uuid:=public.st_actor(); pid uuid; BEGIN
 -- Share the member lock through the claim. Suspension takes a conflicting
 -- NO KEY UPDATE before visiting projects, tasks and their active claims.
 PERFORM 1 FROM public.st_members WHERE id=a AND state='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '成员已停用，请刷新页面' USING ERRCODE='42501'; END IF;
 IF NOT public.st_formal_member() THEN RAISE EXCEPTION '仅正式组员可认领任务'; END IF;
 SELECT project_id INTO pid FROM public.st_tasks WHERE id=p_task;
 -- Every claim locks the project first, including claims on different tasks.
 SELECT * INTO p FROM public.st_projects WHERE id=pid FOR UPDATE;
 SELECT * INTO t FROM public.st_tasks WHERE id=p_task FOR UPDATE;
 IF t.id IS NULL OR t.deleted_at IS NOT NULL OR p.id IS NULL OR p.deleted_at IS NOT NULL OR p.state<>'active' THEN RAISE EXCEPTION '项目或任务已关闭'; END IF;
 SELECT id INTO c FROM public.st_claims WHERE task_id=p_task AND member_id=a AND released_at IS NULL;
 IF c IS NOT NULL THEN RETURN c; END IF;
 IF t.state<>'open' THEN RAISE EXCEPTION '任务已被认领或已结束'; END IF;
 IF p.lead_member_id IS NULL THEN
  PERFORM public.st_claim_project(p.id);
 ELSE
  INSERT INTO public.st_project_members(project_id,member_id,role) VALUES(p.id,a,'contributor') ON CONFLICT DO NOTHING;
 END IF;
 INSERT INTO public.st_claims(task_id,project_id,member_id) VALUES(t.id,t.project_id,a) RETURNING id INTO c;
 UPDATE public.st_tasks SET state='claimed' WHERE id=t.id; RETURN c;
END; $function$
;

CREATE OR REPLACE FUNCTION public.st_assign_member(p_project uuid, p_member uuid, p_role text DEFAULT 'contributor'::text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE project public.st_projects; successor uuid;
BEGIN
 IF NOT public.st_owner() THEN RAISE EXCEPTION '仅组长可分配项目角色'; END IF;
 PERFORM 1 FROM public.st_members WHERE id=p_member AND state='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '请指定有效成员'; END IF;
 SELECT * INTO project FROM public.st_projects WHERE id=p_project FOR UPDATE;
 IF NOT FOUND OR project.deleted_at IS NOT NULL OR project.state<>'active' THEN
  RAISE EXCEPTION '项目不存在或已关闭';
 END IF;
 IF p_role IS NULL OR p_role NOT IN ('contributor','reviewer','lead') THEN
  RAISE EXCEPTION '项目角色无效';
 END IF;
 INSERT INTO public.st_project_members(project_id,member_id,role) VALUES(p_project,p_member,p_role) ON CONFLICT(project_id,member_id) DO UPDATE SET role=EXCLUDED.role;
 -- The catalog names a representative lead. A change of representative
 -- must not grant lead permissions to a second person implicitly.
 IF p_role='lead' AND NOT EXISTS(
   SELECT FROM public.st_project_members pm JOIN public.st_members m ON m.id=pm.member_id
   WHERE pm.project_id=p_project AND pm.member_id=project.lead_member_id AND pm.role='lead'
     AND m.state='active' AND NOT EXISTS(SELECT FROM public.st_project_blocks b
       WHERE b.project_id=pm.project_id AND b.member_id=pm.member_id)
 ) THEN
  UPDATE public.st_projects SET lead_member_id=p_member WHERE id=p_project;
 ELSIF p_role<>'lead' AND project.lead_member_id=p_member THEN
  SELECT pm.member_id INTO successor
   FROM public.st_project_members pm JOIN public.st_members m ON m.id=pm.member_id
   WHERE pm.project_id=p_project AND pm.role='lead' AND m.state='active'
     AND NOT EXISTS(SELECT FROM public.st_project_blocks b
       WHERE b.project_id=pm.project_id AND b.member_id=pm.member_id)
   ORDER BY pm.joined_at,pm.member_id LIMIT 1;
  IF successor IS NULL THEN
   RAISE EXCEPTION '请先指定另一名有效项目负责人，再调整当前负责人的角色';
  END IF;
  UPDATE public.st_projects SET lead_member_id=successor WHERE id=p_project;
 END IF;
END; $function$
;

CREATE OR REPLACE FUNCTION public.st_review(p_delivery uuid, p_decision text, p_feedback text, p_points integer DEFAULT 0, p_human_work text DEFAULT ''::text)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE d public.st_deliveries; t public.st_tasks; r uuid; c uuid; a uuid:=public.st_actor(); BEGIN
 -- Share the member lock through the claim. Suspension takes a conflicting
 -- NO KEY UPDATE before visiting projects, tasks and their active claims.
 PERFORM 1 FROM public.st_members WHERE id=a AND state='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '成员已停用，请刷新页面' USING ERRCODE='42501'; END IF;
 SELECT * INTO d FROM public.st_deliveries WHERE id=p_delivery;
 -- Serialize with project blocks and role changes before checking authority.
 PERFORM 1 FROM public.st_projects WHERE id=d.project_id FOR UPDATE;
 SELECT * INTO t FROM public.st_tasks WHERE id=d.task_id FOR UPDATE;
 IF a IS NULL OR t.deleted_at IS NOT NULL OR NOT public.st_project_access(d.project_id) OR NOT public.st_project_review(d.project_id) OR a=d.submitted_by THEN RAISE EXCEPTION '无审核权限，且不能审核自己的交付'; END IF;
 IF t.state<>'submitted' OR d.version_no<>(SELECT max(version_no) FROM public.st_deliveries WHERE task_id=t.id) THEN RAISE EXCEPTION '仅可审核待审任务的最新版本'; END IF;
 IF p_decision NOT IN ('approved','changes_requested') OR p_points NOT BETWEEN 0 AND 10000 THEN RAISE EXCEPTION '审核参数错误'; END IF;
 IF p_decision='approved' AND length(p_human_work)=0 THEN RAISE EXCEPTION '请填写核验的人工贡献说明'; END IF;
 INSERT INTO public.st_reviews(delivery_id,task_id,project_id,reviewer_id,decision,feedback) VALUES(d.id,d.task_id,d.project_id,a,p_decision,p_feedback) RETURNING id INTO r;
 IF p_decision='approved' THEN
  IF d.source<>'manual' THEN RAISE EXCEPTION 'AI 初稿须由成员加工并提交人工版本后认可贡献'; END IF;
  INSERT INTO public.st_contributions(project_id,task_id,delivery_id,review_id,member_id,contribution_kind,human_work_description,units,unit_label,attested_by) VALUES(d.project_id,d.task_id,d.id,r,d.submitted_by,t.kind,p_human_work,1,'项',a) RETURNING id INTO c;
  IF p_points>0 THEN INSERT INTO public.st_point_entries(member_id,contribution_id,points,reason,recorded_by) VALUES(d.submitted_by,c,p_points,p_human_work,a); END IF;
  UPDATE public.st_tasks SET state='approved' WHERE id=t.id;
  UPDATE public.st_claims SET released_at=now(),release_reason='completed' WHERE task_id=t.id AND released_at IS NULL;
 ELSIF EXISTS(
  SELECT FROM public.st_claims cl
   JOIN public.st_members m ON m.id=cl.member_id AND m.state='active'
   JOIN public.st_project_members pm ON pm.member_id=m.id AND pm.project_id=cl.project_id
   WHERE cl.task_id=t.id AND cl.project_id=t.project_id AND cl.released_at IS NULL
     AND cl.member_id=d.submitted_by AND NOT EXISTS(
       SELECT FROM public.st_project_blocks b WHERE b.project_id=cl.project_id AND b.member_id=m.id)
 ) THEN
  UPDATE public.st_tasks SET state='claimed' WHERE id=t.id;
 ELSE
  -- Preserve the delivery and review. With no eligible assignee the
  -- old claim must not prevent another member from taking the task.
  UPDATE public.st_claims SET released_at=clock_timestamp(),release_reason='assignee unavailable on return'
   WHERE task_id=t.id AND released_at IS NULL;
  UPDATE public.st_tasks SET state='open' WHERE id=t.id;
 END IF;
 RETURN r;
END; $function$
;

CREATE OR REPLACE FUNCTION public.st_set_member_state(p_member uuid,p_state text,p_reason text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE project record; task record; successor uuid; previous_state text; frozen_dynamic_count integer:=0;
BEGIN
 IF NOT public.st_owner() OR p_member IS NOT DISTINCT FROM public.st_actor()
 OR EXISTS(SELECT 1 FROM public.st_member_roles WHERE member_id=p_member AND role_code='owner')
 THEN RAISE EXCEPTION 'Cannot change this member state' USING ERRCODE='42501'; END IF;
 IF p_state IS NULL OR p_state NOT IN ('active','suspended') OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 300
 THEN RAISE EXCEPTION 'State and reason required'; END IF;
 SELECT state INTO previous_state FROM public.st_members WHERE id=p_member FOR NO KEY UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unknown member'; END IF;
 IF p_state='suspended' THEN
  -- Preserve submitted work for review. Do not release any unrelated
  -- member's claim or alter previously closed or deleted work.
  FOR project IN
   SELECT p.id,p.lead_member_id FROM public.st_projects p
    WHERE p.deleted_at IS NULL AND p.state='active' AND
     (p.lead_member_id=p_member OR EXISTS(
       SELECT FROM public.st_project_members pm WHERE pm.project_id=p.id AND pm.member_id=p_member AND pm.role='lead') OR EXISTS(
       SELECT FROM public.st_claims cl WHERE cl.project_id=p.id
        AND cl.member_id=p_member AND cl.released_at IS NULL))
    ORDER BY p.id FOR UPDATE OF p
  LOOP
   IF project.lead_member_id=p_member THEN
    SELECT pm.member_id INTO successor
     FROM public.st_project_members pm JOIN public.st_members m ON m.id=pm.member_id
     WHERE pm.project_id=project.id AND pm.role='lead' AND pm.member_id<>p_member
      AND m.state='active' AND NOT EXISTS(SELECT FROM public.st_project_blocks b
        WHERE b.project_id=pm.project_id AND b.member_id=pm.member_id)
     ORDER BY pm.joined_at,pm.member_id LIMIT 1;
    IF successor IS NULL THEN
     RAISE EXCEPTION '该成员是唯一在岗项目负责人，请先指定另一名负责人';
    END IF;
    UPDATE public.st_projects SET lead_member_id=successor WHERE id=project.id;
   END IF;
   FOR task IN
    SELECT t.id,t.state FROM public.st_tasks t JOIN public.st_claims cl
      ON cl.task_id=t.id AND cl.project_id=t.project_id
     WHERE t.project_id=project.id AND t.deleted_at IS NULL AND t.state IN ('claimed','submitted')
       AND cl.member_id=p_member AND cl.released_at IS NULL
     ORDER BY t.id FOR UPDATE OF t
   LOOP
    UPDATE public.st_claims SET released_at=clock_timestamp(),release_reason='member suspended'
     WHERE task_id=task.id AND member_id=p_member AND released_at IS NULL;
    IF FOUND AND task.state='claimed' THEN
     UPDATE public.st_tasks SET state='open' WHERE id=task.id AND state='claimed';
    END IF;
   END LOOP;
  END LOOP;
  -- This row lock excludes the enqueue/claim paths introduced by 071.
  -- Never reschedule pre-suspension requests merely by restoring access.
  -- In-flight and terminal attempts retain their own reconciliation path.
  IF previous_state='active' THEN
   UPDATE public.st_dynamic_posts SET state='blocked',updated_at=clock_timestamp()
    WHERE member_id=p_member AND state='queued';
   GET DIAGNOSTICS frozen_dynamic_count = ROW_COUNT;
  END IF;
 END IF;
 UPDATE public.st_members SET state=p_state WHERE id=p_member;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unknown member'; END IF;
 -- Audit contains state transition and reason, not contact details.
 INSERT INTO public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
 VALUES(auth.uid(),session_user,'st_members',p_member::text,'UPDATE',jsonb_build_object('state',p_state,'reason',btrim(p_reason),'action','member_state','frozen_dynamic_count',frozen_dynamic_count));
END; $$;

CREATE OR REPLACE FUNCTION public.st_set_project_block(p_project uuid,p_member uuid,p_block boolean,p_reason text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
 IF NOT public.st_owner() OR p_member IS NOT DISTINCT FROM public.st_actor()
 OR EXISTS(SELECT 1 FROM public.st_member_roles WHERE member_id=p_member AND role_code='owner')
 THEN RAISE EXCEPTION 'Cannot revoke this member' USING ERRCODE='42501'; END IF;
 IF p_block IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 300 THEN RAISE EXCEPTION 'Reason required'; END IF;
 PERFORM 1 FROM public.st_projects WHERE id=p_project AND deleted_at IS NULL AND state='active' FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Project unavailable'; END IF;
 PERFORM 1 FROM public.st_members WHERE id=p_member;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unknown member'; END IF;
 IF p_block THEN
  INSERT INTO public.st_project_blocks(project_id,member_id,reason,created_by) VALUES(p_project,p_member,btrim(p_reason),public.st_actor())
   ON CONFLICT(project_id,member_id) DO UPDATE SET reason=EXCLUDED.reason,created_by=EXCLUDED.created_by,created_at=now();
  DELETE FROM public.st_project_members WHERE project_id=p_project AND member_id=p_member;
  UPDATE public.st_tasks SET state='open' WHERE project_id=p_project AND state='claimed'
   AND id IN (SELECT task_id FROM public.st_claims WHERE project_id=p_project AND member_id=p_member AND released_at IS NULL);
  UPDATE public.st_claims SET released_at=now(),release_reason='project access revoked' WHERE project_id=p_project AND member_id=p_member AND released_at IS NULL;
  UPDATE public.st_projects SET lead_member_id=(
    SELECT pm.member_id FROM public.st_project_members pm
     JOIN public.st_members m ON m.id=pm.member_id AND m.state='active'
     WHERE pm.project_id=p_project AND pm.role='lead' AND NOT EXISTS(
       SELECT FROM public.st_project_blocks b WHERE b.project_id=pm.project_id AND b.member_id=pm.member_id)
     ORDER BY pm.joined_at,pm.member_id LIMIT 1
   ) WHERE id=p_project AND lead_member_id=p_member;
 ELSE
  DELETE FROM public.st_project_blocks WHERE project_id=p_project AND member_id=p_member;
 END IF;
 INSERT INTO public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
 VALUES(auth.uid(),session_user,'st_project_blocks',p_member::text,'UPDATE',jsonb_build_object('project_id',p_project,'member_id',p_member,'blocked',p_block,'reason',btrim(p_reason),'action','project_access'));
END; $$;

DO $assert$
BEGIN
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='068_oa_attempt_lookup') THEN
  RAISE EXCEPTION '073 requires the 068 baseline';
 END IF;
 IF EXISTS(
  SELECT FROM (VALUES
   ('public.st_create_project(text,text)'::regprocedure::oid,'ed7ec1b0e0a09d05e249957786067a0e98e3c0934c12f0290c0a9c61426437bb'),
   ('public.st_claim_project(uuid)'::regprocedure::oid,'b05a14350b1e1946425805ad5391470e068cdae16f59d0042fdbe41d41f0ddd8'),
   ('public.st_claim_task(uuid)'::regprocedure::oid,'014311a5ee24caee0937217144aba6d8d164bf1019bdc786a4d92026859977d3'),
   ('public.st_assign_member(uuid,uuid,text)'::regprocedure::oid,'4ba5fb6c8ab709c1285e6f5bc7289a230a315a5a950074e14b0949c4f9016950'),
   ('public.st_review(uuid,text,text,integer,text)'::regprocedure::oid,'a09366d62d1a9eccdb986f5ba1e93c08292095f80f9aa19ea644e80e3f6a6412'),
   ('public.st_set_member_state(uuid,text,text)'::regprocedure::oid,'c3e065b99266de422fbaeeb3e7ac6b95fda5b82667d72d354c182fcb5f31b197'),
   ('public.st_set_project_block(uuid,uuid,boolean,text)'::regprocedure::oid,'5a2176bd14f2077bd54584389cdbbd9c254fd8dc6ccf4425aebd805110562d50')
  ) AS expected(fn,source_sha)
  LEFT JOIN pg_catalog.pg_proc p ON p.oid=expected.fn
  WHERE p.oid IS NULL
   OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>expected.source_sha
   OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
   OR NOT has_function_privilege('authenticated',p.oid,'execute')
   OR has_function_privilege('anon',p.oid,'execute')
   OR has_function_privilege('service_role',p.oid,'execute')
   OR EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
     WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '073 incompatible project function or ACL'; END IF;
END;
$assert$;

INSERT INTO public.st_schema_migrations(version) VALUES('073_project_claim_consistency') ON CONFLICT DO NOTHING;
COMMIT;
