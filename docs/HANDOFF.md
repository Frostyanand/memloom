# Memory Fabric: handoff and system guide

Written at the end of Phase 6 (2026-12-20) for the agent (or person) who finishes Phase 7, tests everything again, and integrates the
module with the rest of Jarvis. Read this first, then `docs/OPEN_ITEMS.md`, then the plan (`docs/IMPLEMENTATION_PLAN.md`, the full design;
section numbers below like "plan 12.6" refer to it). Evidence for every claim is in `docs/VERIFICATION_LOG.md`; decisions and deviations are in
`docs/IMPLEMENTATION_LOG.md`.

---

## 1. What this module is

`memory-fabric` is one standalone local service that gives every Jarvis module a shared, durable memory. It is not tied to any one module:
anything that can speak HTTP (or MCP) connects with a token.

It does five jobs:

1. **Capture everything, losslessly.** Every message, tool call and tool result a module sends is appended to a raw log first. Nothing
   is lost even if every later stage fails.
2. **Track work deterministically.** From the structured fields of those events, plain code (no model) maintains ledgers: tasks and
   plans, files touched, commands run with exit codes, open errors, handoffs between modules, routine cursors. These answer "where was I?"
   exactly.
3. **Distil memories.** A small local model (the "Observer") reads slices of the raw log and proposes memory items (decisions, facts,
   preferences, failures, lessons, personal events). A strict validation gate, written in code, decides what is stored. A nightly "sleep" job
   consolidates, de-duplicates, summarises and tiers them, with every change logged and revertible.
4. **Retrieve and pack.** Hybrid search (keywords, entities, vectors, time, raw text) returns a small, token-budgeted text packet an agent
   can drop into its prompt, plus resume packets that restore a task after a context reset.
5. **Serve a companion ("buddy").** A separate encrypted vault holds the companion's private memory (emotions, relationships, boundaries).
   A per-turn pipeline with a deterministic "tact gate" decides what the buddy may bring up, what may only colour its tone, and what it must
   never see.

Plus owner control: a web UI to review, edit, pin, correct and truly erase memory.

Where it lives: `modules/memory-subsystem/` (Python 3.12, FastAPI, SQLite + sqlite-vec, SQLCipher for the vault). HTTP on
`127.0.0.1:11442`, MCP over stdio. Workspace data (inside the Jarvis fabric) in `workspaces/memory-fabric/`; standalone it uses `./workspace`.
Own git repo, branch `feat/phase-0-1`, **no remote configured**. `modules/modules.json` already lists it as module `memory-fabric` with repo
`Frostyanand/Jarvis-Memory-Fabric` (the GitHub repo must be created and the branch pushed by the owner).

---

## 2. Architecture at a glance

```
 modules (dev-kit, cli-bridge, Master, audio-engine, scheduler, buddy app)       Owner (browser)
        |  HTTP :11442 (bearer token per client)  /  MCP stdio                       |  /ui (one-time code + cookie + CSRF)
        v                                                                            v
 +-------------------------------- API (FastAPI) : auth, scopes, routing ---------------------------------+
 |  ingest -> raw store (JSONL, blobs) + event index + ledgers        retrieval -> packets                |
 |  observer jobs queue  -> worker process -> Ollama via Core (Gear 1 CPU, Gear 2 GPU, Gear 3 cloud*)      |
 |  validation gate -> memory items, entities, tags, edges, summaries, blocks                              |
 |  sleep engine (nightly), scheduler (idle/night detection, leases), erase, views, backups               |
 |  memory.db (SQLite, WAL, FTS5, sqlite-vec)                 vault.db (SQLCipher, buddy only, numpy index) |
 +---------------------------------------------------------------------------------------------------------+
        |  Core :11440 (GPU/RAM leases, services)        |  cloud-router (Gear 3, normal-privacy only, opt-in)
```
\* Gear 3 (cloud) is only for normal-privacy data of allowed job kinds and only through the egress guard; the vault has no cloud path at all.

