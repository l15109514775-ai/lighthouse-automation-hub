BEGIN IMMEDIATE;

-- A completed observation requires a platform ID. Historical rows are neither
-- rewritten nor deleted. A missing historical ID can still be filled in.
CREATE TRIGGER IF NOT EXISTS receipt_v20_insert_identity
BEFORE INSERT ON publications
WHEN NEW.state IN ('completed','owner_deleted')
 AND (typeof(NEW.external_id)<>'text' OR length(trim(NEW.external_id,char(9,10,13,32)))=0)
BEGIN
    SELECT RAISE(ABORT,'PUBLICATION_RECEIPT_REQUIRED');
END;

CREATE TRIGGER IF NOT EXISTS receipt_v20_update_identity
BEFORE UPDATE OF state,external_id ON publications
WHEN NEW.state IN ('completed','owner_deleted')
 AND (typeof(NEW.external_id)<>'text' OR length(trim(NEW.external_id,char(9,10,13,32)))=0)
BEGIN
    SELECT RAISE(ABORT,'PUBLICATION_RECEIPT_REQUIRED');
END;

-- Preserve the original job, source, account and platform receipt. Authorized
-- replacement retains the prior observation by renaming its kind in place.
CREATE TRIGGER IF NOT EXISTS receipt_v20_protect_identity
BEFORE UPDATE ON publications
WHEN OLD.state IN ('completed','owner_deleted') AND (
    NEW.idempotency_key IS NOT OLD.idempotency_key OR NEW.job_id IS NOT OLD.job_id
    OR NEW.platform IS NOT OLD.platform OR NEW.account_id IS NOT OLD.account_id
    OR NEW.source_platform IS NOT OLD.source_platform OR NEW.source_id IS NOT OLD.source_id
    OR (OLD.external_id IS NOT NULL AND NEW.external_id IS NOT OLD.external_id)
    OR (OLD.external_url IS NOT NULL AND NEW.external_url IS NOT OLD.external_url)
    OR (OLD.state='owner_deleted' AND NEW.state<>'owner_deleted')
    OR (OLD.state='completed' AND NEW.state NOT IN ('completed','owner_deleted'))
    OR (NEW.kind IS NOT OLD.kind AND NOT (
        OLD.state='completed' AND NEW.state='owner_deleted' AND OLD.external_id IS NOT NULL
        AND NEW.kind=OLD.kind || ':owner_deleted:' || OLD.external_id))
)
BEGIN
    SELECT RAISE(ABORT,'CONFIRMED_RECEIPT_CONFLICT');
END;

CREATE TRIGGER IF NOT EXISTS receipt_v20_protect_delete
BEFORE DELETE ON publications
WHEN OLD.state IN ('completed','owner_deleted')
BEGIN
    SELECT RAISE(ABORT,'CONFIRMED_RECEIPT_CONFLICT');
END;

-- SQLite REPLACE may silently delete a conflicting row without firing DELETE
-- triggers when recursive_triggers is off. Cover the PK, business key and rowid.
CREATE TRIGGER IF NOT EXISTS receipt_v20_insert_collision
BEFORE INSERT ON publications
WHEN EXISTS (
    SELECT 1 FROM publications p WHERE p.state IN ('completed','owner_deleted')
    AND (p.rowid=NEW.rowid OR p.idempotency_key=NEW.idempotency_key OR
        (p.platform,p.source_platform,p.source_id,p.account_id,p.kind)=
        (NEW.platform,NEW.source_platform,NEW.source_id,NEW.account_id,NEW.kind))
    AND (p.idempotency_key IS NOT NEW.idempotency_key OR p.job_id IS NOT NEW.job_id
         OR p.state IS NOT NEW.state OR p.external_id IS NOT NEW.external_id
         OR p.external_url IS NOT NEW.external_url OR p.platform IS NOT NEW.platform
         OR p.source_platform IS NOT NEW.source_platform OR p.source_id IS NOT NEW.source_id
         OR p.account_id IS NOT NEW.account_id OR p.kind IS NOT NEW.kind)
)
BEGIN
    SELECT RAISE(ABORT,'CONFIRMED_RECEIPT_CONFLICT');
END;

CREATE TRIGGER IF NOT EXISTS receipt_v20_update_collision
BEFORE UPDATE ON publications
WHEN EXISTS (
    SELECT 1 FROM publications p WHERE p.rowid<>OLD.rowid AND p.state IN ('completed','owner_deleted')
    AND (p.rowid=NEW.rowid OR p.idempotency_key=NEW.idempotency_key OR
        (p.platform,p.source_platform,p.source_id,p.account_id,p.kind)=
        (NEW.platform,NEW.source_platform,NEW.source_id,NEW.account_id,NEW.kind))
)
BEGIN
    SELECT RAISE(ABORT,'CONFIRMED_RECEIPT_CONFLICT');
END;

CREATE TRIGGER IF NOT EXISTS receipt_v20_history_update
BEFORE UPDATE ON delivery_history
BEGIN
    SELECT RAISE(ABORT,'DELIVERY_HISTORY_IMMUTABLE');
END;
CREATE TRIGGER IF NOT EXISTS receipt_v20_history_delete
BEFORE DELETE ON delivery_history
BEGIN
    SELECT RAISE(ABORT,'DELIVERY_HISTORY_IMMUTABLE');
END;
CREATE TRIGGER IF NOT EXISTS receipt_v20_history_replace
BEFORE INSERT ON delivery_history
WHEN EXISTS (SELECT 1 FROM delivery_history WHERE seq=NEW.seq)
BEGIN
    SELECT RAISE(ABORT,'DELIVERY_HISTORY_IMMUTABLE');
END;

INSERT OR IGNORE INTO schema_migrations VALUES(20,datetime('now'));
COMMIT;
