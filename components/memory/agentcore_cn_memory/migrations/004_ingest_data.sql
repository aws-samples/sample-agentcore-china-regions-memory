-- IngestData: the content travels inside its own extraction job (no event is stored), with optional idempotency token.
ALTER TABLE extraction_jobs ADD COLUMN IF NOT EXISTS payload JSONB;
ALTER TABLE extraction_jobs ADD COLUMN IF NOT EXISTS client_token TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS extraction_jobs_client_token_idx ON extraction_jobs (memory_id, client_token) WHERE client_token IS NOT NULL;
