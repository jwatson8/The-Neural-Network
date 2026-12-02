-- Run all statements in ONE transaction. Idempotent; no rows are changed.
-- Prepares stream_events for rolling retention (src/database/retention.py).
-- It does not shrink an existing oversized table; that was a one-time manual step.
SET LOCAL lock_timeout = '5s';
-- next
SET LOCAL statement_timeout = '120s';
-- next
SELECT pg_advisory_xact_lock(739103004);
-- next
ALTER TABLE IF EXISTS licensing_costs DROP CONSTRAINT IF EXISTS licensing_costs_source_event_id_fkey;
-- next
DROP INDEX IF EXISTS ix_stream_events_user_id;
-- next
DROP INDEX IF EXISTS ix_stream_events_event_type;
-- next
DROP INDEX IF EXISTS ix_stream_events_movie_id;
-- next
ALTER TABLE IF EXISTS stream_events SET (
    autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_threshold = 100000,
    autovacuum_analyze_scale_factor = 0.02
);
