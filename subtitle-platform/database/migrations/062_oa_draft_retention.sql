BEGIN;
SET LOCAL lock_timeout='5s';
ALTER TABLE public.st_source_retention DROP CONSTRAINT st_source_retention_source_kind_check;
ALTER TABLE public.st_source_retention ADD CONSTRAINT st_source_retention_source_kind_check CHECK(source_kind IN ('request','job','oa_draft'));
CREATE FUNCTION public.st_oa_draft_retention() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
 IF NEW.state='saved' THEN
  INSERT INTO public.st_source_retention(source_kind,source_id,uploaded_at,delete_after)
  VALUES('oa_draft',NEW.id,clock_timestamp(),clock_timestamp()+interval '7 days')
  ON CONFLICT(source_kind,source_id) DO NOTHING;
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.st_oa_draft_retention() FROM public,anon,authenticated,service_role;
CREATE TRIGGER st_oa_draft_retention AFTER INSERT OR UPDATE OF state ON public.st_project_drafts
 FOR EACH ROW EXECUTE FUNCTION public.st_oa_draft_retention();
INSERT INTO public.st_source_retention(source_kind,source_id,uploaded_at,delete_after)
 SELECT 'oa_draft',id,updated_at,updated_at+interval '7 days' FROM public.st_project_drafts WHERE state='saved'
 ON CONFLICT(source_kind,source_id) DO NOTHING;
CREATE OR REPLACE FUNCTION public.st_purge_inventory(p_kind text, p_target uuid)
 RETURNS TABLE(object_id uuid, bucket_id text, name text, created_at timestamp with time zone)
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
 SELECT DISTINCT o.id,o.bucket_id,o.name,o.created_at FROM storage.objects o WHERE
 (o.bucket_id='subtitle-inputs' AND EXISTS(
  SELECT 1 FROM public.st_source_retention s WHERE
   ((p_kind='source' AND s.id=p_target) OR
    (s.source_kind='job' AND EXISTS(SELECT 1 FROM public.st_cloud_jobs j WHERE j.id=s.source_id AND public.st_purge_matches(p_kind,p_target,j.project_id,j.task_id))) OR
    (s.source_kind='request' AND EXISTS(SELECT 1 FROM public.st_subtitle_requests r JOIN public.st_cloud_jobs j ON j.id=r.job_id WHERE r.id=s.source_id AND public.st_purge_matches(p_kind,p_target,j.project_id,j.task_id))))
   AND o.name ~ ('^'||CASE s.source_kind WHEN 'request' THEN 'requests/' ELSE '' END||s.source_id::text||'/part-[0-9]{4}$')))
 OR (p_kind<>'source' AND o.bucket_id='subtitle-deliveries' AND (
  EXISTS(SELECT 1 FROM public.st_uploads u WHERE public.st_purge_matches(p_kind,p_target,u.project_id,u.task_id)
   AND (o.name=u.object_path OR (u.chunk_size IS NOT NULL AND left(o.name,length(u.object_path)+1)=u.object_path||'/' AND substr(o.name,length(u.object_path)+2) ~ '^part-[0-9]{4}$')))
  OR EXISTS(SELECT 1 FROM public.st_artifacts a WHERE a.project_id=CASE WHEN p_kind='project' THEN p_target ELSE a.project_id END
   AND (p_kind='project' OR EXISTS(SELECT 1 FROM public.st_deliveries d WHERE d.artifact_id=a.id AND d.task_id=p_target))
   AND (o.name=a.object_path OR EXISTS(SELECT 1 FROM jsonb_array_elements(coalesce(a.parts,'[]'::jsonb)) part WHERE part->>'path'=o.name)))))

 UNION
 SELECT o.id,o.bucket_id,o.name,o.created_at
 FROM public.st_source_retention s
 JOIN public.st_project_drafts d ON d.id=s.source_id
 JOIN public.st_uploads u ON u.id=d.id
 JOIN storage.objects o ON o.bucket_id='subtitle-deliveries'
  AND (o.name=u.object_path OR (u.chunk_size IS NOT NULL
   AND left(o.name,length(u.object_path)+1)=u.object_path||'/'
   AND substr(o.name,length(u.object_path)+2) ~ '^part-[0-9]{4}$'))
 WHERE p_kind='source' AND s.id=p_target AND s.source_kind='oa_draft'
$function$
;
CREATE OR REPLACE FUNCTION public.st_purge_busy(p_kind text, p_target uuid)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'pg_catalog'
AS $function$
 SELECT EXISTS(SELECT 1 FROM public.st_cloud_jobs j WHERE
 (public.st_purge_matches(p_kind,p_target,j.project_id,j.task_id) OR
  (p_kind='source' AND EXISTS(SELECT 1 FROM public.st_source_retention s WHERE s.id=p_target AND
   ((s.source_kind='job' AND s.source_id=j.id) OR (s.source_kind='request' AND EXISTS(SELECT 1 FROM public.st_subtitle_requests r WHERE r.id=s.source_id AND r.job_id=j.id))))))
 AND (j.state IN ('running','waiting_reconciliation') OR (j.lease_until IS NOT NULL AND j.lease_until>now())))

 OR EXISTS(SELECT 1 FROM public.st_source_retention s
 JOIN public.st_project_drafts d ON d.id=s.source_id
 WHERE p_kind='source' AND s.id=p_target AND s.source_kind='oa_draft'
 AND d.state<>'saved')
$function$
;
INSERT INTO public.st_schema_migrations(version) VALUES('062_oa_draft_retention');
COMMIT;
