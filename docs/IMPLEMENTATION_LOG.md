# Implementation log

Rulings (decisions taken where the plan was silent or conflicted):

* **R-1 Folder name.** The owner placed the plan in `modules/memory-subsystem/`. The module is built in that folder;
  the module id stays `memory-fabric` and its workspace folder stays `workspaces/memory-fabric` (paths.py derives fabric
  mode from "two levels above the module dir contains `core/`", so the folder name is irrelevant).
* **R-2 Own repo.** `modules/*` is git-ignored by the fabric repo, so the module is its own git repo (as the plan wants).
  Work is on branch `feat/phase-0-1`.
* **R-3 Timezones.** `tzdata` and `tzlocal` are dependencies (Windows has no system zoneinfo).

## Phase 0
* 0.1/0.2 scaffold, config, paths, ids, timeutil, tokens: done, 59 unit tests.
* 0.3 S1, 0.4 S2, 0.6 (source part), 0.8 S6: done, see VERIFICATION_LOG.
* **R-4 mcp pin.** `mcp>=1.2,<2`: mcp 2.x removed `mcp.server.fastmcp`. Cost if wrong: migrate `mcp_server.py` to the 2.x API later.
* **R-5 Created vs modified.** A write to a path that was deleted or renamed away is `created`; a write after a rename-to is `modified`. Found by the LED gate (seed 6). Cost if wrong: artifact ledger labels differ in edge cases only.
* **R-6 Registry folder.** `modules/modules.json` registers `folder: "memory-subsystem"` (the owner's folder) with id `memory-fabric`. The edit is uncommitted in the fabric repo, on top of the owner's own uncommitted edits.
* **R-7 Token ACL.** `icacls` grants the user `:F` (not `(R,W)`), because `(R,W)` made token files undeletable.

## Phase 1 (storage, ingest, ledgers, API, clients)
* DB layer (single-writer thread, WAL, migrations with backup), raw JSONL + zstd blobs, auth/scopes, secret redaction (11 patterns), injection flag, trust tiers, delta coalescing, two-stage ingest with crash recovery.
* Ledgers: tasks, artifacts, commands, open errors, routines. Packets: `resume_task`, `routine_start`, `master_brief` with token budgets. Recall v0 (raw FTS only).
* HTTP API (28 paths, see `API.md`), SSE subscribe, admin routes, cli-bridge tap, Python and C# clients, MCP stdio server (14 tools), CLI, doctor, `.bat` launchers.
* Results (non-slow suite): 243 passed. Slow gates (run before the review fixes): ingest p50 1.4 ms / p95 2.6 ms / p99 3.6 ms; forced-kill durability 4 trials, 0 acked events lost, 0 duplicates. ACL matrix 7 clients x 11 namespaces pass. LED: 20 synthetic sessions match gold 100%. SEC corpus: 200+ positives redacted, <=1% false positives on 500+ negatives.
* Self-review fixes: SSE events always carry a namespace and are scope-filtered; loopback Host check no longer exempts `testserver`; a closed `external_ref` stream reopens.

## Phase 2 (Observer, memory items, hybrid recall, UI v1, eval harness)

Built: memory store (items, entities, tags, retention classes), embedding pipeline with the cosine gate checks, Observer
(slicer, schema, 21-step validation gate, triggers, job queue with the gear escalation ladder, worker, scheduler with
P0 pre-emption and CPU back-off), hybrid retrieval (C1 FTS, C2 vector, C3 entity + 1 hop, C4 time, C5 recent raw; RRF,
salience, floor, diversity, token-budgeted packing), explicit operations (remember, correct + tombstone, pin, suppress,
closure, feedback), context v2 (decisions/failures/lessons/commitments/life sections from items), `expand` for items
(item, versions, raw), 3 new MCP tools (17 total), Python and C# client methods, Claude Code hook bridge, owner UI v1
(Search, Timeline, Tasks, Health), `memfab eval run|bakeoff`, generators and 11 suites.

Rulings:
* **Tags are seeded by code**, not a migration (idempotent at start-up).
* **Offline hash embedder is the default** (`models.embedder = "auto"` falls back to it). The ONNX embedder code exists
  but is untested against a real model; the bake-off and any model download wait for owner approval.
* **The worker never touches the DB.** The API prepares the slice at lease time and keeps a trusted copy in
  `kv jobslice:<job_id>`; the worker returns only the model output.
* **A near-duplicate merge marks the newer item `superseded`** and reinforces the canonical (older) one.
* **Lenient normalisation** of nullable Observer fields (fills only nullable/empty keys, never invents content).
* **Gear 1 only in Phase 2**; Gears 2/3 and the upgrade pass were built in Phase 3 (below).
* **Dev-kit integration ships as a hook script, not as edits to the dev-kit repo** (`clients/python/hooks/`). The plan's
  proxy-side changes (block-aligned masking, proxy logging through `MemFabClient.cs`) are not done: they would edit
  another module's repo. Cost if wrong: the dev-kit proxy does not log its own requests until that patch is applied.
* **Retrieval relevance is absolute, not relative.** RRF is normalised by the weights of the channels that returned
  anything; the FTS channel needs idf-weighted coverage >= 0.5 (words stored nowhere weigh 1.5x), vector candidates need a
  cosine floor, entity candidates need >= 1/3 coverage of the non-entity words, and an item that is not about an entity
  the query names is demoted below the floor (user rules, `user/*` and pinned items exempt). Found by the ABS suite.
* **Hash embedder thresholds are calibrated and stricter than a semantic model's** (`min_cos 0.50`, `solo_cos 0.80`,
  `dup_cos 0.55`, `tomb_cos 0.60`, plus a lexical guard: a merge needs the newer text to add no word of its own, so an
  update such as "port 8000" -> "port 9000" can never be merged away). Cost if wrong: a real embedder needs its own
  calibration in the bake-off; the defaults on `Embedder` (0.92 / 0.90) are the plan's values.
