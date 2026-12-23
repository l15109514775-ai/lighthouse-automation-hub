-- Keep (or restore) original RPC identities, owners, ACLs and second-based values.
-- Roll back any later st_subtitle_auto_decide changes first. Pause automatic
-- approval externally before reverting to the previous policy semantics.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
LOCK TABLE public.st_subtitle_auto_limits, public.st_subtitle_auto_policy IN SHARE ROW EXCLUSIVE MODE;
DO $state$
BEGIN
 IF NOT EXISTS(SELECT FROM public.st_schema_migrations WHERE version='068_oa_attempt_lookup') THEN
  RAISE EXCEPTION '069 prerequisite missing';
 END IF;
END
$state$;

DO $verify$
BEGIN
 IF EXISTS (
  SELECT FROM (VALUES
   ('public.st_subtitle_auto_policy_set(uuid,boolean,integer,integer)'::regprocedure::oid,'c3fbb225153805ebe7bd73bb2902d7d311ed2e6c0bb93f5a741f42b76abb9ed3',false),
   ('public.st_subtitle_auto_limits_set(boolean,integer,integer)'::regprocedure::oid,'b0205b484a56ccaaacb5cf75ff473dbf2e48df43ca67fcc9eedec3e397b675cd',false),
   ('public.st_subtitle_auto_policy_set_deleted(uuid,boolean)'::regprocedure::oid,'2260077648f55ac9e538c93f0c65183ed0d2a05b9a46d3065e46bdd5ba6b915d',false),
   ('public.st_subtitle_auto_decide(text,integer)'::regprocedure::oid,'0e8114e33ed39bb3f706ef3a66a6c131375420438e39bc5bd5ffc7cfd92601a3',true)
  ) x(fn,hash,allowed_anon)
  LEFT JOIN pg_proc p ON p.oid=x.fn
  WHERE p.oid IS NULL
     OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>x.hash
     OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
     OR p.prorettype<>'jsonb'::regtype OR p.provolatile<>'v' OR p.prokind<>'f'
     OR has_function_privilege('anon',p.oid,'execute') IS DISTINCT FROM x.allowed_anon
     OR NOT has_function_privilege('authenticated',p.oid,'execute')
     OR has_function_privilege('service_role',p.oid,'execute')
     OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '069 approval RPC definition or privileges changed'; END IF;
END
$verify$;

CREATE OR REPLACE FUNCTION public.st_subtitle_auto_policy_set(p_member uuid,p_enabled boolean,p_daily_jobs integer DEFAULT 2,p_daily_seconds integer DEFAULT 2400)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
 prev public.st_subtitle_auto_policy;
 op text;
 prior jsonb;
 current_value jsonb;
BEGIN
 IF NOT public.st_owner() THEN RAISE EXCEPTION '仅组长可设置自动审批策略' USING ERRCODE='42501'; END IF;
 IF p_member IS NULL OR p_enabled IS NULL OR p_daily_jobs IS NULL OR p_daily_seconds IS NULL
    OR p_daily_jobs NOT BETWEEN 0 AND 10 OR p_daily_seconds NOT BETWEEN 0 AND 7200
 THEN RAISE EXCEPTION '自动审批参数无效'; END IF;
 -- Serialise the first insert even when the member has no policy row yet.
 PERFORM 1 FROM public.st_members WHERE id=p_member AND state='active' FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION '成员不存在或已停用'; END IF;
 SELECT * INTO prev FROM public.st_subtitle_auto_policy WHERE member_id=p_member FOR UPDATE;
 IF FOUND THEN
  IF prev.deleted_at IS NOT NULL THEN RAISE EXCEPTION '请先从回收站恢复此成员的策略，再明确启用'; END IF;
  op:='UPDATE';
  prior:=jsonb_build_object('enabled',prev.enabled,'daily_jobs',prev.daily_jobs,'daily_seconds',prev.daily_seconds);
  UPDATE public.st_subtitle_auto_policy
    SET enabled=p_enabled,daily_jobs=p_daily_jobs,daily_seconds=p_daily_seconds,updated_at=now()
    WHERE member_id=p_member;
 ELSE
  op:='INSERT';
  INSERT INTO public.st_subtitle_auto_policy(member_id,enabled,daily_jobs,daily_seconds,updated_at)
    VALUES(p_member,p_enabled,p_daily_jobs,p_daily_seconds,now());
 END IF;
 current_value:=jsonb_build_object('enabled',p_enabled,'daily_jobs',p_daily_jobs,'daily_seconds',p_daily_seconds);
 INSERT INTO public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
 VALUES(auth.uid(),session_user,'st_subtitle_auto_policy',p_member::text,op,
        current_value || jsonb_build_object('before',prior,'after',current_value));
 RETURN current_value || jsonb_build_object('member_id',p_member);
END;
$$;

CREATE OR REPLACE FUNCTION public.st_subtitle_auto_limits_set(p_enabled boolean,p_daily_jobs integer,p_daily_seconds integer)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
 prev public.st_subtitle_auto_limits;
 current_value jsonb;
BEGIN
 IF NOT public.st_owner() THEN RAISE EXCEPTION '仅组长可设置自动审批限额' USING ERRCODE='42501'; END IF;
 IF p_enabled IS NULL OR p_daily_jobs IS NULL OR p_daily_seconds IS NULL
    OR p_daily_jobs NOT BETWEEN 0 AND 50 OR p_daily_seconds NOT BETWEEN 0 AND 86400
 THEN RAISE EXCEPTION '自动审批参数无效'; END IF;
 SELECT * INTO STRICT prev FROM public.st_subtitle_auto_limits WHERE id=1 FOR UPDATE;
 UPDATE public.st_subtitle_auto_limits SET enabled=p_enabled,daily_jobs=p_daily_jobs,
  daily_seconds=p_daily_seconds,updated_at=now() WHERE id=1;
 current_value:=jsonb_build_object('enabled',p_enabled,'daily_jobs',p_daily_jobs,'daily_seconds',p_daily_seconds);
 INSERT INTO public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
 VALUES(auth.uid(),session_user,'st_subtitle_auto_limits','1','UPDATE',
        jsonb_build_object('before',jsonb_build_object('enabled',prev.enabled,
                           'daily_jobs',prev.daily_jobs,'daily_seconds',prev.daily_seconds),'after',current_value));
 RETURN current_value;
END;
$$;

CREATE OR REPLACE FUNCTION public.st_subtitle_auto_policy_set_deleted(p_member uuid,p_deleted boolean)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
DECLARE p public.st_subtitle_auto_policy;
BEGIN
 IF NOT public.st_owner() THEN RAISE EXCEPTION '只有组长可以删除或恢复自动审批白名单' USING ERRCODE='42501'; END IF;
 IF p_member IS NULL OR p_deleted IS NULL THEN RAISE EXCEPTION '白名单参数无效'; END IF;
 SELECT * INTO p FROM public.st_subtitle_auto_policy WHERE member_id=p_member FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION '白名单记录不存在'; END IF;
 IF (p.deleted_at IS NOT NULL)=p_deleted AND NOT (p_deleted AND p.enabled) THEN
  RETURN jsonb_build_object('member_id',p_member,'deleted',p_deleted);
 END IF;
 UPDATE public.st_subtitle_auto_policy
    SET enabled=false,
        deleted_at=CASE WHEN p_deleted THEN coalesce(p.deleted_at,clock_timestamp()) END,
        deleted_by=CASE WHEN p_deleted THEN coalesce(p.deleted_by,public.st_actor()) END,
        updated_at=clock_timestamp()
    WHERE member_id=p_member;
 INSERT INTO public.st_audit_events(actor_subject,database_role,entity_table,entity_id,operation,metadata)
 VALUES(auth.uid(),session_user,'st_subtitle_auto_policy',p_member::text,'UPDATE',
        jsonb_build_object('action',CASE WHEN p_deleted THEN 'soft_delete' ELSE 'restore' END,
            'before',jsonb_build_object('enabled',p.enabled,'deleted',p.deleted_at IS NOT NULL),
            'after',jsonb_build_object('enabled',false,'deleted',p_deleted)));
 RETURN jsonb_build_object('member_id',p_member,'deleted',p_deleted);
END;
$$;

CREATE OR REPLACE FUNCTION public.st_subtitle_auto_decide(p_key text,p_limit integer DEFAULT 5)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE w public.st_cloud_workers; lim public.st_subtitle_auto_limits; r public.st_subtitle_requests;
 bot uuid; proj uuid; task uuid; j uuid; n integer:=0; approved jsonb:='[]'::jsonb; queued jsonb;
 today date:=(now() AT TIME ZONE 'Asia/Shanghai')::date;
 pol public.st_subtitle_auto_policy; used_jobs integer; used_seconds integer; valid boolean; title text;
BEGIN
 IF p_key IS NULL OR p_key !~ '^[0-9a-f]{64}$' THEN RAISE EXCEPTION '云执行身份无效' USING ERRCODE='42501'; END IF;
 SELECT * INTO w FROM public.st_cloud_workers WHERE key_hash=encode(sha256(convert_to(p_key,'UTF8')),'hex') AND public.st_worker_valid(id);
 IF w.id IS NULL THEN RAISE EXCEPTION '云执行身份无效或已过期' USING ERRCODE='42501'; END IF;
 IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10 THEN RAISE EXCEPTION '自动审批批量无效'; END IF;
 SELECT * INTO lim FROM public.st_subtitle_auto_limits WHERE id=1 FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION '自动审批总限额不存在'; END IF;
 IF NOT lim.enabled THEN
  RETURN jsonb_build_object('state','disabled','approved','[]'::jsonb,'queued','[]'::jsonb);
 END IF;
 SELECT id INTO bot FROM public.st_members WHERE auth_subject='bot:subtitle-auto' AND state='active';
 IF bot IS NULL THEN RAISE EXCEPTION '自动审批机器人身份缺失'; END IF;
 IF (SELECT count(*) FROM public.st_subtitle_auto_runs WHERE decided_at::date=today) >= lim.daily_jobs THEN
  RETURN jsonb_build_object('state','daily_jobs_exhausted','approved','[]'::jsonb,'queued','[]'::jsonb);
 END IF;
 IF (SELECT coalesce(sum(seconds),0) FROM public.st_subtitle_auto_runs WHERE decided_at::date=today) >= lim.daily_seconds THEN
  RETURN jsonb_build_object('state','daily_seconds_exhausted','approved','[]'::jsonb,'queued','[]'::jsonb);
 END IF;
 FOR r IN SELECT * FROM public.st_subtitle_requests
  WHERE state='pending' AND job_id IS NULL AND deleted_at IS NULL AND sources IS NOT NULL
  ORDER BY created_at LIMIT p_limit LOOP
  IF n>=p_limit THEN EXIT; END IF;
  -- Claim only while this membership and policy stay active. A concurrent
  -- revocation either precedes this check or waits for the transaction.
  SELECT p.* INTO pol FROM public.st_members m
    JOIN public.st_subtitle_auto_policy p ON p.member_id=m.id
    WHERE m.id=r.requested_by AND m.state='active' AND p.deleted_at IS NULL AND p.enabled
    FOR SHARE OF m,p;
  IF NOT FOUND THEN CONTINUE; END IF;
  SELECT count(*),coalesce(sum(seconds),0) INTO used_jobs,used_seconds
   FROM public.st_subtitle_auto_runs WHERE member_id=r.requested_by AND decided_at::date=today;
  IF used_jobs>=pol.daily_jobs OR used_seconds+r.declared_seconds>pol.daily_seconds THEN CONTINUE; END IF;
  valid:=true;
  BEGIN
   PERFORM public.st_subtitle_source_check(r.id,r.sources);
  EXCEPTION WHEN OTHERS THEN
   valid:=false;
  END;
  IF NOT valid THEN CONTINUE; END IF;
  IF (SELECT count(*) FROM public.st_subtitle_auto_runs WHERE decided_at::date=today)>=lim.daily_jobs
   OR (SELECT coalesce(sum(seconds),0) FROM public.st_subtitle_auto_runs WHERE decided_at::date=today)+r.declared_seconds>lim.daily_seconds
  THEN EXIT; END IF;
  title:=btrim(r.stream_title)||'｜'||btrim(r.timestamp_label)||'｜AI字幕初稿';
  INSERT INTO public.st_projects(title,description,state,created_by)
  VALUES(title,'成员登记，自动审批的云端 AI 初稿；需人工听校。','active',bot) RETURNING id INTO proj;
  INSERT INTO public.st_tasks(project_id,title,description,kind,origin,state,created_by)
  VALUES(proj,title,'自动审批创建','translate','bot','open',bot) RETURNING id INTO task;
  INSERT INTO public.st_project_members(project_id,member_id,role)
  VALUES(proj,r.requested_by,'contributor') ON CONFLICT DO NOTHING;
  j:=gen_random_uuid();
  INSERT INTO public.st_cloud_jobs(id,project_id,task_id,requested_by,worker_id,file_name,mime_type,byte_size,sha256,
   max_video_seconds,max_text_requests,max_secondary_requests,max_openai_requests,sources,source_expires_at,state,stage)
  VALUES(j,proj,task,r.requested_by,w.id,r.file_name,r.mime_type,r.byte_size,r.sha256,
   least(r.declared_seconds,1200),400,40,10,r.sources,now()+interval '23 hours','queued','自动审批通过，等待执行器领取');
  UPDATE public.st_subtitle_requests SET state='approved',job_id=j,reviewed_by=bot,reviewed_at=now(),
   review_note='自动审批（策略）',updated_at=now() WHERE id=r.id;
  INSERT INTO public.st_subtitle_notifications(request_id,event) VALUES(r.id,'approved') ON CONFLICT DO NOTHING;
  INSERT INTO public.st_subtitle_auto_runs(request_id,member_id,job_id,seconds)
  VALUES(r.id,r.requested_by,j,r.declared_seconds);
  approved:=approved||jsonb_build_object('request_id',r.id,'job_id',j);
  n:=n+1;
 END LOOP;
 SELECT coalesce(jsonb_agg(id ORDER BY created_at),'[]'::jsonb) INTO queued
  FROM public.st_cloud_jobs WHERE worker_id=w.id AND state='queued' AND source_expires_at>now();
 RETURN jsonb_build_object('state','ok','approved',approved,'queued',queued,
  'limits',jsonb_build_object('daily_jobs',lim.daily_jobs,'daily_seconds',lim.daily_seconds));
END; $$;

DO $verify$
BEGIN
 IF EXISTS (
  SELECT FROM (VALUES
   ('public.st_subtitle_auto_policy_set(uuid,boolean,integer,integer)'::regprocedure::oid,'7affd42d7ead28eb2238982d3bacb14c0a97391bcbcc3357148ee580eb68442a',false),
   ('public.st_subtitle_auto_limits_set(boolean,integer,integer)'::regprocedure::oid,'ba493ad816c9bab67d5aaf3da27355d6f5ccf6e7f9bac2e4418222b0c0a8c9b5',false),
   ('public.st_subtitle_auto_policy_set_deleted(uuid,boolean)'::regprocedure::oid,'4b70b971a15ff041cf1c21e370a3bc7d7b605d8e34a478c7a85b252021e92571',false),
   ('public.st_subtitle_auto_decide(text,integer)'::regprocedure::oid,'d34b132f963216f8b724c7474990a2b69866130241d3596ad24b00d1ec6676a0',true)
  ) x(fn,hash,allowed_anon)
  LEFT JOIN pg_proc p ON p.oid=x.fn
  WHERE p.oid IS NULL
     OR encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')<>x.hash
     OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog']
     OR p.prorettype<>'jsonb'::regtype OR p.provolatile<>'v' OR p.prokind<>'f'
     OR has_function_privilege('anon',p.oid,'execute') IS DISTINCT FROM x.allowed_anon
     OR NOT has_function_privilege('authenticated',p.oid,'execute')
     OR has_function_privilege('service_role',p.oid,'execute')
     OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '069 approval RPC definition or privileges changed'; END IF;
END
$verify$;
INSERT INTO public.st_schema_migrations(version) VALUES ('069_subtitle_approval_policy') ON CONFLICT DO NOTHING;
COMMIT;
