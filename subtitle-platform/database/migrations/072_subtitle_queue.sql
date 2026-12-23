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
-- Reject a historical collision rather than deduplicating business data.
CREATE UNIQUE INDEX st_subtitle_auto_runs_request_once ON public.st_subtitle_auto_runs(request_id);

CREATE OR REPLACE FUNCTION public.st_subtitle_auto_decide(p_key text,p_limit integer DEFAULT 5)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $queue$
DECLARE
 w public.st_cloud_workers;
 lim public.st_subtitle_auto_limits;
 pol public.st_subtitle_auto_policy;
 r public.st_subtitle_requests;
 bot uuid;
 proj uuid;
 task uuid;
 job uuid;
 title text;
 day_start timestamptz;
 day_end timestamptz;
 deadline timestamptz;
 admitted_at timestamptz;
 used_jobs bigint;
 used_seconds bigint;
 global_jobs bigint;
 global_seconds bigint;
 slots_left integer;
 approved jsonb:='[]'::jsonb;
 queued jsonb:='[]'::jsonb;
 decision text:='ok';
 invalid_sources integer:=0;
BEGIN
 IF p_key IS NULL OR p_key !~ '^[0-9a-f]{64}$' THEN
  RAISE EXCEPTION '云执行身份无效' USING ERRCODE='42501';
 END IF;
 SELECT * INTO w FROM public.st_cloud_workers
  WHERE key_hash=encode(sha256(convert_to(p_key,'UTF8')),'hex')
    AND deleted_at IS NULL AND public.st_worker_valid(id) FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '云执行身份无效或已过期' USING ERRCODE='42501'; END IF;
 IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10 THEN RAISE EXCEPTION '自动审批批量无效'; END IF;

 -- Admission must see the previous lock holder's committed quota usage.
 -- A long-lived REPEATABLE READ snapshot cannot provide this guarantee.
 IF current_setting('transaction_isolation')='repeatable read' THEN
  RAISE EXCEPTION '自动审批需要最新的额度快照' USING ERRCODE='25000';
 END IF;
 SELECT * INTO lim FROM public.st_subtitle_auto_limits WHERE id=1 FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION '自动审批总限额不存在'; END IF;
 IF NOT lim.enabled THEN
  RETURN jsonb_build_object('state','disabled','approved',approved,'queued',queued);
 END IF;
 SELECT id INTO bot FROM public.st_members WHERE auth_subject='bot:subtitle-auto' AND state='active' FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION '自动审批机器人身份缺失'; END IF;

 -- Already authorised work consumes worker capacity, not another admission.
 -- A legacy job reusing an applicant's original links cannot extend their life.
 -- Owner-refreshed links have their own source_expires_at and are never minted here.
 SELECT coalesce(jsonb_agg(old.id ORDER BY old.created_at,old.id),'[]'::jsonb)
 INTO queued FROM (
  SELECT j.id,j.created_at FROM public.st_cloud_jobs j
  JOIN public.st_tasks t ON t.id=j.task_id AND t.project_id=j.project_id
  JOIN public.st_projects project ON project.id=t.project_id
  JOIN public.st_members m ON m.id=j.requested_by AND m.state='active'
  LEFT JOIN public.st_subtitle_requests req ON req.job_id=j.id
  WHERE j.worker_id=w.id AND j.state='queued' AND j.deleted_at IS NULL
    AND j.lease_id IS NULL AND j.sources IS NOT NULL AND j.source_expires_at>clock_timestamp()
    AND t.state='open' AND t.deleted_at IS NULL
    AND project.state='active' AND project.deleted_at IS NULL
    AND req.deleted_at IS NULL
    AND (req.id IS NULL OR req.sources IS DISTINCT FROM j.sources
         OR least(req.created_at+interval '23 hours',req.upload_until-interval '1 hour')>clock_timestamp())
    AND NOT EXISTS (SELECT FROM public.st_cloud_request_reservations charge WHERE charge.job_id=j.id)
  ORDER BY j.created_at,j.id LIMIT greatest(w.max_jobs-w.claimed_jobs,0)
 ) old;
 slots_left:=w.max_jobs-w.claimed_jobs-jsonb_array_length(queued);

 day_start:=date_trunc('day',clock_timestamp() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai';
 day_end:=day_start+interval '24 hours';
 SELECT count(*),coalesce(sum(seconds),0) INTO global_jobs,global_seconds
  FROM public.st_subtitle_auto_runs WHERE decided_at>=day_start AND decided_at<day_end;
 IF global_jobs>=lim.daily_jobs THEN decision:='daily_jobs_exhausted';
 ELSIF global_seconds>=lim.daily_seconds THEN decision:='daily_seconds_exhausted';
 ELSIF slots_left<=0 THEN decision:='worker_jobs_exhausted';
 END IF;
 IF decision<>'ok' THEN
  RETURN jsonb_build_object('state',decision,'approved',approved,'queued',queued);
 END IF;

 -- The cap is on successful approvals. Scan only the live intake window.
 -- Manual approval and withdrawal take the same request lock.
 FOR r IN
  SELECT req.* FROM public.st_subtitle_requests req
   JOIN public.st_members applicant ON applicant.id=req.requested_by AND applicant.state='active'
   JOIN public.st_subtitle_auto_policy policy ON policy.member_id=applicant.id
     AND policy.enabled AND policy.deleted_at IS NULL
   WHERE req.state='pending' AND req.job_id IS NULL AND req.deleted_at IS NULL
    AND req.sources IS NOT NULL AND req.created_at>statement_timestamp()-interval '23 hours'
    AND req.upload_until>statement_timestamp()+interval '1 hour'
    AND NOT EXISTS (SELECT FROM public.st_subtitle_auto_runs ar WHERE ar.request_id=req.id)
   ORDER BY req.created_at,req.id FOR UPDATE OF req SKIP LOCKED
 LOOP
  IF jsonb_array_length(approved)>=p_limit OR slots_left<=0 OR global_jobs>=lim.daily_jobs
    OR global_seconds>=lim.daily_seconds OR clock_timestamp()>=day_end THEN EXIT; END IF;
  IF global_seconds+r.declared_seconds>lim.daily_seconds THEN CONTINUE; END IF;
  SELECT p.* INTO pol FROM public.st_members m JOIN public.st_subtitle_auto_policy p ON p.member_id=m.id
   WHERE m.id=r.requested_by AND m.state='active' AND p.deleted_at IS NULL AND p.enabled
   FOR SHARE OF m,p;
  IF NOT FOUND THEN CONTINUE; END IF;
  SELECT count(*),coalesce(sum(seconds),0) INTO used_jobs,used_seconds
   FROM public.st_subtitle_auto_runs
   WHERE member_id=r.requested_by AND decided_at>=day_start AND decided_at<day_end;
  IF used_jobs>=pol.daily_jobs OR used_seconds+r.declared_seconds>pol.daily_seconds THEN CONTINUE; END IF;
  -- Web upload signs each part for 24h after request creation. Reserve one
  -- hour from that earliest bound. Never infer a new expiry from approval.
  deadline:=least(r.created_at+interval '23 hours',r.upload_until-interval '1 hour');
  BEGIN
   PERFORM public.st_subtitle_source_check(r.id,r.sources);
  EXCEPTION WHEN raise_exception OR invalid_text_representation OR numeric_value_out_of_range THEN
   invalid_sources:=invalid_sources+1;
   CONTINUE;
  END;
  IF deadline<=clock_timestamp() THEN CONTINUE; END IF;
  title:=btrim(r.stream_title)||'｜'||btrim(r.timestamp_label)||'｜AI字幕初稿';
  INSERT INTO public.st_projects(title,description,state,created_by)
   VALUES(title,'成员登记，自动审批的云端 AI 初稿；需人工听校。','active',bot) RETURNING id INTO proj;
  INSERT INTO public.st_tasks(project_id,title,description,kind,origin,state,created_by)
   VALUES(proj,title,'自动审批创建','translate','bot','open',bot) RETURNING id INTO task;
  INSERT INTO public.st_project_members(project_id,member_id,role)
   VALUES(proj,r.requested_by,'contributor') ON CONFLICT DO NOTHING;
  job:=gen_random_uuid();
  INSERT INTO public.st_cloud_jobs(id,project_id,task_id,requested_by,worker_id,file_name,mime_type,byte_size,sha256,
   max_video_seconds,max_text_requests,max_secondary_requests,max_openai_requests,sources,source_expires_at,state,stage)
   VALUES(job,proj,task,r.requested_by,w.id,r.file_name,r.mime_type,r.byte_size,r.sha256,
    least(r.declared_seconds,1200),400,40,10,r.sources,deadline,'queued','自动审批通过，等待执行器领取');
  UPDATE public.st_subtitle_requests SET state='approved',job_id=job,reviewed_by=bot,reviewed_at=clock_timestamp(),
    review_note='自动审批（策略）',updated_at=clock_timestamp()
   WHERE id=r.id AND state='pending' AND job_id IS NULL AND deleted_at IS NULL;
  IF NOT FOUND THEN RAISE EXCEPTION '申请状态已改变' USING ERRCODE='40001'; END IF;
  INSERT INTO public.st_subtitle_notifications(request_id,event) VALUES(r.id,'approved') ON CONFLICT DO NOTHING;
  admitted_at:=clock_timestamp();
  IF admitted_at<day_start OR admitted_at>=least(day_end,deadline,w.expires_at) THEN
   RAISE EXCEPTION '自动审批时间边界已改变，请在下个周期重新核对' USING ERRCODE='40001';
  END IF;
  INSERT INTO public.st_subtitle_auto_runs(request_id,member_id,job_id,seconds,decided_at)
   VALUES(r.id,r.requested_by,job,r.declared_seconds,admitted_at);
  approved:=approved||jsonb_build_array(jsonb_build_object('request_id',r.id,'job_id',job));
  queued:=queued||jsonb_build_array(job);
  global_jobs:=global_jobs+1;
  global_seconds:=global_seconds+r.declared_seconds;
  slots_left:=slots_left-1;
 END LOOP;
 RETURN jsonb_build_object('state',decision,'approved',approved,'queued',queued,'invalid_sources',invalid_sources,
  'limits',jsonb_build_object('daily_jobs',lim.daily_jobs,'daily_seconds',lim.daily_seconds));
END;
$queue$;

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
INSERT INTO public.st_schema_migrations(version) VALUES ('072_subtitle_queue') ON CONFLICT DO NOTHING;
COMMIT;