Two SQLite databases, never mixed:
- `memory.db`: everything except buddy-private content. Plain SQLite (WAL, FTS5, `sqlite-vec` for vectors).
- `vault.db`: the buddy's private data. SQLCipher, key protected by Windows DPAPI, recovery kit with a passphrase. Same schema plus `raw_event`
  (raw text lives in the database, not in files). Vectors in RAM (`NumpyIndex`, persisted as float16).

---

## 3. The write path (how a memory comes to exist)

### 3.1 Capture (plan 8, 10): synchronous, no model
`POST /v1/events` (or the Python/C#/MCP client) -> `IngestService.ingest`:
1. **Auth + scope**: the client's token resolves to a `Client` with read/write namespace patterns. Out-of-scope = 403.
2. **Secret redaction** before anything is written (API keys, tokens, key blocks).
3. **Trust tier** per event: S0 user-authored, S1 trusted tool/agent output, S2 agent claims, S3 untrusted external content (web pages, tool
   output from outside). S3 content is flagged for prompt-injection patterns.
4. **Append to the raw JSONL** (`raw/YYYY/MM/<stream>.jsonl`, fsync) and only then index. Large content goes to content-addressed zstd blobs.
5. **Event index + FTS** (`event_index`, `event_fts`): what the Observer later sees is a filtered text (stubbed tool output, redacted).
6. **Deterministic ledgers** from structured `meta` fields (`tool_name`, `args`, `exit_code`, `paths`, `git_head`): tasks, files touched,
   commands, open errors (signature-normalised, resolved when the same command later succeeds), plan steps. No model involved.
7. **Idempotency keys** make resends safe; if the API is down, client libraries spool to disk and the API drains the spool.
8. **Observer trigger**: when enough unobserved tokens or turns accumulate (or a stream closes, or it goes idle) an `observe` job is queued.

Streams are the unit of capture: `open_stream(namespace, kind, task_id?, external_ref?)`, then events, then `close_stream`. Namespaces are by topic,
not module: `dev/<project>`, `ops/<routine>`, `agent/<module>`, `master`, `user/prefs`, `user/profile`, `life`, `buddy`. Two modules working on the
same project share `dev/<project>` and so share its tasks and memories.

### 3.2 The job queue and the three gears (plan 15)
Model work never runs inside the API. Jobs (`observe`, `upgrade`, `sleep_*`) sit in a queue table; a separate **worker process** leases them.
- **Gear 1**: CPU model (`qwen3.5:2b` via Core, `cpu_ram`). Always available, low quality (see Open items).
- **Gear 2**: GPU model (`qwen3.5:4b`, about 3.1 GB VRAM, fully resident) via a Core lease at priority 20. Only when the machine is idle
  (120 s idle hold, no other module serving requests). It **yields** immediately when a higher-priority (P0) lease appears or another module has
  active requests: the job is requeued without losing an attempt.
- **Gear 3**: cloud through cloud-router, only when the owner opts in, only normal-privacy jobs of allowed kinds, only after the **egress guard**
  approves the exact payload hash; every decision is logged to `logs/egress.log`.
- Failed or incomplete answers escalate through the gears; jobs have attempts, backoff, dead-letter state.

### 3.3 Observer (plan 12)
A slicer cuts a stream into overlapping windows; a prompt (`prompts/*.md`, version `p1.1`) asks the model for strict JSON: items, ledger ops
(plan/todo suggestions), tag proposals. Reliability measures: `num_predict` 3000, retry with changed sampling, an incompleteness check, a smaller
retry slice, injection-flag handling. Buddy streams get an extra addendum prompt (emotion label/valence/arousal, sensitivity, closure status).

### 3.4 Validation gate (plan 12.6): where trust is enforced in code
`observer/gate.py` is the only door into memory. Per item it checks, in order: schema, evidence ids exist in the slice, injection-flagged
evidence rejected, **S3 evidence capped** (cannot create rules/procedures/profile), **grounding floor** (>= 60 % of content words must appear in
the events shown to the model: this closed the hallucination problem), tombstone match (a corrected or erased statement is never re-learned),
slot conflicts (a newer S0/S1 value supersedes; lower-trust conflicts become `disputed`), duplicate detection (reinforce instead of insert),
privacy class, retention class, entity resolution, tags (only existing active tags, proposals are tracked), and the **life bridge**.
Memory is add-only: changes are new items that supersede old ones. The only destructive operation is the owner's erase.

### 3.5 Life bridge (plan 18.5)
Statements about the user's life made in Master, routines, voice or chat streams are copied (as separate `life` items, `bridged_from` pointing to
the original) so the buddy can use them. Never bridged: `dev/*`, `buddy`, S3 evidence, private streams. Owner toggles per stream kind and per module
live in the UI (Privacy page) and persist.

