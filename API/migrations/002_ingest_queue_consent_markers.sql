-- Adds the consent markers the Redis ingest worker checks before storing a queued message.
-- Run BEFORE deploying the queue/worker code:  psql "$DATABASE_URL" -f migrations/002_ingest_queue_consent_markers.sql
-- (or paste into Railway's Postgres Data tab). Safe to run more than once.
BEGIN;

ALTER TABLE consent ADD COLUMN IF NOT EXISTS opted_in_at TIMESTAMP;
ALTER TABLE consent ADD COLUMN IF NOT EXISTS data_deleted_at TIMESTAMP;

-- Devices already opted in: treat their opt-in as having always been in effect
UPDATE consent SET opted_in_at = '-infinity' WHERE opt_in AND opted_in_at IS NULL;

COMMIT;
