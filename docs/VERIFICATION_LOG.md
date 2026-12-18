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