### 3.6 Embeddings
`EmbedPipeline` embeds new items in the background (default `embeddinggemma-300m-q4`, thresholds per model in its `config.json`; `bge-m3` and
`bge-small` also installed; a hash embedder is used in tests). Embedding also runs tombstone and near-duplicate checks. Cold items keep a vector in
a side table and leave the active index.

---

## 4. The read path

### 4.1 Recall (plan 14)
`POST /v1/recall` -> understanding (entities, time phrases, repeat/historical cues, emotion for personal queries) -> candidate channels:
C1 keyword (FTS with coverage floor), C2 vector (cosine floor per embedder), C3 entity links (+1 hop), C4 time window, C5 raw events (recent,
not yet digested), C6/C7 emotion channels (buddy only) -> reciprocal-rank fusion -> multiply by importance, decay (retention class), reinforcement,
status (`superseded` hidden unless the user asks history) -> score floor -> diversity -> pack under a token budget into a plain-text packet with
short ids (`m:XXXX`, `ev:XXXX`). Scope filtering happens **before** search, and results are re-checked after. Asking for a scope you may not read is
403 (not silently empty).
Measured: QA recall@10 >= 0.85, abstention >= 0.85, p95 recall latency inside the 150 ms gate at 20K items.

### 4.2 Packets (plan 14.7, 20)
- `resume_task`: the exact task ledger (plan, current step, todos, blockers, open errors, files touched, last commands) + the best related memories.
  Used after a context reset. Precomputed nightly for open tasks.
- `routine_start` / `routine_finish`: owner instructions, last cursor, carry-over. The cursor is stored exactly as given; the fabric never infers it.
- `master_brief`: a short digest for the Master agent.
- `expand(id, depth=item|versions|raw)`: drill down to supersession history or the original evidence.

### 4.3 Explicit operations
`remember` (S0 when the owner says so), `correct` (new S0 item supersedes the old one + tombstone of the wrong value), `pin`, `suppress`,
`closure` (`open|ongoing|resolved|do_not_raise`), `feedback` (what was used/mentioned), `checkpoint`, `handoff`.

---

## 5. Nightly sleep (plan 16)
`sleep/engine.py` runs inside the night window (default 01:30-06:00) once Gear 2 is available, or on demand (`memfab sleep run`). A run is a
recorded `run` with a **change log** of every row it touches. Guards: protected items (S0, pinned, core) are never modified; an invalidation budget
(max 15 % of a namespace) aborts and reverts a run that changes too much; a circuit breaker after repeated model errors; resumable after a crash;
`memfab sleep revert <run>` or the UI undoes a whole run.
Jobs in order: backlog drain, upgrade pass (re-observe with Gear 2), fidelity check, dedupe, conflicts, corroboration, reflect (lessons, preferences,
entity descriptions), summaries (session/task/project/routine/period/life chapter, always rebuilt from items), **buddy model** (vault only),
precompute packets, tags, tiers (decay, hot/warm/cold), views (Markdown files, owner edits imported back), backup (`VACUUM INTO`, rotation 7 daily,
raw JSONL compressed to seekable zstd after 90 days).
Honest status: the guards, revert, retention and rebuild are tested; the model-driven jobs have only run with scripted stand-ins (see Open items).

