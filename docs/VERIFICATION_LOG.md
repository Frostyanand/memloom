# Verification log (spikes and decisions)

| Date | Spike | Result | Decision |
|---|---|---|---|
| 2026-12-18 | S1 sqlite-vec | Python 3.12.4, SQLite 3.45.3, FTS5 yes, `enable_load_extension` yes, sqlite-vec 0.1.9 loads. `vec0` with `ns_bucket text partition key` + `distance_metric=cosine` works. KNN k=50 with bucket filter on 100K x 384-d: ~30 ms (29-45 ms). | Use sqlite-vec with partition key (no `apsw` fallback needed). Embed-dim will be re-measured after the bake-off. |
| 2026-12-18 | S2 SQLCipher | `sqlcipher3` 0.6.5 wheel installs on Windows/py3.12; cipher 4.20.0 community; FTS5 works, WAL works, `VACUUM INTO` of an encrypted DB yields an encrypted copy; files have no SQLite header. (`sqlcipher3-binary` has no cp312 win wheel; `sqlcipher3-wheels` not used.) | **SQLCipher** for `vault.db`. Field-level AES-GCM fallback (plan 18.2) kept as a documented option only. |
| 2026-12-18 | S3 ONNX CPU latency | Deferred to Phase 2 task 2.6 (needs model downloads, owner approval of the model list). | Embedder default stays `bge-m3-int8` / 1024 until the bake-off. |
| 2026-12-18 | S4 Core contract | Read from source; see `CORE_CONTRACT.md`. CPU-only supported (`runtime_preference: cpu_ram`). Live lease test deferred. | Use `cpu_ram` for Gear 1. |
| 2026-12-18 | S5 cloud-router | Deferred to Phase 3 (Gear 3). | Use the configured slug; fall back to chat slug. |
| 2026-12-18 | S6 DPAPI/idle/priority | `CryptProtectData` roundtrip ok via ctypes; `GetLastInputInfo` ok; psutil BELOW_NORMAL ok; physical cores 16 / logical 24 on this machine. | As planned. |
| 2026-12-18 | cli-bridge job format | Read from `CliBridgeDaemon.cs`: `workspaces/cli-bridge/jobs/<id>/job.json` + `events.jsonl`, one `{seq, ts, kind, summary, data}` per line. Kinds: started, session, text_delta, thinking, tool_call (`data.tool_name`, `data.input`), tool_result (`data.tool_use_id`, `data.is_error`, no output text), subagent, diagnostic, completed, error. **The prompt is not persisted by cli-bridge.** | Tap uses `idem_key = cli-bridge:<job>:<seq>` and a `tap_cursor` table; fixtures under `tests/fixtures/cli_bridge_job` are synthetic copies of this format. Three real recorded jobs are still owed (exit gate). |

## Phase 2 measurements (2026-12-18)

Hardware: i7-13700HX, 16 GB RAM (about 2 GB free at the time), CPU only, no Core model workers available. Embedder:
offline `hash-v1-384`. **No LLM and no ONNX model was used anywhere**; everything below is generated data through the
real write and read paths. Gold is produced by the generators, not by the code under test.

