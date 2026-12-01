-- One-off migration for an existing database (e.g. Railway). New databases get this from schema.pgsql.
-- Run BEFORE deploying the new API code:  psql "$DATABASE_URL" -f migrations/001_security_fixes.sql
-- Safe to run more than once.
BEGIN;

-- 1. Consent: keep only the newest row per device, then enforce one row per device
DELETE FROM consent c
USING consent newer
WHERE c.device_id = newer.device_id AND c.id < newer.id;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'consent_device_id_key') THEN
        ALTER TABLE consent ADD CONSTRAINT consent_device_id_key UNIQUE (device_id);
    END IF;
END $$;

-- 2. Refresh tokens: store SHA-256 hashes instead of raw tokens.
--    Raw JWTs contain dots; 64-char hex hashes don't, so already-hashed rows are skipped on a re-run.
UPDATE device_refresh_token
SET refresh_token = encode(sha256(refresh_token::bytea), 'hex')
WHERE refresh_token LIKE '%.%';

-- 3. Indexes for the per-device queries
CREATE INDEX IF NOT EXISTS idx_prediction_device_timestamp ON prediction(device_id, "timestamp");
CREATE INDEX IF NOT EXISTS idx_feedback_prediction_id ON feedback(prediction_id);
CREATE INDEX IF NOT EXISTS idx_device_refresh_token_device_id ON device_refresh_token(device_id);

COMMIT;
