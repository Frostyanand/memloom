-- vault.db only (plan 8.3). The core schema comes from 0001-... (same DDL as memory.db); this adds the buddy-private tables.
-- Buddy raw is stored here, encrypted with the rest of the file, instead of as JSONL on disk.
CREATE TABLE raw_event (
  event_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, seq INTEGER NOT NULL,
  ts TEXT NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL,
  content TEXT NOT NULL, meta_json TEXT, idem_key TEXT,
  UNIQUE (stream_id, seq)
);
-- Persistent copy of the in-RAM numpy index (float16 little-endian). mem_rowid is memory.rowid.
CREATE TABLE vault_vec (mem_rowid INTEGER PRIMARY KEY, ns_bucket TEXT NOT NULL, vec BLOB NOT NULL);
-- Embeddings of the buddy's user turns ("similar moment" recall): keyed by event id, not by memory item.
CREATE TABLE turn_vec (event_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, ts TEXT NOT NULL, vec BLOB NOT NULL);