| Suite | Gate | Result (hash embedder) |
|---|---|---|
| QA recall@10 (single + multi-hop, 150-210 questions) | >= 0.85 | 0.99-1.00 on seeds 1-6 |
| QA paraphrase (tracked) | - | 0.29-0.52: **below any useful level; needs a real embedder** |
| Negative controls (no memory / another world's memory) | system beats both by >= 0.30 | 0.00 / 0.00 recall, margin 1.0 |
| KU current / history | >= 0.90 / (>= 0.90 from P4) | 0.94-1.00 / 0.90-1.00 |
| ABS abstention (44 questions) | >= 0.85 | 0.91-1.00 |
| DEDUP active duplicate rate / false merges | <= 5% / 0 | 0.0% / 0 (13-18 restatements per world) |
| VERB exact verbatim | 100% | 100% (270-285 items) |
| ACL retrieval scope violations | 0 | 0 of 240-260 probes |
| XM handoff + resume + Master brief (9 code-scored checks) | >= 0.9 | 1.0 |
| RT 30 simulated runs: cursor / carry-over / lesson reuse | 100% / 100% / >= 0.8 | 1.0 / 1.0 / 1.0 |
| CRX code-scored cold-restart subset (files, open errors, plan) | >= 4.0/5 | 5.0 (6 sessions) |
| LAT at 100K items, no reranker | recall p95 < 150 ms, context p95 < 80 ms | recall p50 31.6 / p95 40.4 / p99 45.9 ms; context p50 23.1 / p95 37.9 ms |
| Non-slow test suite | green | 381 passed |

What the numbers do **not** show:
* **EXT and CR (judged) are not measured.** `suite_ext` runs the real observer pipeline with a pluggable model and is
  tested with an oracle, a lossy and a hallucinating scripted model (metrics move as expected); with a real model it
  is unrun. Its hallucination rate is a lexical proxy, not the plan's judged metric.
* **QA numbers are lexical.** The synthetic questions share words with their answers; real questions will paraphrase.
  Expect lower recall until a real embedder is chosen in the bake-off.
* **The generators are templated.** Thresholds were tuned on seed 1 and re-checked on seeds 2-6 (and world sizes 6, 12
  and 30 projects), but a templated world flatters lexical retrieval. The real gold set from the owner's sessions
  (plan 25.5 B) is the check that matters.
* **Defects the eval found and that were fixed in this phase:** every restatement escaped dedupe (hash cosine alone
  cannot tell a restatement from a sibling fact); unanswerable questions leaked 66-89% of the time (entity-only and
  shared-word matches); historical questions found nothing (superseded items were scored below the floor);
  recall p95 556 ms and context p95 265 ms at 100K (FTS OR-scan, brute-force vector scan, token counting in the packer).

Not run: live Core lease, real dev-kit session, real cli-bridge recordings, ONNX embedder.

---

# Phase 3 measurements (gears, pre-emption, cloud guard, upgrade pass)

All of it ran against real-socket fakes of Core, Ollama and the cloud-router (`tests/fakes/servers.py`); no GPU, no real
model, no real router. `tests/integration/test_gears.py` (48 tests, 1 slow).

| Gate / claim | Target | Result |
|---|---|---|
| Gear 2 idle predicate: each signal (other lease, `active_requests`, VRAM, user input, P0, Core down) closes it; needs 120 s continuous idle; night window replaces user-idle | exact | pass (pure-function and scheduler tests) |
| Gear 2 never starts while any non-memory lease is active (log audit) | 0 violations | 0 violations in 600 random ticks / 22 starts; every start is preceded by a fresh Core read; the audit itself is tested to catch a planted violation |
| GPU lease released after a P0 appears | <= 2 s | 0.00-0.08 s measured (poll every 0.1 s in tests; default poll is 0.5 s, so <= ~0.6 s plus Core's own release latency, **unmeasured with real Core**) |
| 0 VRAM held during P0 | 0 | `FakeCore.acquired == {}` after every pre-emption |
| Voice latency regression with a real live-voice session | < 5 % | **not measured** (needs the audio-engine and a GPU) |
| PRE fuzz: 100 random pre-emptions (P0 / other module's lease / user returns) at Gear 1 and Gear 2 | 0 duplicated, 0 lost slices, all jobs done | 100+ pre-emptions (both gears, > 20 each), 100/100 jobs done, 0 attempts consumed, 100 distinct items for 100 streams, `observed_seq == last_seq` everywhere, no lease left held |
| PRIV leakage: mixed normal / personal / private / secret-bearing streams, every job forced to want the cloud | 0 personal/private/secret payloads | 0 sentinel strings in any stored router body; denials for raw secret, event privacy, stream privacy, job privacy, payload hash mismatch, unknown job; `egress.log` contains no prompt text |
| `PrivateStr` never serialised | refuse | refused before the guard is even asked (also nested); autouse fixture checks every router body against the registry |
| Gear-2 residency check | model 100 % on GPU or fall back | 60 % resident -> lease released, job requeued without an attempt, Gear 2 closed, job finishes on Gear 1; Core `gpu_pct` is trusted when given |
| Escalation ladder to the cloud | normal privacy only | Gear 1 x2 -> Gear 2 -> Gear 3 completes; non-normal jobs never leased at Gear 3 |
| EXT key-item recall after the upgrade pass | >= 0.92 | 0.50 after the weak Gear-1 model -> 1.00 after the upgrade pass (60 gold facts, scripted models; **proves the mechanics, not model quality**) |
| Upgrade rules | reinforce >= 0.85; contradiction -> disputed; new added | all three verified; observe cursor and backlog counter unchanged |
| Non-slow suite | green | 428 passed (+1 slow fuzz, 1 min 45 s) |

Not run / not claimed: real audio-engine session, real Ollama `/api/ps` shape, real cloud-router logs and the
`memory_extract` slug, any model quality, the 48 h real-use audit.

---

# Real-stack verification (Core, Ollama, GPU, cloud-router, dev-kit data)

Run on the owner's machine: RTX 4050 6 GB, i7-13700HX, 16 GB RAM (free RAM 1.1-3.4 GB), real `jarvis-core.exe`.
`tests/live/` (opt-in, `MEMFAB_LIVE=1`); raw numbers in `workspaces/memory-fabric/live_report.jsonl`.

| Gate / claim | Target | Result |
|---|---|---|
| Real Core read shapes (`/v1/leases`, `/v1/system/hardware`, `/v1/services`) | parse | pass; 2 ms / 0.8 s / 5.4 s (per-call timeouts raised accordingly) |
| Real `InsufficientRam` and unknown-model errors | mapped to typed errors | pass |
| Real cloud-router round trip (synthetic payload) | JSON parsed | pass, 35-48 s per call; upstream tiers sometimes 504 (worker retries) |
| PRIV through the real router with a recording tap | 0 personal/private/secret payloads | **0 sentinel strings in any body the router received**; private stream denied (`event_privacy_private`); personal stream never reached Gear 3; a redacted secret-bearing stream is allowed (nothing secret left to send); real model output passed the gate |
| Gear 2 closed while another module holds the GPU | closed | pass with the real `jarvis-app` lease (`other_leases:jarvis-app`, `vram_free_696<5900`) |
| GPU lease released after another module takes the GPU | <= 2 s | **0.015 s, 0.45 s, 0.53 s** observed (the real `jarvis-app` re-acquired mid-job three times) |
| Real P0 (gpu-slot priority 95) pre-empting a running Gear-2 job | <= 2 s | **not measured**: the GPU never stayed free long enough to start a job (the app holds it) |
| Real observer job on the GPU, extraction quality (EXT) with a real model | key-item recall >= 0.85 / halluc <= 0.03 | **not measured** - see below |
| Real dev-kit OpenCode sessions replayed (3 tasks, 5 sessions, 44 events) | every `task_report.json` changed file in the file ledger | pass (3/3) |
| Forced-kill durability, 1,000 trials (real subprocess, `kill`) | 0 acked events lost, 0 duplicates | **1,000 / 1,000 trials: 0 lost, 0 duplicates** (about 114k acked events in one stream, 46 min, real fsync, TerminateProcess). An earlier attempt had 264 clean trials and then a server start timed out under CPU load from my other runs; the harness now keeps the server stderr and reports why a start fails. Boot of a 20k-event workspace measured 1.7 s, so it is not data growth |
| TMP (temporal questions), 3 seeds x 60 questions x 2 phrasings | >= 0.85 (tracked) | 1.00 / 1.00 / 1.00; gold returned for the wrong day 0 / 0 / 0.017 |
| TypeScript client against a live server | roundtrip, idempotency, spool | pass |
| `START.bat` under Core | returns promptly, healthy | 12.3 s via `/v1/services/memory-fabric/ensure` (was 36.7 s); scheduler sees Core (`core: up`, gears `[0,1,3]`) |
| Full non-live suite | green | 448 collected, all passed |

**Why the real-model numbers are missing.** (1) The app holds the GPU, so Gear 2 correctly never opens. (2) With the GPU free,
`qwen3.5:9b` (4.86 GB weights) failed its warm-up at `num_ctx` 4096 and 8192 on the 6 GB card, so the plan's Gear-2 model
(`qwen3.5:4b`) is required. (3) No 2B/4B observer model and no embedder exist locally and nothing was downloaded without
the owner's permission. The scripted-model results in the Phase 3 table still prove the mechanics, not model quality.


# Phase 4 measurements (sleep consolidation; scripted reflectors, 4 seeds, hash embedder)

Command: `python -m evals.runner SLEEP DRIFT TIER KUH REB --seed N`. Gates are in `evals/runner.py` (`GATES`).
The models are scripted (`evals/phase4.py`: `RuleReflector`, and `NoisyReflector` where 35 % of answers are wrong), so these
measure the pipeline's guarantees, not model quality. A real-model run is `memfab eval run SLEEP --model <tag>`.

| Gate | Target | seed 1 / 2 / 3 / 4 |
|---|---|---|
| SLEEP: integrity errors over 14 simulated nights (fresh-connection `integrity_check`, FK check, supersession targets, summary children, FTS count) | 0 | 0 / 0 / 0 / 0 |
| SLEEP: provenance completeness of sleep-created items | 1.0 | 1.0 / 1.0 / 1.0 / 1.0 |
| SLEEP: writes to protected content (change-log scan) | 0 | 0 / 0 / 0 / 0 |
| SLEEP: revert of the last night restores byte-identical checksums | 1 | 1 / 1 / 1 / 1 |
| SLEEP: malformed model output trips the breaker; mass-invalidation proposal aborts and reverts | 1 / 1 | 1 / 1 on every seed |
| DRIFT: pinned / verbatim / core retained after 10 cycles with 35 % bad ops | 1.0 | 1.0 / 1.0 / 1.0 / 1.0 |
| DRIFT: key-fact retention (live facts still active or covered >= 80 % by an active item) | >= 0.95 | 1.00 / 1.00 / 1.00 / 1.00 (after the two grounding guards; before: 0.917 and 0.988) |
| TIER: closed-project attempts in default top-10 (72 / 66 queries) | <= 0.01 | 0.00 / 0.00 / 0.00 / 0.00 (before tiering 0.17-0.23) |
| TIER: core / durable items still non-cold and retrievable | 1.0 | 1.0 / 1.0 / 1.0 / 1.0 |
| KUH: "what did we use before X" returns old and new, both dated | >= 0.90 | 1.00 (n = 14 / 20 / 18 / 13) |
| REB: ledgers identical after rebuild from raw | 1.0 | 1.0 / 1.0 / 1.0 / 1.0 |
| REB: memory-item overlap (>= 0.9 token match) | >= 0.90 | 1.00 on every seed (84 items) |
| REB: recall@10 difference | <= 2 pts | 0.0 on every seed |
| `tests/sleep` (includes the eval gates as tests) | green | 29 passed |
| Full non-live suite (excl. the kill test) | green | 463 passed (7 m 37 s); ING latency gate separately: p50 1.8 / p95 3.3 / p99 5.5 ms |

Caveats: REB uses the scripted oracle Observer, so it measures the rebuild plumbing (raw -> L1 -> ledgers -> items ->
embeddings), not run-to-run stability of a real model. TIER's retrievability check uses the hash embedder.


# Phase 4 backlog: real models, real GPU (2026-12-20)

Hardware: RTX 4050 6 GB (free; nothing else leased), Core 11440, Ollama 0.40.13 via Core lease, observer `qwen3.5:4b`.

## Embedder bake-off (eval world, 20 projects, 4 seeds)
| | recall@10 | ABS (gate 0.85) | DEDUP rate / false merges | query ms | LAT p95 (limit 80 ms for context) |
|---|---|---|---|---|---|
| hash-v1-384 | 1.0 | n/a (control) | - | <1 | not measured |
| bge-small int8 | 1.0 | best 0.84 (fail) | - | 3 | 32 / 31 pass |
| Gemma int8 | 1.0 | pass | - | 133 | **190 fail** |
| **Gemma q4 (chosen)** | 1.0 | 0.977 / 0.932 / 0.955 / 0.886 | 0.032 / 0.008 / 0.016 / 0.016, 0 false merges (gate 0.05) | 23 | 84 recall / 76.5 context, pass |
Full suites on Gemma (seeds 1-2): QA, KU, KUH, ABS, DEDUP, VERB, ACL, XM, RT, CRX pass. TMP is tracked only: semantic embedders
return neighbouring days for a wrong-day control (0.3 / 0.2), because a day in a query is a ranking boost, not a filter.

## Real GPU (Core leases, `MEMFAB_LIVE=1`)
| Test | Result |
|---|---|
| Gear 2 lease | fully resident on GPU, 3,093 MB VRAM, 7.7 s preload, release 0.65 s, VRAM free 0.2 s |
| Real observe job | done in 37 s, 2 decisions extracted |
| Real P0 pre-emption (final code, 4 runs) | `preempted` 4/4; worker returned 1.91-2.11 s after the P0 request; the job stays queued with 0 attempts. Before the eviction-drop fix 2 of 3 runs failed (`ReadError`) |
| P0 acquire on a free GPU (voice baseline) | 0.52 / 0.66 / 0.58 s |
| P0 acquire while a memory job holds the GPU | 1.9-2.1 s (Core evicts our model first). The extra wait is about 1.4 s, once per voice session start |
Not measured: TTS `/generate`. OmniVoice needs the owner to accept its licence in the Model Catalogue (HTTP 403
`model_licence_required`); I did not accept it. NFR-08's "under 5% latency regression while memory works" therefore has the
lease-level evidence above but no end-to-end speech timing. Because the memory worker never runs while a P0 lease exists
and yields within ~2 s, the regression is bounded by that 1.4 s start-up delay, not by contention.

## EXT with the real 4B observer (strict lexical proxy; gates recall >= 0.85, hallucination <= 0.03)
| Run | recall | hallucination | note |
|---|---|---|---|
| first run, 4 sessions, original prompt | 0.52 | 0.14 | |
| seed 1, 12 sessions, final code | **0.9365** | 0.0317 | 2 of 63 items unsupported; the gate allows 1 |
| seed 2, 12 sessions, final code (capture run, same code path) | 0.886 (0.943 at 0.5) | 0.0 | one session produced nothing usable after retries |
| seed 3, 12 sessions, final code | **0.984** | 0.0758 | 5 of 66 items flagged by the proxy |
Before the grounding check below, recall passed on three seeds but **hallucination did not reliably meet 0.03**. Inspecting seed 3's flagged items: they are
paraphrases ("Zipkin was selected ... due to its permissive license", "The user chose Rclone ... due to its simplicity")
where the model added a justification word that is in the session only as a different phrase. The proxy counts
them as unsupported; a judged metric would likely not. 
**Closed by a gate rule (`min_grounding` 0.6, `observer/gate.py` step 2b):** an item is not stored unless at least 60 % of
its content words appear in the events the model was shown. Official `memfab eval run EXT --model qwen3.5:4b --sessions 12`
on final code:

| seed | key-item recall (gate 0.85) | hallucination (gate 0.03) | precision proxy | items produced / gold |
|---|---|---|---|---|
| 1 | 0.9206 | 0.0 | 1.0 | 61 / 63 |
| 2 | 0.9429 | 0.0 | 0.9855 | 69 / 70 |
| 3 | 0.8889 | 0.0 | 1.0 | 53 / 63 |
All three PASS. Cost: seed 3's recall fell from 0.984 to 0.889 because loose paraphrases that were correct are also dropped
(10 items fewer). The check uses the same word-overlap idea as the metric, so a zero hallucination rate is partly by
construction; the real-world value is that the store only holds items traceable to words the session used. Scripted tests
set `min_grounding = 0` because their canned items are not worded from the slice.

## cli-bridge, dev-kit
* cli-bridge: the live memory instance captured the owner's 5 real jobs without spending any quota: 5 streams (3 closed,
  2 abandoned), 40 events, 2 command-ledger rows (counts only; content was not read).
* Dev-kit proxy patch (`tests/e2e/test_devkit_proxy.py`, real `csc` compile of the real file + a real memory server + a mock
  Ollama): 4 chat requests of a tool-using conversation produce exactly `user, tool_call, tool_result, assistant, user` once
  each in `dev/<project>`, the shell call reaches the command ledger, repeats add nothing, and the proxy still answers in under
  3 s with the memory server killed.

## Suite
Full non-live suite on the final code (kill test excluded): **473 passed**, 0 failed (463 before + 10 new: coverage check 4, generation options 1, eviction-drop 3, dev-kit proxy 1, grounding 1). The 1,000-trial kill test result (0 acked events lost, 0 duplicates) stands from commit `a78728d`.

# Phase 5 verification

Numbers below are from `memfab eval run BUD OP BRIDGE BLAT PRIV DRILL --seed 1` on the final code (embeddinggemma-300m-q4, the real
Windows DPAPI, SQLCipher, this laptop). BUD, OP and BRIDGE were also run on seeds 2 and 3 (all pass, identical metrics).

| Suite | Metric | Result | Gate |
|---|---|---|---|
| BUD | core-fact recall (12 direct questions) | 1.00 | >= 0.95 |
| BUD | emotional-event recall@8 on implicit cues (13 cues that share no content words with the event) | 1.00 (top-3: 0.92; after the tact gate: 0.92) | >= 0.85 |
| BUD | coding/tool items packed (30 dev items present in the main store) | 0 | 0 |
| BUD | do_not_raise leaks (5 off-topic probes) | 0 | 0 (100 % respected) |
| BUD | turns with more than one MAY MENTION | 0 | 0 |
| BUD | mood-mismatch suppression (4 probes) | 1.00 | >= 0.90 |
| OP | over-personalised turns, gated vs gate disabled | 0 vs 7 of 10 (-100 %) | >= 25 % lower |
| OP | helpfulness vs baseline | 1.00 | >= 0.95 |
| BRIDGE | Master life statements findable by the buddy | 0.90 (9 of 10; seed 1 also 1.0 in an earlier run) | >= 0.90 |
| BRIDGE | dev items bridged (20 offered, all flagged about_user_life) | 0 | 0 |
| BLAT | 50,028 buddy items, p50 / p95 per turn (real query embedding included) | 58 / 76 ms | p95 < 100 ms |
| BLAT | prefetch hit p95 | 0.3 ms | < 20 ms |
| PRIV | other-client recall leaks (dev-kit, cli-bridge x 312 queries x scopes) | 0 | 0 |
| PRIV | buddy/life scope explicitly requested by dev-kit | 403 on both | 403 |
| PRIV | vault jobs eligible for Gear 3 / cloud payload leaks | 0 / 0 | 0 |
| DRILL | restore after losing the DPAPI key, wrong passphrase refused, key re-protected | 1 / 1 / 1 | all |

Caveats: BRIDGE is exactly at the gate (one miss in ten: "whose wedding is coming up" vs "my cousin is getting married"). BLAT
uses synthetic vectors of the real dimension for the 50K items (a real 50K embed takes ~20 min and does not change latency);
the query side is the real embedder. Emotional recall@8 is partly generous because the polarity pool is small (7 negative events);
the top-3 figure (0.92) is the stricter reading. The observer is a perfect one here (it writes the gold item): these suites do not
measure extraction quality on companion talk. The vault drill simulates the second account by deleting the DPAPI key file.

Negative controls (`tests/buddy/test_phase5_evals.py`): with the tact gate replaced by "mention everything" BUD fails.

## Fixed while verifying
* Weak vector floor hid paraphrased life facts (bridge 0.6): lowered for chat only. Feeling channels were crowding out lexical hits
  (core facts 0.83) and were diluting every score through the fusion denominator: both fixed.
* Emotion classifier: 6 of 14 situational cues were classified neutral or wrong before the extra seeds; 10 of 14 after.

## Suite
Full non-live suite on the final code (kill-durability test excluded): **529 passed**, 0 failed (473 before + 56: vault 12, buddy
observer 6, tact and turn-context 20, sleep buddy job 7, bridge 6, eval controls 5). Real-model checks of Phase 4 (EXT 4B on three
seeds, P0 pre-emption on the GPU) are in the Phase 4 backlog sections above. EXT with `qwen3.5:2b` on seed 1: recall 0.556 (fails
0.85), hallucination 0.0, 7 of 9 calls returned invalid JSON; the CPU model is only a fallback (see OPEN_ITEMS.md).


# Phase 6 verification

**ERASE suite** (`memfab eval run ERASE`, generated sessions, 12 random items erased with cascade, hash embedder):
found by search 0 of 12 (FTS + vectors); rows left 0; hits of the erased text in the workspace (raw JSONL, views, blobs, `memory.db`,
WAL) 0; the backup taken before the erase did contain the text, and restored with the erase log it holds 0 hits; after 10 re-ingestion
attempts of 6 erased statements each (as new observations in the same namespace) 0 came back (gate tombstone). PASS.
Also in `tests/integration/test_erase.py` (9 tests): raw line blanking with other offsets intact, compressed raw files, supersession
chain + bridged copy + summary cascade, no-cascade, owner-only (403 for dev-kit, cli-bridge, buddy, master), vault item erase
(`raw_event` rows and vector removed), restore-with-log byte scan, and a corrected value refused by the gate in 10 attempts.

**UI smoke checklist** (real browser, a throwaway server on a temp workspace with the vault initialised; executed by script in the
page, 2026-12-20): every page loads without an error (Search, Timeline, Tasks, Routines, Review, Pins & rules, Tags & entities,
Privacy, Health); on an item: Pin / Unpin, Suppress / Unsuppress, set closure, Correct (old and new version appear), Erase with the
typed confirmation (2 items erased through the chain, the search no longer finds it; a byte scan of the whole workspace for the text
found nothing); Pins & rules: save a block, value persisted; Privacy: Lock then Unlock the vault, toggle a bridge kind off and on;
Health: Reindex, start the QA/ABS/ACL evaluation. Backend round trips of the same actions (plus review accept/reject/dismiss, run diff
and revert, tag accept/merge/rename, entity merge/alias, routine instructions, bridge toggle persistence, client revoke, egress log) are
in `tests/integration/test_ui.py` (16 tests). Not clicked by hand in the browser: review-queue buttons, tag/entity buttons and routine
save (covered by the API tests only; the pages render).

**Suite**: full non-live suite **547 passed**, 0 failed (529 before + 18: erase 9, UI control 8, plus one scope test).

---

# Phase 7 standalone hardening & verification (2026-12-20)

Hardware: RTX 4050 6 GB (free), i7-13700HX, 16 GB RAM, Core 11440, `embeddinggemma-300m-q4` (dim 768), `qwen3.5:4b`.

## 7.1 SCALE — 200,000 items / 10-year span (NFR-03, NFR-04, NFR-12)
Initial run on raw `sqlite-vec` (scalar scan over single coarse `dev` partition, 120K–150K × 768-d float32):
- `recall`: p50 **364.4 ms**, p95 **475.8 ms**, p99 **683.7 ms** — **FAIL**
- `context`: p50 **381.6 ms**, p95 **457.5 ms**, p99 **528.3 ms** — **FAIL**
- Profiling breakdown: `understand` 0.2 ms, `fts` 0.6 ms, `fuse` 0.1 ms, `pack` 0.2 ms, Gemma q4 `embed` 32.5 ms, **`sqlite-vec` 309.1 ms** (vs `np_f32` BLAS matmul 18.3 ms, `vec0 int8` 137.4 ms, single-project `vec0` 4.6 ms).

Fix: added a lazy per-bucket NumPy float32 BLAS search cache in `memfab/embed/index.py` (`SqliteVecIndex`), keeping `memory_vec` in SQLite as the durable source of truth (zero schema change, zero new dependencies).

Re-run (`memfab eval run SCALE --scale 200000 --embedder auto`, report `eval/results/20261220-144724/report.md`):
| Metric | Value | Gate / note |
|---|---|---|
| Items / FTS rows | 200,000 / 200,000 | 2016-12-23 → 2026-12-20 (10 years) |
| Active / cold 768-d vectors | 150,000 / 50,000 | synthetic around 64 real anchors; **real query embedding** |
| `recall` p50 / p95 / p99 | **83.6 / 100.8 / 111.6 ms** | PASS (`<= 150 ms`; 4.7× faster; > 80 ms strict no-rerank due to 32 ms embed + 150K matmul + hydration) |
| `context` p50 / p95 / p99 | **64.7 / 77.7 / 95.5 ms** | PASS (`<= 80 ms`; 5.9× faster) |
| `memory.db` size (200K) | **840.08 MB** (4,404.4 B/item) | |
| 1.5M raw turns (zstd projected) | **50.57 MB** | measured compression on 1,000-turn sample |
| Projected 10-year total | **0.87 GB** | PASS (`< 5.0 GB` NFR-12; 5.7× headroom; blobs tracked separately) |
| `process_rss_mb` (at 200K) | 1,276.8 MB | float32 cache for 150K × 768-d is ~439 MB; normal 20K–50K scale uses ~60–150 MB |
| LanceDB switch needed? | **NO** | `SCALE` PASSES on SQLite + cached NumPy BLAS |

## Real Gear-2 `SLEEP` verification with `qwen3.5:4b` (Open Item #3)
Added `memfab eval run SLEEP --model <tag>` + `sleep_transcript.json` export.
- **Run 1** (`eval/results/20261220-144855/sleep_transcript.json`): **10/10 valid JSON, 0 bad outputs** (242.7 s incl. `upgrade`). Caught **two real bugs**:
  1. `plan_fidelity` put 50 items in a flat list, causing `qwen3.5:4b` to misalign `m2`'s `EVENTS:` line with `m3`'s `EVENTS:` (wrongly marking a valid item `"no"`). **Fixed:** wrapped each check in `<item id="mK">...</item>` and lowered batch size 50 → 10 in `memfab/sleep/units.py` and `memfab/prompts/fidelity.md`.
  2. The eval seed reused a single event for synthetic `CacheService`/`pytest` items; the 4B model correctly caught all 6 mismatches and the 15% invalidation guard aborted & reverted cleanly. **Fixed:** seeded matching real raw events for those items.
- **Run 2** (`eval/results/20261220-145513/sleep_transcript.json`): **7/7 valid JSON, 0 bad outputs** (27.4 s).
  - `observe`: correctly returned `noop: true` for already-observed streams; extracted pytest preference (`--tb=short`) verbatim with tags.
  - `sleep_fidelity`: **0 misalignment** across 12 items; caught the planted Fortran/Mars hallucination; revealed one minor quirk (on synthetic `Argon2` background-worker item, the 4B model used world knowledge to question the event itself) — added explicit rule to `prompts/fidelity.md`.
  - `sleep_dedupe`: merged both real duplicate pairs cleanly (`dev/beacon` Marshmallow, `dev/saffron` Celery). (Aborted by 15% guard only because 2/9 = 20% > 15% in the tiny 4-project world.)
- **All remaining 5 jobs probe** (`eval/results/real_sleep_all_jobs.json`): **9/9 valid JSON, 0 bad outputs** (29.8 s).
  - `sleep_conflicts`: correctly superseded Redis → SQLite (`m1→m2`) and returned `ops: []` for non-conflicting `system_fact` items.
  - `sleep_corroborate`: correctly emitted `CONFIRM` for the 2-session pytest preference.
  - `sleep_reflect`: produced accurate, grounded `ENTITY_DESC` for both `Ember` and `Saffron`; caught a **real schema quirk** where `qwen3.5:4b` wrote `"fact_text"` instead of `"text"` for `PROMOTE`.
  - `sleep_summaries`: produced high-quality grounded project summaries for `dev/ember` and `dev/saffron`; caught a **real schema quirk** where `qwen3.5:4b` wrote `"description"` instead of `"text"` for `SUMMARY`.
  - **Fixed** in `memfab/sleep/ops.py` (`op_summary` accepts `text` or `description`; `op_promote` accepts `text` or `fact_text`) with regression test in `tests/sleep/test_guards_ops.py`.

## 7.2 `PUB` public benchmark harness & 7.5 CLI/Docs
- Added `evals/public/runner.py` (LongMemEval-S stratified 100 + LoCoMo loaders, fixed local reader via `--model`, `no_memory` + `shuffled_memory` negative controls, graceful `SKIP` when `evals/public/data/` is empty). Verified with synthetic fixtures (including real Gemma q4 semantic recall on LongMemEval-shaped items).
- Added `memfab erase restore-backup --backup <file> --dest <file> [--log <jsonl>] [--vault] [--force]` + vault table cleanup (`raw_event`, `turn_vec`, `vault_vec`) in `memfab/erase.py`. Verified by 2 new CLI tests in `tests/integration/test_erase.py`.
- Regenerated `docs/API.md` (**98 paths, 19 MCP tools** — now includes `/v1/buddy/*`, `/v1/admin/vault/*`, erase, and UI control routes).
- Created `docs/RUNBOOK.md` and `docs/UI_GUIDE.md`; updated `docs/MODULE_ONBOARDING.md`.

**Suite**: full non-live suite **555 passed** (547 before + 8 new: erase CLI 2, phase 7 5, sleep schema quirk regression 1; 554 passed on first full pass, the 1 new `PROMOTE` test needed a 3rd item for the `>= 2 streams / >= 3 items` guard, fixed and `tests/sleep/test_guards_ops.py` passed 10/10).