* **FTS is intersection-first** (three rarest words, ~2 ms at 100K items) with an OR fallback; the hash vector channel is
  skipped when lexical search found enough or the corpus exceeds 30K items (a 100K scan costs 50-190 ms). A semantic
  embedder always runs it: **latency with a real 1024-d embedder at 100K is unmeasured and may need int8/ANN work.**
* **The QA gate counts single-fact and multi-hop questions**; paraphrase questions are measured and reported separately
  because the hash embedder has no semantic understanding.
* **Explicit `time_range` is a hard filter**; a phrase parsed from the query ("yesterday") only boosts.

Results (all measured, see VERIFICATION_LOG): non-slow suite 381 passed; gated suites pass on 6 generated worlds
(3 seeds were never used for tuning).

## Deferred / not done (updated)
* **Needs a model or the owner's machine:** EXT (Observer extraction quality) and the judged half of CR cannot be
  measured without a real LLM; the embedder bake-off needs approved model downloads (`models/embedders/<name>`); the
  "real dev-kit session continues correctly" gate needs the owner's machine; a live Core lease test (CPU-only Gear 1)
  has not been run.
* Dev-kit proxy changes (task 2.11 second half), TMP suite, UI actions (correct/pin/suppress/erase buttons: Phase 6),
  real cli-bridge job recordings, 1,000-trial kill run, TypeScript client.
* Phases 4-7.

* Minors carried from Phase 1: flushed text_deltas use the triggering client's trust; `START.bat` leaves inherited handles open; `write` defaults to `created` for an unseen path unless `meta.existed`; `memfab tap` only prints the jobs dir.

---

# Phase 3 - gears, Core leases, pre-emption, upgrade pass, cloud

Built: `sched/idle.py` (the 15.4 idle predicate as a pure function + `IdleTracker`), `sched/activity.py` (Windows
`GetLastInputInfo`, night window), `sched/scheduler.py` (gears per tick, Gear-2 re-check, `logs/gear.log`, `audit_gear2`),
`sched/worker.py` (Gear 2 GPU lease + residency check + fallback, fast pre-emption polling, Gear 3), `sched/egress.py`
(`PrivateStr`, `EgressGuard`, `logs/egress.log`), `sched/cloud.py` (`CloudClient`), upgrade jobs
(`observer/triggers.py`, slicer ranges, gate rules), `memfab audit gear2|egress`.

Rulings:
* **Gear 2 needs the idle predicate to hold for `gear2.idle_hold_sec` (120 s) and is re-checked against Core at the
  moment each job is handed out**, not only on the 5 s tick. The tick's snapshot can be 5 s old, which would let a job
  start beside another module's lease. Cost: two extra Core reads per Gear-2 job.
* **Our own GPU lease is excluded from the predicate and so is the VRAM it occupies**, otherwise loading the model would
  immediately stop the job that loaded it. A CPU lease of ours does not excuse missing VRAM.
* **Pre-emption is polled by the worker, not only signalled by the heartbeat.** The 10 s Core heartbeat cannot meet the
  2 s release target, so during a job the worker reads `/v1/leases` every `gear2.stop_poll_sec` (0.5 s): a P0 lease, or any
  other module's lease at Gear 2, aborts the HTTP call, releases the GPU lease first and only then tells the API
  (`preempted`, attempt not counted). A scheduler-side `/internal/v1/stop` covers "user came back" and "Gear 2 closed".
