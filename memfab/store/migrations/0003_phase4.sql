-- Phase 4: nightly precomputed packets (plan 8.3 / 16.4 job 10).
CREATE TABLE IF NOT EXISTS precomputed_packet (key TEXT PRIMARY KEY, text TEXT NOT NULL, built_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_summary_ns ON summary(namespace, level, is_current);
CREATE INDEX IF NOT EXISTS ix_change_tbl ON change_log(run_id, tbl, op);