---

## 6. The buddy (companion) subsystem (plan 18; Phase 5)

### 6.1 The vault
- `vault.db`: SQLCipher. Key = 32 random bytes, kept in RAM only while unlocked, at rest protected by **Windows DPAPI** for the current user
  (`keys/vault.key.dpapi`). **Recovery kit** (`keys/recovery-kit.txt`): the key wrapped with a passphrase (scrypt + AES-GCM). It is written on the same
  disk: the owner must move it off the machine.
- Auto-unlock at start (config `buddy.auto_unlock`); admin API and UI can lock/unlock; locked = buddy endpoints answer **423**.
- `Vault.stack` is a copy of the whole memory service bound to the vault db, so buddy data uses the same ingest, gate, retrieval, sleep and erase code.
  It has `egress = None`: there is no code path that could send vault text to the cloud, and vault jobs are Gear-2-only.
- Routing: namespace `buddy` and stream ids starting `sb_` go to the vault; `_for_mem` finds an item in either store; recall merges both when asked.
  A client without scope gets 403 before any 423.

### 6.2 The buddy turn
`POST /v1/buddy/turn-context {text, session_id}` returns: `card` (user card + persona + relationship state + open threads, from vault blocks),
`memories[{mem_id, usage, text, date, why}]`, `guidance`, `packed_text` (sections `[CARD] [MAY MENTION] (max 1) [USE SILENTLY] [OPEN THREADS]
[GUIDANCE]`, budget 1500 tokens), `excluded` (ids and reasons only), `timing_ms`, `prefetch_hit`.
Pipeline: embed the message once -> search the vault (`buddy`) and the main store (`life`, `user/prefs`, `user/profile`) with the same vector ->
affect-only matches rank after word/entity/semantic matches -> **tact gate** -> pack.
`POST /v1/buddy/prefetch {partial_text}` warms the cache while the user is still talking; a final text at >= 0.9 string similarity reuses it (0.3 ms).

### 6.3 The tact gate (`buddy/tact.py`, deterministic, no model)
- EXCLUDE: `do_not_raise` items unless the user names the entity or the cosine >= 0.6; `high` sensitivity unless opened (entity or cosine >= 0.55).
- SILENT (shapes tone, never quoted): sensitive/high items, mentioned in the last 3 turns or 24 h, mood mismatch (message valence < -0.2 vs item
  > 0.3, or the reverse), **or relevance too low (cosine < 0.45 and no named entity)**.
- MENTION_OK otherwise, at most one per turn (the best score); the rest become SILENT.
Feedback (`POST /v1/feedback {mentioned, used, session_id}`) updates `last_mentioned_at`/use counts and feeds the 3-turn/24 h rules.

### 6.4 Buddy memory formation
Buddy streams trigger an observe job after 6 user turns (priority 65). The Observer uses the buddy addendum (emotion, sensitivity, closure,
boundaries, support experiences). Nightly `sleep_buddy_model` rewrites the `ongoing_threads` and `relationship_state` blocks from stored items,
builds monthly emotional-timeline summaries, runs the **rumination check** (same negative theme, still open, more frequent over two weeks -> one
review item for the owner + a gentle guidance flag), and prepares the `buddy_opener` packet.
Share-to-life: `POST /v1/memories {namespace: buddy, share_to_life: true, origin: user}` keeps the private original in the vault and creates an S0
copy in `life` (needs the `life!share` scope).

---

## 7. Owner control (Phase 6)
- **UI** at `http://127.0.0.1:11442/ui/`: `MEMORY_UI.bat` prints/opens a one-time code (valid 60 s); login sets an HttpOnly session cookie (12 h) and a
  CSRF token. Pages: Search, Timeline, Tasks, Routines, Review, Pins & rules, Tags & entities, Privacy, Health. Vanilla JS, no build step, no
  `innerHTML`.
