BEGIN IMMEDIATE;
CREATE INDEX IF NOT EXISTS jobs_kind_state_updated ON jobs(job_type,state,updated_at);
CREATE INDEX IF NOT EXISTS audit_by_target_action ON audit(target,action,seq);
CREATE TABLE IF NOT EXISTS delivery_history (
    seq INTEGER PRIMARY KEY,
    occurred_at INTEGER NOT NULL,
    job_id TEXT NOT NULL,
    entity TEXT NOT NULL,
    previous_state TEXT,
    current_state TEXT NOT NULL,
    stage TEXT,
    attempt INTEGER,
    error_code TEXT,
    external_id TEXT
);
CREATE INDEX IF NOT EXISTS delivery_history_job ON delivery_history(job_id,seq);

-- A transaction that fails or loses a race cannot leave a separate audit event.
CREATE TRIGGER IF NOT EXISTS delivery_job_transition
AFTER UPDATE OF state,stage,external_publish_id ON jobs
WHEN (OLD.state IS NOT NEW.state OR OLD.stage IS NOT NEW.stage
      OR OLD.external_publish_id IS NOT NEW.external_publish_id)
    AND (NEW.source_platform IN ('x','youtube','machine_model')
         OR NEW.job_type IN ('rss_track_check_v2','tweet_machine_publish','replay_part_lookup_v5'))
BEGIN
    INSERT INTO delivery_history(occurred_at,job_id,entity,previous_state,current_state,stage,attempt,error_code,external_id)
    VALUES(unixepoch(),NEW.job_id,'job',OLD.state,NEW.state,NEW.stage,NEW.attempts,NEW.error_code,NEW.external_publish_id);
END;
CREATE TRIGGER IF NOT EXISTS delivery_publication_created
AFTER INSERT ON publications
BEGIN
    INSERT INTO delivery_history(occurred_at,job_id,entity,current_state,external_id)
    VALUES(unixepoch(),NEW.job_id,'publication',NEW.state,NEW.external_id);
END;
CREATE TRIGGER IF NOT EXISTS delivery_publication_transition
AFTER UPDATE OF state,external_id ON publications
WHEN OLD.state IS NOT NEW.state OR OLD.external_id IS NOT NEW.external_id
BEGIN
    INSERT INTO delivery_history(occurred_at,job_id,entity,previous_state,current_state,external_id)
    VALUES(unixepoch(),NEW.job_id,'publication',OLD.state,NEW.state,NEW.external_id);
END;
CREATE TRIGGER IF NOT EXISTS delivery_confirmed_receipt_guard
BEFORE UPDATE OF state,external_id,job_id ON publications
WHEN OLD.state='completed' AND OLD.external_id IS NOT NULL AND (
    NEW.state NOT IN ('completed','owner_deleted') OR NEW.external_id IS NOT OLD.external_id
    OR NEW.job_id IS NOT OLD.job_id)
BEGIN
    SELECT RAISE(ABORT,'CONFIRMED_RECEIPT_CONFLICT');
END;
COMMIT;
