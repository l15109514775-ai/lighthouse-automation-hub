-- Retain the append-only evidence table and its own lookup index.
BEGIN IMMEDIATE;
DROP TRIGGER IF EXISTS delivery_confirmed_receipt_guard;
DROP TRIGGER IF EXISTS delivery_publication_transition;
DROP TRIGGER IF EXISTS delivery_publication_created;
DROP TRIGGER IF EXISTS delivery_job_transition;
DROP INDEX IF EXISTS jobs_kind_state_updated;
DROP INDEX IF EXISTS audit_by_target_action;
COMMIT;
