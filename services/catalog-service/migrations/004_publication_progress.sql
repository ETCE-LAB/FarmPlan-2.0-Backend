-- Operational observations only: never lease authority or a resumable checkpoint.
-- No FK: inserting observations must not acquire a key-share lock on the fenced job.
ALTER TABLE catalog_job ADD COLUMN IF NOT EXISTS claim_token UUID NOT NULL DEFAULT gen_random_uuid();
CREATE TABLE IF NOT EXISTS catalog_job_progress (
    job_id UUID NOT NULL,
    claim_token UUID NOT NULL,
    stage TEXT NOT NULL,
    progress JSONB NOT NULL,
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (job_id, claim_token)
);
INSERT INTO catalog_schema_info (key, value) VALUES ('schema_version', '4')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