* **Gear-2 fallback is not a failure.** If the model is not 100 % on the GPU (or Core cannot give VRAM) the job goes back
  to the queue with no attempt counted, Gear 2 is closed for 30 min (10 min for "insufficient", 5 min for a Core error)
  and an observe job continues on Gear 1. Upgrade jobs have `min_gear=2` and simply wait.
* **Observe jobs use Gear 2 only when Gear 2 is open AND the open-stream backlog exceeds 20 000 tokens** (plan 15.7);
  upgrade and other kinds prefer the highest allowed gear.
* **Gear 3 eligibility is decided twice**: the queue only leases a job at Gear 3 when its privacy is `normal` and
  (kind is in `cloud.allowed_job_kinds` or it already escalated to `min_gear=3`); and the API-side `EgressGuard` approves
  the exact payload (sha256 of the prepared messages, bound at lease time). The worker cannot send anything the API did
  not prepare. `upgrade` may use the cloud only if the owner sets `cloud.upgrade_on_cloud = true` (default false).
* **The guard checks the data, not just the flag**: job privacy, every event in the slice, the stream's privacy, every
  memory item shown in the prompt, a raw-secret re-scan of the final text, and a payload hash match. A denial is
  permanent for the cloud: the job's `max_gear` drops to 2 and it runs locally, or is dead-lettered with a review item if
  it can only run in the cloud.
* **`logs/egress.log` and `logs/gear.log` hold metadata only** (job id, kind, bytes, sha256, decision, reason / lease
  modules); never prompt text. Denials are logged as well as allows.
* **`PrivateStr` exists and is enforced at the client**, but nothing creates one yet: the vault arrives in Phase 5. The
  unit tests and the autouse fixture (registry of every `PrivateStr` value, checked against every body a
  `FakeCloudRouter` stored) are in place so Phase 5 inherits the guarantee. str concatenation drops the marker, so the
  value-registry check, not the type check, is what catches an f-string.
* **Upgrade pass**: `upgrade:<stream>:<from>-<to>` for `upgraded_seq < seq <= observed_seq`, max 20 per night, most recent
  first, enqueued only inside the night window. A re-observation moves `upgraded_seq` only (never the observe cursor or the
  backlog counter). Rules: an item equal to an existing one reinforces it (`confidence >= 0.85`; also in the
  near-duplicate merge when the two extractors differ); a same-slot contradiction of an item **extracted from the same
  slice by another observer model** marks the old one `disputed` (plus a `conflict` review item) and adds the new one;
  new items are added normally. Cost if wrong: a Gear-1 item that was right and the Gear-2 item wrong ends up disputed
  until the fidelity job (Phase 4) adjudicates.
* **`apply` refuses a job that is no longer `leased`** (pre-empted or expired while the model was still answering), so a
  late result can never be applied twice.
* **The Windows idle probe returns `None` off Windows**; unknown user activity counts as "not idle" unless the night
  window is open. Standalone mode (no Core) never opens Gear 2 unless `core.standalone_gpu = true`.
* **cpu-slot lease** (3.6): written up in `CORE_CONTRACT.md`; nothing calls it.

## Deferred / not done (Phase 3)
* **No real GPU, Core, Ollama or cloud-router run.** Everything was exercised against real-socket fakes of those four
  services. In particular unmeasured: the real audio-engine live-voice session (latency regression < 5 %), the 100 %-GPU
  residency check against a real Ollama `/api/ps`, the real cloud-router's `/route/memory_extract` slug (it is not in
  `cloud_tiers.json`; the client falls back to `chat` on 404) and the real router logs for the PRIV gate.
* **EXT after the upgrade pass is measured with scripted models** (a weak one that finds ~65 % and a strong one that finds
  everything), which proves the pipeline mechanics, not model quality.
* **The 48 h Gear-2 audit is a log audit over a simulated day** (600 random ticks); the real log starts accumulating when
  the owner runs the module (`memfab audit gear2 --hours 48`).
* Sleep consolidation jobs, `summary_session`, `eval_probe`, `embed_backfill` job kinds: Phase 4. `prepare` still only
  handles `observe` and `upgrade`.

---

# Real-stack hardening (between Phase 3 and Phase 4)

Everything Phase 3 had only exercised against fakes was run against the owner's real Core (:11440), real Ollama workers,
the real RTX 4050 (6 GB) and the real cloud-router. The fakes were wrong in five places; each is fixed and covered by a
regression test (the fakes now mimic the real shapes).

