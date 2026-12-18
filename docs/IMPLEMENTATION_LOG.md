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

## Deferred / not done
* Phases 2-7 (observer, worker, embeddings, hybrid recall, consolidation, vault, UI, erase, eval harness).
* 1,000-trial kill run (`MEMFAB_DUR_TRIALS=1000`), real cli-bridge job recordings, live Core lease test (S4), S3/S5 spikes, TypeScript client, real `ui-code` and `MEMORY_UI.bat`.
* Minors: flushed text_deltas use the triggering client's trust; `START.bat` leaves inherited handles open; `write` defaults to `created` for an unseen path unless `meta.existed`; `memfab tap` only prints the jobs dir (`/v1/admin/tap` works).