- **Review queue**: disputed / tentative items, review items (conflicts, rumination checks), sleep runs with a per-table diff and a revert button.
- **Erase** (plan 22.5, the only true deletion; owner/admin only): removes the item, its supersession chain, bridged copies, summaries citing it,
  vectors, FTS rows, entity/tag links, change-log and review rows, the raw evidence (JSONL line overwritten in place, same length, also inside
  compressed files; vault rows deleted), block lines quoting it and old text kept in earlier correction tombstones; leaves a hash-only tombstone
  (the same statement cannot be re-learned) and a hash-only erase log that `memfab.erase.restore_backup()` re-applies to an older backup.
  `secure_delete` is on for every connection and the database is vacuumed afterwards.
- **Privacy page**: vault lock state, bridge toggles (per stream kind and per module, persisted in `kv['bridge_overrides']`), client scopes, token
  revoke, the cloud egress log.

---

## 8. Security model (plan 22)
- Loopback only; per-client bearer tokens (files ACL'd to the user); namespace scopes enforced before search and re-checked after; `403 scope_denied`.
- Default clients (issued by `SETUP.bat`): `Portable_Agentic-dev-kit` (dev/*), `cli-bridge` (dev/*), `audio-engine` (agent/audio-engine, writes
  `master`), `master` (dev, ops, agent, master, user, life), `scheduler` (ops/*), `buddy` (buddy, life, user/prefs, user/profile; writes buddy and
  `life!share`), `ui` (admin), `worker` (internal).
- Prompt-injection and poisoning: trust tiers, S3 caps, injection flags, tombstones, no S3 rules/procedures/profile.
- Privacy classes normal / personal / private / secret; the egress guard binds approval to the exact payload hash; tests prove no buddy/life text
  reaches a fake cloud.
- Residual risk (documented): malware running as the owner can unlock the vault (DPAPI is per user). Data is protected against disk theft, other
  Windows users and other clients, not against code running as the owner.

---

## 9. Everything that exists (inventory)

| Area | Where |
|---|---|
| API routes, auth, scopes | `memfab/api/app.py`, `schemas.py`, `auth.py`; generated reference `docs/API.md` |
| Ingest, redaction, trust, injection, delta | `memfab/ingest/` |
| Raw store, blobs, compression | `memfab/store/raw.py` |
| DB layer, migrations (0001-0003 + vault 1001) | `memfab/store/db.py`, `store/migrations/` |
| Ledgers (tasks, tools/files/commands/errors, routines) | `memfab/ledgers/` |
| Observer, slicer, gate, prompts | `memfab/observer/`, `memfab/prompts/` |
| Job queue, scheduler, worker, Core client, egress, cloud | `memfab/sched/`, `memfab/worker.py`, `store/jobs.py` |
| Embeddings, emotion prototypes, rerank (opt-in), indexes | `memfab/embed/` |
| Retrieval, packets, context | `memfab/retrieval/` |
| Memory operations (remember/correct/pin/suppress/closure/feedback) | `memfab/memops.py` |
| Sleep engine, guards, revert, code jobs, buddy job | `memfab/sleep/` |
| Buddy: vault, keys, tact, turn pipeline | `memfab/buddy/` |
| Erase | `memfab/erase.py` |
| UI backend + pages | `memfab/api/ui.py`, `ui_control.py`, `memfab/ui/` |
| Markdown views | `memfab/views/` |
| MCP server (20 tools) | `memfab/mcp_server.py`, `MCP_SERVER.bat` |
| Client libraries | `clients/python/memfab_client`, `clients/csharp/MemFabClient.cs`, `clients/typescript/`, Claude Code hook |
| CLI | `memfab serve|migrate|setup|backup|rebuild|sleep|sim|doctor|client|vault|views|eval|ui-code|audit|tap` |
| Evaluation | `evals/` (runner, phase4, phase5, phase6, life simulator, real-model harness) |
| Tests | `tests/` (unit, integration, e2e, buddy, sleep, live) |
| Rebuild from raw | `memfab/rebuild.py` (`memfab rebuild --from-raw`) |
| Taps | `memfab/taps/` (cli-bridge job-folder tail; dev-kit proxy patch lives in the dev-kit repo) |

Measured state (details and caveats in `VERIFICATION_LOG.md`):
- 547 non-live tests pass. Live tests (real Core/Ollama/GPU/cloud-router) are opt-in with `MEMFAB_LIVE=1` and passed earlier.
- Retrieval QA, KU (knowledge update), ABS (abstention), DEDUP, VERB (verbatim), ACL, XM, RT, LAT, SLEEP, DRIFT, TIER, KUH, REB gates pass.
- EXT (extraction quality) with the real 4B model: recall 0.92 / 0.94 / 0.89, hallucination 0.0 on three seeds. 2B CPU model: recall 0.56 (fails).
- Phase 5 gates (BUD, OP, BRIDGE, BLAT, PRIV, DRILL) and Phase 6 (ERASE) pass.

---

## 10. How it connects to the other Jarvis modules

The contract is the same for every module (`docs/MODULE_ONBOARDING.md`): get a token, open a stream, log events (with exact `meta` for tool calls),
fetch a resume packet at session start and after resets, recall for questions, close the stream. Never read memory-fabric files directly.

| Module | Status | How it connects | Integration work left |
|---|---|---|---|
| **Core** (:11440) | **Done and tested live** | Module registered in `modules/modules.json` (essential service, port 11442, `/health`). The fabric asks Core for Ollama leases (Gear 1 `cpu_ram`, Gear 2 GPU priority 20), heartbeats them, and yields to P0. Core wakes the service via `POST /v1/services/memory-fabric/ensure`. Contract in `docs/CORE_CONTRACT.md`. | Optional speed fix for the voice-latency item (see section 12). |
| **cli-bridge** | **Done (tap)** | A tailer reads cli-bridge job folders into `dev/cli-task` streams without modifying cli-bridge. Captured the owner's 5 real jobs. | Optionally switch to a direct client if cli-bridge is ever changed. |
| **Portable_Agentic-dev-kit** | **Done, pushed** | The Ollama tool proxy (`OllamaToolProxy.cs`, optional `MemFab` class, one call site) posts each new conversation message to `dev/<project>`. Off unless a token exists; `MEMFAB_OFF=1` disables. Proxy keeps answering with the memory server killed (tested). | Block-aligned masking of tool history; session start/end packets (resume packet injection at session start). |
| **Master** (command agent, Ornith 9B via the app) | **Not wired** | Should use the `master` client: open a `master`-kind stream per conversation (log user and assistant turns), call `context(intent=master_brief)` for a briefing and `recall` for questions. Life statements flow to `life` through the bridge automatically. | Add the client calls in the app (C# client exists) or expose the MCP server to the agent. Decide which tools Master gets (`mem_recall`, `mem_get_context`, `mem_remember`, `mem_correct`). |
| **audio-engine** | **Not wired** | Has a client (`agent/audio-engine`, writes `master`). Voice turns should be logged as `voice` streams with roles `voice_user`/`voice_assistant`. | Log voice turns; use `user/prefs` for voice preferences. Re-measure NFR-08 (voice latency) afterwards. |
| **scheduler / routines** | **API done, not wired** | `routine_start` / `routine_finish` and the `ops/<routine>` namespace exist and are tested. | Real routines must call them (plan 20.6) and browser tasks log to the fabric (20.7). |
| **Buddy app** (companion) | **Memory side done, app not built** | Use the `buddy` client: per turn call `prefetch` while the user speaks/types, then `turn-context`; put `packed_text` in the prompt; honour `usage` labels; log the conversation to a `buddy` stream (`kind=chat` or `voice`); report `feedback` for what was mentioned. The buddy decides nothing about privacy: the vault and tact gate do. | Build/connect the app. Run the buddy observer prompt on real companion conversations and tune the tact thresholds (open item). |
| **cloud-router** | **Done (opt-in)** | Gear 3 goes through it with the egress guard; off by default for upgrades (`cloud.upgrade_on_cloud`). | None. |
| **plexo / others** | Not started | Same onboarding steps as any module; pick a namespace by topic. | Per module. |
| **Claude Code / OpenCode sessions** | Done (hook, replay tool) | `clients/python/hooks/claude_code_hook.py` logs a session and writes `MEMORY_CONTEXT.md` at start. | Install the hook where wanted. |

Integration checklist for any new consumer:
1. `memfab client issue <id> --read ... --write ...`; token file appears under `workspaces/memory-fabric/clients/`.
2. Use `clients/python` or `clients/csharp` (or MCP). Set exact `meta` on tool events.
3. Confirm 403 outside scope, spool when the API is down (conformance tests in `tests/e2e/test_clients.py`).
4. Add one e2e test in the consuming module that opens a stream, logs events and reads back a resume packet.

---

## 11. Phase 7 (the last phase): what is left
From the plan (section 24):

| # | Task | Notes |
|---|---|---|
| 7.1 | **SCALE**: 200K synthetic items over 10 years of timestamps; latency and disk projections | LAT passes at 20K; the gate scale run is `memfab eval run LAT --scale 100000`; 200K and NFR-03/04/12 not yet run. Decide LanceDB only if SCALE fails. |
| 7.2 | **Public benchmark subsets** (LongMemEval-S stratified 100, LoCoMo subset) through the full pipeline with a fixed local reader and negative controls | Datasets are not in the repo; needs downloading (check licences) and a reader model. |
| 7.3 | **72-hour soak** with real use (dev-kit + cli-bridge + routines): 0 crashes, 0 data-integrity errors | Needs the integrations above live first. |
| 7.4 | Integrate real routines and browser tasks (plan 20.6-20.7) | |
| 7.5 | **Documentation**: refresh `API.md`, `MODULE_ONBOARDING.md`, a runbook (backup/restore/recovery, vault recovery, erase restore), owner guide for the UI | `API.md` is generated: regenerate it and add the buddy, vault, erase and UI-control routes. |
| 7.6 | Decide LanceDB switch (only if SCALE fails); future LoRA distillation of the Gear-1 observer (normal-privacy data only) | Optional / later. |

**Exit gate 7 (GA)**: all suites green; SCALE meets NFR-03/04/12; soak with 0 crashes and 0 data-integrity errors; owner acceptance checklist
(plan 25.10) signed off.

---

## 12. Open items (full list: `docs/OPEN_ITEMS.md`)
Highest value first:
1. **Voice latency (NFR-08)**: speech is 66-80 % slower while a memory job holds the GPU (target +5 %). The audio engine takes no Core lease and Core's
   service list is slow during speech. Fix: a fast `?probe=0` path in Core or a P0 lease/activity flag from the audio engine, then re-measure.
   (Core has the owner's uncommitted edits in `core/scripts/src/JarvisCore.cs`: coordinate before touching it.)
2. **Nightly model-driven sleep jobs have never run with a real model** (only scripted stand-ins). Run a real Gear-2 night on a database with real
   data and read the proposed operations by hand. Needs a `memfab eval run SLEEP --model <tag>` mode.
3. **Buddy observer and tact thresholds untested on real companion conversations.** All Phase 5 numbers use a perfect-observer simulator.
4. **EXT quality is a lexical proxy**; do a human review of ~50 extracted items from real sessions. The real database currently holds 0 memory items.
5. **Gear-1 (2B CPU) extraction is poor** (recall 0.56); it is only a fallback. Optional prompt/model work.
6. **Paraphrase recall 0.70-0.84** (tracked, not gated); try the opt-in reranker first.
7. **BRIDGE sits exactly on its gate (0.90)**; emotional-recall is generous with few events (top-3 is 0.92).
8. Vault drill on a real second Windows account (simulated only); the recovery kit must be moved off this PC.
9. UI buttons not hand-clicked: review accept/reject, tag/entity actions, routine save (API-tested only).
10. Erase edges: per-namespace tombstones, old backups hold erased text until restored with the log or rotated; no CLI for `restore_backup`.
11. Missing options: vault passphrase (optional in plan), lock vault on Windows session lock; UI Search is main-store only.
12. Dev-kit: block-aligned masking, session start/end packets.

---

## 13. How to run and test (for the next agent)

Run:
```
SETUP.bat      # .venv (uv), migrate, issue client tokens
START.bat      # API on :11442   |  CHECK.bat doctor  |  STOP.bat
MCP_SERVER.bat --client <id>    # MCP bridge
MEMORY_UI.bat  # login code for the UI
```
Inside the Jarvis fabric it uses `core/toolchain/uv.exe` and `workspaces/memory-fabric`; Core can start it on demand.

Tests (PowerShell, from `modules/memory-subsystem`):
```
.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider --ignore=tests/live --ignore=tests/e2e/test_durability_latency.py   # 547 tests, ~7 min
.venv\Scripts\python.exe -m pytest tests/e2e/test_durability_latency.py                                                          # kill-durability and latency (slow)
$env:MEMFAB_LIVE=1; .venv\Scripts\python.exe -m pytest tests/live                                                                # real Core/Ollama/GPU/cloud (needs the stack up)
.venv\Scripts\python.exe -m memfab.cli eval run                       # all suites -> <workspace>/eval/results/<stamp>/report.md
.venv\Scripts\python.exe -m memfab.cli eval run BUD OP BRIDGE BLAT PRIV DRILL ERASE
.venv\Scripts\python.exe -m memfab.cli eval run EXT --model qwen3.5:4b --sessions 12   # real model; needs Core + the model
```
Test switches: `MEMFAB_NO_TAP=1` (do not tail the owner's cli-bridge jobs), `MEMFAB_OBSERVER__MIN_GROUNDING=0` (scripted tests; the eval `Lab` sets it),
config overrides use `MEMFAB_<SECTION>__<KEY>`. Eval labs default to the hash embedder; real-model runs use `--embedder auto`.

Gotchas learned the hard way:
- Evals change the process clock: never run the harness inside the live server (the UI runs it as a subprocess).
- Windows paths and CRLF: files in this repo are CRLF; edit with tools that preserve line endings.
- Hardware: RTX 4050 6 GB. The owner allowed the GPU to be used for testing, but the audio engine and the app also use it; check `GET /v1/leases` first.
- Never stop processes you did not start; the real memory instance is woken by Core (`POST /v1/services/memory-fabric/ensure`, needs `Content-Length: 0`).
- The parent repo has the owner's own uncommitted changes (Core, scripts, docs): do not stage or revert them.

---

## 14. Suggested plan for the next agent
1. Read this file, `OPEN_ITEMS.md`, skim plan sections 12, 14, 16, 18, 22, 24-25. Run the full test suite once to confirm a green baseline.
2. Wire the real consumers first (Master, audio-engine, a real routine), because the soak and a human review of extraction quality both need real
   data. Use the onboarding checklist above.
3. Run a real Gear-2 night and review the output (open items 2 and 4).
4. Phase 7.1 SCALE and 7.5 documentation (can run in parallel with 2-3); regenerate `API.md`.
5. Fix voice latency with the Core owner (open item 1), then re-measure.
6. Start the 72-hour soak (7.3) with all integrations live; collect crashes and integrity errors (`memfab doctor`, `memfab rebuild --from-raw` comparison).
7. 7.2 benchmark subsets, then the owner acceptance checklist (plan 25.10) and GA.