## Rulings (what the real stack taught)
* **Per-call Core timeouts.** Real `/v1/services` takes about 5.4 s and an `acquire` with `preload` tens of seconds; the old
  4 s default left an orphaned lease. hardware 15 s, services 30 s, acquire 240 s, release 60 s.
* **Snapshot caching in the scheduler.** hardware is cached 10 s, services 20 s, and services is only asked when leases,
  VRAM and the user-idle check already pass. `gear2_recheck` always reads fresh. Cost if wrong: a signal that flips inside
  the cache window is seen up to 20 s late on the *opening* decision only; the pre-start recheck and the 0.5 s in-job
  polling of `/v1/leases` (2 ms) are never cached.
* **Own-lease detection.** Real Core reports `actual_vram_mb = 0` until its next accounting pass, so Gear 2 counted its
  own lease as "other VRAM use" and stopped itself. A lease now counts as holding VRAM when
  `actual_vram_mb > 0` or (`execution_mode` is not `cpu_ram` and `vram_est_mb > 0`).
* **Router URL is `auto`.** The real router listens on :11438 (port file `modules/cloud-router/logs/cloud_router.port`),
  not the documented :11437. `cloud.router_url = "auto"` reads the port file, falling back to 11437.
* **404 slug memo.** The router has no `memory_extract` slug; the client used to send two requests per call. A 404 slug is
  remembered for 10 minutes (the `chat` fallback is never memoised).
* **Gear-2 lease asks for `ram_est_mb = 1000`, `preload`, and (when `gear2.require_full_gpu`) `allow_gpu_cpu_offload =
  false`.** A refused CPU lease (`InsufficientRam`) backs the worker off for `worker.lease_refused_backoff_sec` (30 s).
* **GPU lease idle release is 30 s** (`gear2.gpu_idle_release_sec`); the GPU is never kept warm.
* **`START.bat` returns in about 10 s, not 36 s.** `Start-Process` let the daemon inherit the script's output pipes, so Core
  (and any caller that waits for the script) was held until the server exited. The server is now launched through WMI
  (`Win32_Process.Create`), and `Get-Health` skips Windows PowerShell 5.1's 2 s proxy auto-detection. Core wake via
  `/v1/services/memory-fabric/ensure`: 12.3 s; `STOP.bat` 7 s.

## Bugs found and fixed
* **Security: delta-assembled messages lost their sender.** A message assembled from `text_delta` events took the trust of
  whoever *closed* the stream, so a bot's "user"-role deltas on a stream closed by a user-facing client were promoted to
  S0. The buffer now keeps the sender's `user_facing` flag and module (`tests/integration/test_delta_trust.py`, RED then
  GREEN).
* **SSE `scopes` was parsed but never applied** to `/v1/subscribe`; it now narrows events (fnmatch, combined with the ACL
  predicate) (`tests/integration/test_sse.py`, over a real socket).
* **`memfab tap once`** (real cli-bridge ingest) was a stub; it now ingests the jobs folder, and refuses while the API is
  running because the API tails the folder itself (`tap status` prints job-folder info).
* **Harness flake, not a product bug:** the forced-kill test's readiness probe died on a TCP self-connect echoing the
  request line (`BadStatusLine`); it now treats `http.client.HTTPException` as "not ready yet".
* Unused imports removed (ruff F401); `ruff --select F,E9,B` has only style items left.

## New
* `tests/live/` (opt-in, `MEMFAB_LIVE=1`): real Core shapes, `InsufficientRam` and unknown-model errors, real router round
  trip, real PRIV test through a recording tap, real idle predicate, real GPU residency / observe job / P0 pre-emption
  (these wait for the GPU and **fail rather than skip** if it never frees), and a replay of real dev-kit OpenCode sessions
  (`evals/replay_opencode.py` reads only `session_message` / `session_part` from a private copy of `opencode.db`).
* TMP eval suite (`evals/runner.py`, `suite_tmp`): temporal questions by ISO date and "N days ago", with a wrong-day
  control. Tracked, target >= 0.85.
* `clients/typescript/memfab-client.ts` (Node 18+, `fetch` only, runs on Node 22 with type stripping) and
  `tests/e2e/test_typescript_client.py` (real server, burst of 120 events, idempotent retry, spool when the server is down).
* `pyproject.toml`: `onnx` optional extra (`onnxruntime`, `tokenizers`) and the `live` marker.

