-- Phase 2: cold vectors (plan 13.3). memory_vec itself is created by code (dimension depends on the embedder).
CREATE TABLE IF NOT EXISTS memory_vec_cold (mem_id TEXT PRIMARY KEY, dim INTEGER NOT NULL, vec BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS ix_job_kind ON job(kind, status);
CREATE INDEX IF NOT EXISTS ix_access_ts ON access_log(ts);
CREATE INDEX IF NOT EXISTS ix_mem_status ON memory(status);
CREATE INDEX IF NOT EXISTS ix_mem_superseded ON memory(superseded_by) WHERE superseded_by IS NOT NULL;
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_v USING fts5vocab(memory_fts, 'row');
