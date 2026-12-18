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