## Still not done (needs the owner)
* **GPU runs of the real observer.** The Jarvis app (`ornith-uncensored:9b`, priority 70) holds the 6 GB GPU almost all the
  time, so Gear 2 correctly stays closed. Two real acquires got through and were pre-empted by the app (release in
  0.015-0.5 s, which is itself the pre-emption measurement). A third showed that `qwen3.5:9b` (4.86 GB of weights) fails
  its warm-up at `num_ctx` 4096-8192 on this card even with the card free, so **Gear 2 needs the planned 2B/4B model**.
* **No small observer model and no embedding model are installed**, and downloading weights needs the owner's yes
  (nothing has been downloaded). Until then the hash embedder (`hash-v1-384`) is the only one measured, and Gear 1 on this
  box can only run a 9B on the CPU, which Core refuses (`insufficient_ram`, 1.1-3.4 GB free).
* Real cli-bridge job recording (spends the owner's CLI quota), dev-kit proxy patch (another repo), real audio-engine
  voice-latency regression (needs a GPU session).


# Phase 4 (sleep consolidation)

Package `memfab/sleep/` (`guards`, `ops`, `units`, `engine`, `codejobs`, `sim`), `memfab/rebuild.py`, `evals/phase4.py`.
Model-driven jobs become ordinary queue jobs `sleep_<job>` (one per work unit, prompt in the payload), so gears,
pre-emption, the circuit breaker and the egress guard apply unchanged. Code jobs run inside the engine. State is in
`kv['sleep_state']`; `run_inline(llm)` drives the same path without a worker (tests, evals, `memfab sim advance`).

## Rulings
* **Protected items are read-only to sleep** (`tier=pinned`, `trust=S0`, `retention_class=core`): an attempted change becomes
  a `sleep_suggestion` review item. Sleep-created items are never S0.
* **Every write goes through `RunCtx`**, which snapshots the whole row before and after in `change_log`; `revert()` replays
  the log backwards and repairs FTS and vector placement. Checksums come back byte-identical.
* **Abort rules** (`check_abort`): any deleted row; > 15 % of a namespace invalidated (denominator floored at 10 so a tiny
  world cannot trip it; a merge group of n items counts n-1 because one survivor remains); a summary that drops > 25 % of
  its previous children. Three jobs that trip the breaker abort the run. Nothing is half-applied: abort = revert.
* **Grounding.** Merged text, summary text and entity descriptions must be grounded in the source text (token overlap
  0.5-0.6). Two additions found by the DRIFT eval: a **merge must also cover every child's content** (`merge_loses_content`,
  each child >= 0.8 covered by the merged text) and a **SUPERSEDE rewrite must be supported by the old item or its own
  evidence** (`ungrounded_text`). Without them a bad night could silently drop a decision (key-fact retention 0.92 / 0.99).
* **CONFIRM** needs evidence from >= `corroboration_sessions` (2) distinct streams; **PROMOTE** needs >= 2 supports;
  SUPERSEDE needs equal-or-better trust and a newer item, otherwise it becomes a conflict review item.
* **Egress for sleep units** (stream-less): every item and every evidence event must be normal privacy and the namespace
  root `dev`. Gear 3 is possible only for `sleep_conflicts` / `sleep_reflect` on such units.
* **Retention.** Project-active items never go cold (floor 0.2 x (0.5+importance) is above 0.05); closed-project items go
  cold only when importance < 0.5 and enough time passed; operational / ephemeral items go cold; core never below warm;
  pinned stays pinned. Cold moves vectors out of the index (`memory_vec_cold`) and back on promotion.
* **Raw compression** (`RawStore.compress`): per-line zstd frames plus an offset index, verified before the plain file is
  deleted; `read_at` / `iter_lines` keep working with the same offsets.
* Summary `scope_id` for periods is `<ns>@YYYY-MM`. Tag proposals now count (`usage` starts at 1 and increments), so the
  accept rule "used >= 3" can actually fire. Views auto-apply stays **off** by default (`sleep.views_auto_apply`).
* **Precomputed packets are built (`precomputed_packet`, migration 0003) but nothing consumes them until Phase 5.**
* Sleep job 9 (buddy) is Phase 5, job 15 (nightly probes) is Phase 7.
* `memfab rebuild --from-raw --dest DIR` rebuilds every derived table from raw into a new workspace (source untouched); it
  carries over clients, stream headers, owner blocks and tombstones, re-indexes L1 and the ledgers, then re-runs the Observer.

## Bugs found by the Phase 4 evals and fixed
* An abort rule that counted every merged item as invalidated tripped on a 5-item world (net counting + floor of 10).
* `PRAGMA integrity_check` on a long-lived reader reports a false "malformed inverted index for FTS5" after writes by
  another connection (stale FTS5 structure cache). The real file is fine (fresh connection: `ok`; FTS5 `integrity-check` ok).
  The eval now checks on a fresh connection; the app does not use `integrity_check` on its pooled readers.
