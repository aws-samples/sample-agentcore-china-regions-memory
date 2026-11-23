-- AgentCore Memory (China) schema. Long-term records live in mem0's own pgvector table (created by mem0).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS memories (
    memory_id           TEXT PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    description         TEXT,
    encryption_key_arn  TEXT,
    execution_role_arn  TEXT,
    event_expiry_days   INTEGER NOT NULL,
    status              TEXT NOT NULL,
    strategies          JSONB NOT NULL DEFAULT '[]',
    extra               JSONB NOT NULL DEFAULT '{}',   -- indexedKeys, namespaceKeys, streamDeliveryResources, tags
    client_token        TEXT UNIQUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    memory_id       TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
    event_id        TEXT NOT NULL,
    actor_id        TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    event_ts        TIMESTAMPTZ NOT NULL,
    payload         JSONB NOT NULL,
    branch_name     TEXT,
    root_event_id   TEXT,
    metadata        JSONB NOT NULL DEFAULT '{}',
    client_token    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (memory_id, event_id)
);
CREATE INDEX IF NOT EXISTS events_session_idx ON events (memory_id, actor_id, session_id, event_ts DESC, event_id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS events_client_token_idx ON events (memory_id, client_token) WHERE client_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS events_metadata_idx ON events USING gin (metadata);

CREATE TABLE IF NOT EXISTS extraction_jobs (
    job_id          TEXT PRIMARY KEY,
    memory_id       TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
    actor_id        TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    event_ids       TEXT[] NOT NULL,
    namespace_vars  JSONB NOT NULL DEFAULT '{}',
    strategy_id     TEXT,                       -- NULL = all strategies of the memory
    status          TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING | RUNNING | DONE | FAILED
    attempts        INTEGER NOT NULL DEFAULT 0,
    failure_reason  TEXT,
    not_before      TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS extraction_jobs_pending_idx ON extraction_jobs (status, not_before);

CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now());
