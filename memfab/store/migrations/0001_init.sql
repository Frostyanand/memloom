CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL);

-- ===== clients & auth =====
CREATE TABLE api_client (
  client_id        TEXT PRIMARY KEY,               -- e.g. 'Portable_Agentic-dev-kit'
  token_hash       TEXT NOT NULL,                  -- sha256 hex of bearer token
  read_scopes_json TEXT NOT NULL,                  -- ["dev/*","user/prefs","agent/Portable_Agentic-dev-kit"]
  write_scopes_json TEXT NOT NULL,
  user_facing      INTEGER NOT NULL DEFAULT 0,     -- role=user events from this client are S0
  can_admin        INTEGER NOT NULL DEFAULT 0,
  is_internal      INTEGER NOT NULL DEFAULT 0,     -- the worker
  created_at TEXT NOT NULL, revoked_at TEXT
);

-- ===== streams & raw index =====
CREATE TABLE stream (
  stream_id   TEXT PRIMARY KEY,
  module      TEXT NOT NULL,                       -- client_id that opened it
  namespace   TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN ('coding_session','cli_job','routine_run','browser_task','chat','voice','master','meeting','generic')),
  task_id     TEXT, routine_id TEXT, project_id TEXT,
  title       TEXT,
  status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed','abandoned')),
  privacy     TEXT NOT NULL CHECK (privacy IN ('normal','personal','private')),
  incognito   INTEGER NOT NULL DEFAULT 0,
  external_ref TEXT,                               -- e.g. cli-bridge job_id, OpenCode session id
  opened_at   TEXT NOT NULL, closed_at TEXT,
  last_seq    INTEGER NOT NULL DEFAULT 0,
  observed_seq INTEGER NOT NULL DEFAULT 0,         -- highest seq included in a completed observer slice
  upgraded_seq INTEGER NOT NULL DEFAULT 0,         -- highest seq re-observed by upgrade pass
  unobserved_tokens INTEGER NOT NULL DEFAULT 0,
  raw_path    TEXT,                                -- relative path of JSONL (NULL for vault streams)
  meta_json   TEXT
);
CREATE INDEX ix_stream_task ON stream(task_id);
CREATE INDEX ix_stream_routine ON stream(routine_id);
CREATE INDEX ix_stream_ns_status ON stream(namespace, status);
CREATE UNIQUE INDEX ux_stream_extref ON stream(module, external_ref) WHERE external_ref IS NOT NULL;

CREATE TABLE event_index (
  event_id     TEXT PRIMARY KEY,
  stream_id    TEXT NOT NULL REFERENCES stream(stream_id),
  seq          INTEGER NOT NULL,
  ts           TEXT NOT NULL,                      -- producer timestamp (UTC)
  ingested_at  TEXT NOT NULL,
  role         TEXT NOT NULL CHECK (role IN ('user','assistant','tool_call','tool_result','system','subagent','voice_user','voice_assistant','note','status')),
  kind         TEXT NOT NULL,
  trust        TEXT NOT NULL CHECK (trust IN ('S0','S1','S2','S3')),
  privacy      TEXT NOT NULL,
  tool_name    TEXT,
  tool_call_id TEXT,
  filtered_text TEXT NOT NULL,                     -- what the observer sees (stubbed, redacted)
  tokens       INTEGER NOT NULL,                   -- tokens of filtered_text
  blob_ref     TEXT,
  raw_offset   INTEGER, raw_length INTEGER,        -- byte range in JSONL line file
  flags        TEXT NOT NULL DEFAULT '',           -- comma list: injection_suspect,secret_redacted,preamble,stubbed,thinking
  idem_key     TEXT,
  UNIQUE (stream_id, seq)
);
CREATE UNIQUE INDEX ux_event_idem ON event_index(stream_id, idem_key) WHERE idem_key IS NOT NULL;
CREATE INDEX ix_event_ts ON event_index(ts);
CREATE VIRTUAL TABLE event_fts USING fts5(event_id UNINDEXED, stream_id UNINDEXED, filtered_text, tokenize='porter unicode61');

CREATE TABLE tap_cursor (path TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, stream_id TEXT, updated_at TEXT NOT NULL);