* Sleep runs enqueued backlog/upgrade jobs that a scripted reflector answered with sleep-shaped output (dead-letters).
  The scripted reflectors now answer observe/upgrade with a valid no-op.
* The eval clock was restored to "real time" after a simulated advance; `sim.advance` now restores the previous clock.
* Labs share one process clock; `Lab.activate()` re-points it before each suite.
* `ids.new_id("edg")` was an invalid prefix (`ed`).
* The scheduler's wall-clock night window enqueued an extra `upgrade` job during a test run at night (PRE fuzz 101 vs 100).
  Live-fixture tests now set `NIGHT_WINDOW=none` and `AUTO_START=false`.

## Not done (needs the owner or later phases)
* Sleep with a **real** Gear-2 model (needs the 2B/4B model, see above): the SLEEP / DRIFT / TIER numbers use scripted
  reflectors, so they prove the guards, revert and retention rules, not model quality.
* The `memfab rebuild` CLI does not re-run the Observer (it needs a model); the REB eval does, with the scripted oracle.


# Phase 4 backlog closed (real models, real GPU, real recordings)

Everything listed under "Still not done (needs the owner)" above was run after the owner approved downloads and the GPU
(2026-12-20). What was added and why:

## Models and where they live
Core spawns an isolated Ollama per module with `OLLAMA_MODELS=<module>/models`, so all weights are in `models/` (git-ignored).
| Model | Size | Use |
|---|---|---|
| `qwen3.5:4b` (Q4_K_M) | 3.3 GB | Gear 2 observer (GPU lease, ~3.1 GB VRAM at `num_ctx` 16384, fully resident) |
| `qwen3.5:2b` | 2.7 GB | Gear 1 candidate (CPU); not yet measured |
| `embeddinggemma-300m` q4 ONNX (Gemma licence) | 185 MB | **default embedder**, dim 768, 23 ms per query on CPU |
| `bge-m3` int8, `bge-small-en-v1.5` int8 | 540 / 31 MB | alternatives (config-selectable) |
| `ms-marco-MiniLM-L-6-v2` int8 | 23 MB | cross-encoder reranker |
`PREFERRED` embedder order: Gemma q4, bge-m3, bge-small, hash. `tokenizers` is pinned `<1` (1.0 removed the API the loader uses
and the loader silently fell back to the hash embedder; found when the bake-off ran on hash vectors).

## Rulings
* **Embedder = Gemma q4, `min_cos` 0.62, `dup_cos` 0.88.** The int8 Gemma was the same quality but 133 ms per query and failed
  the 20k-item LAT gate; q4 is 23 ms and passes. bge-small abstained poorly (best ABS 0.84); bge-m3 is 22-33 ms per document.
  Thresholds are per-model in the model's `config.json` (`min_cos`, `dup_cos`, `tomb_cos`, `solo_cos`, `output`, `model_file`).
  Cost: paraphrase recall at the higher floor is 0.70-0.84 (tracked, not gated).
* **Reranker is opt-in** (`rerank_default = false`). It adds ~70 ms per recall, no measurable gain on the eval, and cannot
  abstain: the "unanswerable" questions are about the wrong project or entity, which look relevant to a relevance model.
  Abstention is done by the cosine floor plus entity handling.
* **A connection that drops because Core evicted our model is a pre-emption, not a failed attempt.** Found by the real P0
  test: when a protected lease evicts the memory model, the in-flight call dies with `ReadError` before the 2 s monitor poll
  sees why; the job then consumed an attempt (2 of 3 runs). The worker now checks the P0 flag and its own lease after such an
  error and requeues without an attempt (`Worker._preempt`, `_lease_gone`). Two unit tests; a connection error with no
  visible cause still fails the attempt.
* **Observer reliability on a 4B model** (mechanisms, all in `observer/service.py`, `store/jobs.py`, `observer/slicer.py`,
  `sleep/engine.py`): `num_predict` 3000 (a greedy 4B sometimes never closes its JSON: 117 s), temperature 0 at the first try
  and 0.2 with a new seed on a retry, prompt `p1.1` (one item per decision/fact; casual decision phrasing; failure plus lesson),
  an **incompleteness check** (the first answer per gear is rejected if >= 3 user decision cues exist and fewer than half are
  covered by citations or decision items; the second answer is always accepted) and a retry that shows only 8 events.
  Incomplete answers are failures of kind `incomplete` and use the normal escalation ladder.
