-- 072. Apply between poll cycles. No current or historical job is rewritten.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
SET LOCAL search_path=pg_catalog;
LOCK TABLE public.st_subtitle_auto_limits, public.st_subtitle_auto_runs IN EXCLUSIVE MODE;
DO $verify$
DECLARE
 oid_target oid:='public.st_subtitle_auto_decide(text,integer)'::regprocedure;
BEGIN
 IF NOT EXISTS(
  SELECT FROM pg_proc p
  WHERE p.oid=oid_target AND p.prosecdef AND p.prokind='f' AND p.provolatile='v'
   AND p.prorettype='jsonb'::regtype AND p.proconfig=ARRAY['search_path=pg_catalog']
   AND encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')='079d1577cdc8f2578abc4593ae1ded0619185bb83e3868db19445d2e87901a3f'
   AND has_function_privilege('anon',p.oid,'execute')
   AND has_function_privilege('authenticated',p.oid,'execute')
   AND NOT has_function_privilege('service_role',p.oid,'execute')
   AND NOT EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                  WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '072 unexpected queue RPC definition or ACL'; END IF;
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='069_subtitle_approval_policy') THEN
  RAISE EXCEPTION '072 requires 069';
 END IF;
 IF NOT EXISTS(
  SELECT FROM pg_index i
  WHERE i.indexrelid=to_regclass('public.st_subtitle_auto_runs_request_once')
   AND i.indrelid='public.st_subtitle_auto_runs'::regclass AND i.indisvalid
   AND i.indisunique AND i.indisready AND i.indisprimary=false
   AND pg_get_indexdef(i.indexrelid)='CREATE UNIQUE INDEX st_subtitle_auto_runs_request_once ON public.st_subtitle_auto_runs USING btree (request_id)'
 ) THEN RAISE EXCEPTION '072 unexpected approval index'; END IF;
END
$verify$;
DO $guard$
BEGIN
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='072_subtitle_queue') THEN
  RAISE EXCEPTION '072 was not applied';
 END IF;
END
$guard$;
DROP INDEX public.st_subtitle_auto_runs_request_once;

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
DECLARE
 oid_target oid:='public.st_subtitle_auto_decide(text,integer)'::regprocedure;
BEGIN
 IF NOT EXISTS(
  SELECT FROM pg_proc p
  WHERE p.oid=oid_target AND p.prosecdef AND p.prokind='f' AND p.provolatile='v'
   AND p.prorettype='jsonb'::regtype AND p.proconfig=ARRAY['search_path=pg_catalog']
   AND encode(sha256(convert_to(replace(p.prosrc,chr(13),''),'UTF8')),'hex')='d34b132f963216f8b724c7474990a2b69866130241d3596ad24b00d1ec6676a0'
   AND has_function_privilege('anon',p.oid,'execute')
   AND has_function_privilege('authenticated',p.oid,'execute')
   AND NOT has_function_privilege('service_role',p.oid,'execute')
   AND NOT EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                  WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
 ) THEN RAISE EXCEPTION '072 unexpected queue RPC definition or ACL'; END IF;
 IF NOT EXISTS (SELECT FROM public.st_schema_migrations WHERE version='069_subtitle_approval_policy') THEN
  RAISE EXCEPTION '072 requires 069';
 END IF;
 IF to_regclass('public.st_subtitle_auto_runs_request_once') IS NOT NULL THEN
  RAISE EXCEPTION '072 unexpected prior index';
 END IF;
END
$verify$;
INSERT INTO public.st_schema_migrations(version) VALUES ('072r_subtitle_queue_rollback') ON CONFLICT DO NOTHING;
COMMIT;
