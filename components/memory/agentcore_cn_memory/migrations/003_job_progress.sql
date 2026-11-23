-- Strategies already applied by a job: a retry after a partial failure skips them instead of writing twice.
ALTER TABLE extraction_jobs ADD COLUMN IF NOT EXISTS done_strategies TEXT[] NOT NULL DEFAULT '{}';
