-- Supports the worker's expired-event cleanup (DELETE by memory_id + event_ts).
CREATE INDEX IF NOT EXISTS events_expiry_idx ON events (memory_id, event_ts);