-- ===== memory items =====
CREATE TABLE memory (
  mem_id        TEXT PRIMARY KEY,
  namespace     TEXT NOT NULL,
  type          TEXT NOT NULL CHECK (type IN ('fact','event','procedure','plan','personal')),
  subtype       TEXT NOT NULL,
  text          TEXT NOT NULL,                     -- self-contained, dated statement (<= 400 chars)
  verbatim      TEXT,                              -- exact quote (<= 1000 chars), verified substring of evidence
  subject_entity_id TEXT, predicate TEXT, object_text TEXT,
  slot_key      TEXT,                              -- namespace|subject_entity_id|predicate (normalized) when present
  importance    REAL NOT NULL CHECK (importance BETWEEN 0 AND 1),
  criticality   REAL NOT NULL DEFAULT 0 CHECK (criticality BETWEEN 0 AND 1),
  emotion_label TEXT, valence REAL, arousal REAL,
  sensitivity   TEXT NOT NULL DEFAULT 'normal' CHECK (sensitivity IN ('normal','sensitive','high')),
  closure_status TEXT CHECK (closure_status IN ('open','ongoing','resolved','do_not_raise')),
  confidence    REAL NOT NULL DEFAULT 0.7 CHECK (confidence BETWEEN 0 AND 1),
  trust         TEXT NOT NULL CHECK (trust IN ('S0','S1','S2','S3')),
  privacy       TEXT NOT NULL CHECK (privacy IN ('normal','personal','private','secret')),
  valid_from    TEXT, valid_to TEXT,               -- valid time
  referenced_date TEXT,                            -- date the content refers to (e.g. "next Tuesday" resolved)
  recorded_at   TEXT NOT NULL,                     -- record time
  superseded_by TEXT REFERENCES memory(mem_id),
  status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','tentative','superseded','disputed','suppressed','tombstoned','erased')),
  retention_class TEXT NOT NULL CHECK (retention_class IN ('core','durable','project','operational','ephemeral')),
  tier          TEXT NOT NULL DEFAULT 'hot' CHECK (tier IN ('pinned','hot','warm','cold')),
  stream_id TEXT, task_id TEXT, routine_id TEXT, project_id TEXT,
  source_module TEXT NOT NULL,
  bridged_from  TEXT,                              -- original mem_id if copied by the life bridge
  extractor     TEXT NOT NULL,                     -- 'observer:<model>:<prompt_ver>' | 'user' | 'api:<client>' | 'sleep:<job>'
  evidence_count INTEGER NOT NULL DEFAULT 1,
  use_count     INTEGER NOT NULL DEFAULT 0,
  last_used_at  TEXT,
  last_mentioned_at TEXT,                          -- buddy: last time explicitly mentioned to the user
  text_hash     TEXT NOT NULL,                     -- sha256 of normalized text
  cues_json     TEXT,                              -- prospective cue phrases
  run_id        TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX ix_mem_ns_status ON memory(namespace, status, tier);
CREATE INDEX ix_mem_task ON memory(task_id);
CREATE INDEX ix_mem_routine ON memory(routine_id);
CREATE INDEX ix_mem_slot ON memory(slot_key) WHERE slot_key IS NOT NULL;
CREATE INDEX ix_mem_hash ON memory(namespace, text_hash);
CREATE INDEX ix_mem_subtype ON memory(namespace, subtype);
CREATE INDEX ix_mem_recorded ON memory(recorded_at);

CREATE TABLE provenance (mem_id TEXT NOT NULL REFERENCES memory(mem_id), event_id TEXT NOT NULL, PRIMARY KEY (mem_id, event_id));
CREATE INDEX ix_prov_event ON provenance(event_id);

CREATE VIRTUAL TABLE memory_fts USING fts5(mem_id UNINDEXED, namespace UNINDEXED, text, verbatim, cues, tokenize='porter unicode61');

-- vectors: sqlite-vec. Dimension from config. Integer key = memory.rowid.
-- Preferred (VERIFY partition-key support in installed sqlite-vec):
--   CREATE VIRTUAL TABLE memory_vec USING vec0(mem_rowid INTEGER PRIMARY KEY, ns_bucket TEXT PARTITION KEY, embedding float[1024] distance_metric=cosine);
-- Fallback: without partition key; filter by joining memory after KNN with over-fetch.
-- memory_vec is created by code (store/vectors.py) on first start, using models.embed_dim from config;
-- a dimension change requires the re-embedding procedure in §13.3.
CREATE TABLE embedding_meta (mem_id TEXT PRIMARY KEY REFERENCES memory(mem_id), model_id TEXT NOT NULL, dim INTEGER NOT NULL, in_index INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);

-- ===== entities & edges =====
CREATE TABLE entity (
  entity_id  TEXT PRIMARY KEY,
  namespace  TEXT NOT NULL,                        -- entity lives in one namespace root: 'dev/jarvis', 'life', 'user', ...
  name       TEXT NOT NULL,
  norm_name  TEXT NOT NULL,                        -- casefolded, whitespace-normalized
  kind       TEXT NOT NULL CHECK (kind IN ('person','project','module','file','concept','place','service','org','routine','site','tool','event','other')),
  aliases_json TEXT NOT NULL DEFAULT '[]',
  description TEXT,                                -- evolving natural-language description (sleep job)
  privacy    TEXT NOT NULL,
  merged_into TEXT REFERENCES entity(entity_id),
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX ux_entity_name ON entity(namespace, norm_name, kind) WHERE merged_into IS NULL;
CREATE TABLE entity_alias (namespace TEXT NOT NULL, norm_alias TEXT NOT NULL, entity_id TEXT NOT NULL REFERENCES entity(entity_id), PRIMARY KEY (namespace, norm_alias, entity_id));
CREATE TABLE mem_entity (mem_id TEXT NOT NULL, entity_id TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('subject','object','mention')), PRIMARY KEY (mem_id, entity_id, role));
CREATE INDEX ix_mement_entity ON mem_entity(entity_id);

CREATE TABLE edge (
  edge_id TEXT PRIMARY KEY,
  namespace TEXT NOT NULL,
  src_entity_id TEXT NOT NULL, rel TEXT NOT NULL, dst_entity_id TEXT NOT NULL,
  fact_text TEXT NOT NULL,
  valid_from TEXT, valid_to TEXT, recorded_at TEXT NOT NULL, invalidated_at TEXT,
  source_mem_id TEXT REFERENCES memory(mem_id),
  confidence REAL NOT NULL DEFAULT 0.7,
  run_id TEXT
);
CREATE INDEX ix_edge_src ON edge(src_entity_id); CREATE INDEX ix_edge_dst ON edge(dst_entity_id);

-- ===== summaries (hierarchy) =====
CREATE TABLE summary (
  sum_id TEXT PRIMARY KEY,
  namespace TEXT NOT NULL,
  level TEXT NOT NULL CHECK (level IN ('session','task','project','routine','period','life_chapter','entity')),
  scope_id TEXT NOT NULL,                          -- stream_id / task_id / project_id / routine_id / 'YYYY-MM' / entity_id
  period_start TEXT, period_end TEXT,
  text TEXT NOT NULL,
  child_ids_json TEXT NOT NULL,                    -- mem_ids or sum_ids it was built from
  version INTEGER NOT NULL,
  is_current INTEGER NOT NULL DEFAULT 1,
  extractor TEXT NOT NULL, run_id TEXT, created_at TEXT NOT NULL
);
CREATE INDEX ix_sum_scope ON summary(level, scope_id, is_current);

-- ===== blocks (pinned) =====
CREATE TABLE block (
  block_id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,                             -- 'global' | namespace | 'task:<id>' | 'routine:<id>' | 'preamble:<stream_id>'
  label TEXT NOT NULL,                             -- 'user_rules','user_card','persona','task_state','preamble',...
  text TEXT NOT NULL,
  char_limit INTEGER NOT NULL,
  locked INTEGER NOT NULL DEFAULT 0,               -- 1 = only S0/UI may change; sleep jobs may only suggest
  version INTEGER NOT NULL DEFAULT 1,
  updated_by TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (scope, label)
);
CREATE TABLE block_history (block_id TEXT NOT NULL, version INTEGER NOT NULL, text TEXT NOT NULL, updated_by TEXT NOT NULL, updated_at TEXT NOT NULL, run_id TEXT, PRIMARY KEY (block_id, version));

-- ===== tags =====
CREATE TABLE tag (tag TEXT PRIMARY KEY, parent TEXT REFERENCES tag(tag), description TEXT, usage INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','proposed','merged')), merged_into TEXT, created_at TEXT NOT NULL);
CREATE TABLE tag_alias (alias TEXT PRIMARY KEY, tag TEXT NOT NULL REFERENCES tag(tag));
CREATE TABLE mem_tag (mem_id TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY (mem_id, tag));
CREATE INDEX ix_memtag_tag ON mem_tag(tag);

-- ===== tombstones (anti-resurrection) =====
CREATE TABLE tombstone (
  tomb_id TEXT PRIMARY KEY, namespace TEXT NOT NULL,
  slot_key TEXT, rejected_text TEXT NOT NULL, rejected_hash TEXT NOT NULL,
  reason TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX ix_tomb_slot ON tombstone(slot_key); CREATE INDEX ix_tomb_hash ON tombstone(namespace, rejected_hash);

-- ===== ledgers (§11) =====
CREATE TABLE task (
  task_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, project_id TEXT, parent_id TEXT REFERENCES task(task_id),
  title TEXT NOT NULL, intent TEXT,
  status TEXT NOT NULL CHECK (status IN ('planned','in_progress','blocked','done','abandoned')),
  plan_json TEXT NOT NULL DEFAULT '[]',            -- [{"step_id":"s1","title":"...","status":"todo|doing|done|dropped"}]
  current_step TEXT, owner_module TEXT, priority INTEGER NOT NULL DEFAULT 50,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT
);
CREATE TABLE task_item (
  item_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES task(task_id),
  kind TEXT NOT NULL CHECK (kind IN ('todo','blocker','next_step','user_priority','decision_ref')),
  text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done','dropped')),
  source_event_id TEXT, mem_id TEXT, trust TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX ix_taskitem_task ON task_item(task_id, status);
CREATE TABLE task_op_log (op_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, op TEXT NOT NULL, payload_json TEXT NOT NULL, actor TEXT NOT NULL, trust TEXT NOT NULL, event_id TEXT, run_id TEXT, applied_at TEXT NOT NULL);
CREATE TABLE handoff (handoff_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, from_module TEXT NOT NULL, to_module TEXT NOT NULL, note TEXT, packet_text TEXT NOT NULL, created_at TEXT NOT NULL, accepted_at TEXT);

CREATE TABLE artifact (
  artifact_id TEXT PRIMARY KEY, task_id TEXT, stream_id TEXT NOT NULL, path TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('created','modified','deleted','read','renamed')),
  rename_to TEXT, git_head TEXT, event_id TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE INDEX ix_artifact_task ON artifact(task_id, path);
CREATE TABLE command_run (
  cmd_id TEXT PRIMARY KEY, task_id TEXT, stream_id TEXT NOT NULL, command TEXT NOT NULL, cmd_sig TEXT NOT NULL,
  exit_code INTEGER, is_test INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER, event_id TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE INDEX ix_cmd_task ON command_run(task_id, cmd_sig);
CREATE TABLE open_error (
  error_id TEXT PRIMARY KEY, task_id TEXT, stream_id TEXT NOT NULL, signature TEXT NOT NULL, first_line TEXT NOT NULL,
  cmd_sig TEXT, status TEXT NOT NULL CHECK (status IN ('open','resolved','resolved_claimed')),
  opened_event_id TEXT NOT NULL, resolved_event_id TEXT, opened_at TEXT NOT NULL, resolved_at TEXT
);
CREATE INDEX ix_err_task ON open_error(task_id, status);

CREATE TABLE routine (
  routine_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, title TEXT NOT NULL, schedule TEXT,
  global_instructions TEXT,                        -- owner-authored, S0
  cursor_json TEXT NOT NULL DEFAULT '{}',          -- deterministic position (set only by finish_run)
  carry_over_json TEXT NOT NULL DEFAULT '[]',      -- [{"text":"...","since":"..."}]
  last_run_stream_id TEXT, last_run_at TEXT, last_status TEXT CHECK (last_status IN ('ok','partial','failed')),
  run_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

-- ===== jobs, runs, change log =====
CREATE TABLE job (
  job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE,
  payload_json TEXT NOT NULL, privacy TEXT NOT NULL, priority INTEGER NOT NULL,
  min_gear INTEGER NOT NULL, max_gear INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued','leased','done','failed','dead','cancelled')),
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, gear_used INTEGER,
  lease_owner TEXT, lease_expires_at TEXT,
  created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, run_id TEXT
);
CREATE INDEX ix_job_status ON job(status, priority DESC, created_at);

CREATE TABLE run (run_id TEXT PRIMARY KEY, kind TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL CHECK (status IN ('running','committed','aborted','reverted')), stats_json TEXT, abort_reason TEXT);
CREATE TABLE change_log (
  change_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, db TEXT NOT NULL,
  tbl TEXT NOT NULL, row_key TEXT NOT NULL, op TEXT NOT NULL CHECK (op IN ('insert','update','delete')),
  before_json TEXT, after_json TEXT, ts TEXT NOT NULL
);
CREATE INDEX ix_change_run ON change_log(run_id);

-- ===== usage & review =====
CREATE TABLE access_log (ts TEXT NOT NULL, client_id TEXT NOT NULL, intent TEXT NOT NULL, mem_id TEXT NOT NULL, rank INTEGER, packed INTEGER NOT NULL, used INTEGER);
CREATE INDEX ix_access_mem ON access_log(mem_id);
CREATE TABLE review_item (review_id TEXT PRIMARY KEY, kind TEXT NOT NULL, ref_ids_json TEXT NOT NULL, summary TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','accepted','rejected','dismissed')), run_id TEXT, created_at TEXT NOT NULL, resolved_at TEXT);
CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE eval_result (eval_id TEXT PRIMARY KEY, suite TEXT NOT NULL, run_at TEXT NOT NULL, metrics_json TEXT NOT NULL, passed INTEGER NOT NULL, git_rev TEXT, config_hash TEXT);
