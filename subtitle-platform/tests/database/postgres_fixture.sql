-- Only for the private, disposable concurrency-test cluster. No network calls.
INSERT INTO public.st_members(auth_subject,display_name) VALUES ('fixture-a','Fixture contributor');
INSERT INTO public.st_member_roles(member_id,role_code)
SELECT id,'contributor' FROM public.st_members WHERE auth_subject='fixture-a';
CREATE TABLE public.fixture_queue(
    worker_key text NOT NULL, request_id uuid PRIMARY KEY, oa_key text NOT NULL DEFAULT gen_random_uuid()::text
);
REVOKE ALL ON public.fixture_queue FROM PUBLIC, anon, authenticated, service_role;
DO $fixture$
DECLARE
    applicant uuid;
    worker text;
    req uuid;
    part text;
BEGIN
    SELECT id INTO STRICT applicant FROM public.st_members WHERE auth_subject='fixture-a';
    PERFORM set_config('request.jwt.claim.sub','fixture-owner',true);
    worker := public.st_cloud_worker_create('Offline queue fixture')->>'key';
    PERFORM public.st_subtitle_auto_limits_set(true,2,2400);
    PERFORM public.st_subtitle_auto_policy_set(applicant,true,2,2400);

    PERFORM set_config('request.jwt.claim.sub','fixture-a',true);
    req := (public.st_subtitle_request_prepare(
        'Synthetic replay','20:00','','fixture.mp4','video/mp4',1500,repeat('0',64),50
    )->>'request_id')::uuid;
    part := 'requests/' || req || '/part-0000';
    INSERT INTO storage.objects(bucket_id,name,owner_id,metadata)
    VALUES ('subtitle-inputs',part,'fixture-a','{"size":1500,"mimetype":"video/mp4"}');
    -- Migration 039 validates this placeholder as text. There is no fetch.
    PERFORM public.st_subtitle_request_submit(req,jsonb_build_array(jsonb_build_object(
        'path',part,'byte_size',1500,
        'url','https://example-env.api.tcloudbasegateway.com/v1/storages/object/sign/subtitle-inputs/' || part || '?fixture'
    )));
    INSERT INTO public.fixture_queue(worker_key,request_id) VALUES(worker,req);
END
$fixture$;

DO $fixture$
DECLARE
    contributor uuid;
    project uuid;
    task uuid;
    draft uuid := gen_random_uuid();
    saved uuid := gen_random_uuid();
    oa text;
    preview bytea := decode('ffd8ff' || repeat('ab',1100) || 'ffd9','hex');
BEGIN
    SELECT id INTO STRICT contributor FROM public.st_members WHERE auth_subject='fixture-a';
    SELECT oa_key INTO STRICT oa FROM public.fixture_queue;
    INSERT INTO public.st_draft_worker_auth(hash) VALUES(encode(sha256(convert_to(oa,'UTF8')),'hex'));
    PERFORM set_config('request.jwt.claim.sub','fixture-owner',true);
    PERFORM public.st_publication_permission_set(contributor,'publish',true);
    PERFORM public.st_publication_permission_set(contributor,'dynamic',true);
    project := public.st_create_project('Fixture work','');
    task := public.st_create_task(project,'Fixture translation','','translate');
    PERFORM set_config('request.jwt.claim.sub','fixture-a',true);
    PERFORM public.st_claim_task(task);
    PERFORM public.st_dynamic_send(gen_random_uuid(),'Synthetic dynamic','[]');

    INSERT INTO public.st_tasks(project_id,title,kind,state,created_by)
    VALUES(project,'Fixture review','publish','submitted',contributor) RETURNING id INTO task;
    INSERT INTO public.st_claims(project_id,task_id,member_id,claimed_at)
    VALUES(project,task,contributor,now()-interval '1 hour');
    INSERT INTO public.st_uploads(id,task_id,project_id,member_id,file_name,object_path,mime_type,
                                  byte_size,sha256,created_at)
    VALUES(draft,task,project,contributor,'fixture.mp4',draft::text,'video/mp4',
           1500,repeat('a',64),now()-interval '30 minutes');
    INSERT INTO public.st_project_drafts(id,task_id,member_id,title,description,source_url,state,attempt)
    VALUES(draft,task,contributor,'Example','Example','https://example.invalid/sample','saved',saved);
    PERFORM public.st_submission_worker(oa,'preview',saved,draft,encode(preview,'base64'));
    PERFORM public.st_submission_review(draft,encode(sha256(preview),'hex'));
END
$fixture$;