* **Grounding floor** `observer.min_grounding = 0.6` (gate step 2b, drop reason `ungrounded`); `Lab` now defaults to the hash
  embedder so scripted eval tests stay fast and deterministic (real-model runs choose `auto`).
* **`MEMFAB_NO_TAP=1`** switches off the cli-bridge tap, so tests and eval servers never read the owner's real job folders.
* **Dev-kit proxy patch (other repo, uncommitted for review).** `Portable_Agentic-dev-kit/scripts/src/OllamaToolProxy.cs`
  gained an optional `MemFab` class (about 300 lines, one call site). It reads the whole conversation that every request
  already carries, so nothing on the response path is touched; a background thread posts new messages (idempotency keys make
  repeats free). It is off unless a client token is found (`MEMFAB_TOKEN`, `MEMFAB_TOKEN_FILE`, or
  `workspaces/memory-fabric/clients/Portable_Agentic-dev-kit.token`), and `MEMFAB_OFF=1` disables it. Not done there: block-aligned
  masking (changes the model's prompt, needs its own eval) and session start/end packets (Phase 5).

## Real-model results
See `VERIFICATION_LOG.md` (Phase 4 backlog section) for the numbers. Honest caveats: EXT recall/hallucination are lexical
proxies on 12 generated sessions per seed; the hallucination figure moves by one item (0.03 per item at n = 63).

# Phase 5: companion (buddy) memory, vault, tact gate, life bridge

## What was built
* **Vault** (`buddy/vault.py`, `buddy/keys.py`, `store/db.py`): `vault.db` is SQLCipher (`sqlcipher3`); a 32-byte random key is
  protected at rest by Windows DPAPI (`keys/vault.key.dpapi`) and wrapped for recovery with scrypt (N=2^15) + AES-GCM into
  `keys/recovery-kit.txt` (min 8-char passphrase). Wrong key refused, no plaintext in the file or the workspace, WAL + FTS5 work.
  The vault has the same schema as `memory.db` plus `v0001_vault.sql` (`raw_event`, `vault_vec`, `turn_vec`, version 1001).
  `Vault.stack` is a shallow copy of the service whose db, ingest, embeddings, retriever, observer, memops and sleep engine point
  at the vault, so the buddy reuses every code path; `egress` is `None` there (no cloud path exists for it). Auto-unlock at start
  (`buddy.auto_unlock`), lock on close. Daily encrypted `VACUUM INTO` backup with rotation.
* **Routing** (`service.py`): `buddy` namespace and `sb_` streams go to the vault; a client without scope gets 403 *before* any 423.
  Jobs: `next_job` offers main-queue jobs (cloud allowed) then vault jobs (`max_gear=2`), `apply_observation`/fail/heartbeat route
  by job. Recall, expand, correct, pin, suppress, closure and feedback find an item in either store. Recall merges both stores
  when both scopes are asked; explicit unreadable scopes are 403 (they used to come back empty), a locked vault is skipped
  silently on default-scope recall and is 423 only when buddy scope is asked for explicitly.
* **Retrieval for the buddy** (`retrieval/search.py`, `understand.py`): one shared query embedding; emotion channels C6 (feeling,
  by polarity, ordered by vector closeness) and C7 (what helped before); a wider semantic floor for chat (0.40 instead of 0.62
  for embeddinggemma) and a lower lexical coverage floor (0.3); the feeling channels do not count in the fusion denominator
  (they used to lower every lexical hit's score). 13 new situational seed sentences per feeling in `emotion_seeds.json`
  (classification of implicit cues: 6 of 14 -> 10 of 14).
* **Turn context** (`buddy/service.py`, `buddy/tact.py`): card from vault blocks (cached by block fingerprint), retrieval over
  buddy + life + user/prefs + user/profile, the deterministic tact gate, packing into `[CARD] [MAY MENTION] (max 1)
  [USE SILENTLY] [OPEN THREADS] [GUIDANCE]` (budget 1500), `excluded` (ids + reasons only), timing, prefetch (cache with TTL;
  a final text matching the partial text at >= 0.9 string similarity reuses vectors and candidates with no embedding).
  Tact rules (plan 18.4) plus one added rule: **a memory with cosine < 0.45 and no named entity may colour tone but is never
  brought up** (`low_relevance`) - needed once the semantic floor was widened.
* **Observer for the buddy**: buddy streams trigger an observe job after 6 user/voice turns (priority 65, `max_gear=2`), idle
  sweep and nightly upgrades run on the vault too. Gear 3 is never offered for a vault job.
* **Nightly job 9 `buddy_model`** (`sleep/buddy_job.py`): composes `ongoing_threads` and `relationship_state` blocks, a monthly
  emotional timeline (`period` summaries citing their items), the rumination check (same negative theme, still open, more
  mentions in the last 14 days than the 14 before -> a review item once + a guidance flag), and the `buddy_opener` packet. It only
  writes text built from stored items, skips locked blocks, and is a no-op when nothing changed.
* **Life bridge**: the gate's bridge existed; it is now tested end to end (Master chat -> `life` -> found by the buddy; dev
  and buddy items never bridge). Share-to-life: `POST /v1/memories {namespace: buddy, share_to_life: true, origin: user}` stores the
  private original in the vault and a separate S0 copy in `life` (a client needs the `life!share` scope).
* **Interfaces**: `POST /v1/buddy/turn-context`, `/v1/buddy/prefetch`, `/v1/admin/vault[/init|/lock|/unlock]`, MCP
  `mem_buddy_turn_context` and `mem_buddy_prefetch`, CLI `memfab vault status|init|unlock|recover`.
* **Evaluation**: `evals/datasets/life_sim.py` (seeded five-year persona: 12 core facts, 14 emotional events with implicit cues, 2
  boundaries, 400 small-talk items, 10 Master statements, 10 neutral requests) and `evals/phase5.py` (BUD, OP, BRIDGE, BLAT, PRIV,
  DRILL), all registered in the runner and the gate table.

## Rulings and findings
* A named person is a topic by itself in chat: for the buddy the entity-support filter ("the query must cover the item's other words")
  is not applied to C3.
* `Database.checkpoint()` ran inside the writer's transaction and raised "table is locked"; it now commits, checkpoints, reopens.
* Found by the full suite after the routing change: clients without scope got 423 instead of 403 on buddy streams; explicit
  forbidden scopes returned an empty list instead of 403; private streams are now upgraded (locally) in the vault. Three tests were
  updated for the deliberate behaviour changes (explicit forbidden scope = 403; the nightly-upgrade test now asserts that a private
  stream gets a local-only job).
* Not done on purpose: the buddy observer has not been run against a real model on companion conversations; thresholds of the tact
  gate were chosen from the plan, not tuned on live use (see OPEN_ITEMS.md).


# Phase 6: UI v2 and owner control

## What was built
* **Erase with cascade** (`memfab/erase.py`, `DELETE /v1/memories/{id}?mode=erase&cascade=true`, owner/admin only, works on the main
  store and the vault). Removes the item, its supersession chain, bridged copies and originals, summaries citing them, review and
  change-log rows, usage rows, edges, vectors, FTS rows, entity/tag links; the evidence events they cite (JSONL line overwritten in
  place with `{"v":1,"event_id":..,"erased":true}` padded to the same length so offsets stay valid, also inside compressed `.zst`
  files; vault `raw_event`/`turn_vec` rows deleted; blobs deleted when unreferenced); lines of blocks (preambles, task state) that
  quote the text; and the old text kept inside earlier correction tombstones. Left behind: hash-only tombstones (`[erased]`) and a
  hash-only erase log (`kv['erase_log']` and `erase.log.jsonl`) that `restore_backup()` re-applies to an older backup. `PRAGMA
  secure_delete=ON` is now set on every connection, the FTS indexes are optimised and the database is VACUUMed after an erase, so no
  freed page keeps the text.
* **Owner control routes** (`api/ui_control.py`, all behind UI session + CSRF): review queue (accept / reject / dismiss, disputed and
  tentative items, last sleep runs with per-table diff and revert), pins and rules (versioned blocks incl. the vault's, history, pinned
  memories), item actions (pin, suppress, closure, correct, erase with preview and typed confirmation), tags (accept, merge, rename)
  and entities (merge, alias, description), routine global instructions, privacy (vault lock/unlock, bridge toggles per stream kind and
  per module that persist across restarts, client scopes and token revoke, the egress log), health (eval results, run cheap suites,
  reindex).
* **UI**: nine pages (Search, Timeline, Tasks, Routines, Review, Pins & rules, Tags & entities, Privacy, Health); still vanilla JS with
  no `innerHTML`/`eval` (checked by a test).
* **Suite ERASE** in the eval runner and gate table.

## Rulings and findings
* Evals started from the UI run as a subprocess (`memfab eval run ... --embedder hash`). The harness sets the process clock to a
  simulated date, which would have corrupted the live server's session expiry when run in-process (found by the test).
* Erase removes the evidence events of the erased items even when another surviving item cites them (the text is the point); the
  surviving item loses that provenance row. Erase is the one allowed exception to add-only: block lines and earlier tombstones are
  edited in place.
* A tombstone is per namespace: the same statement can still be learned in a different namespace.
