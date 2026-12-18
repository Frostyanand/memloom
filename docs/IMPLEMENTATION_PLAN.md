# Jarvis Memory Fabric — Consolidated Research, Architecture & End-to-End Implementation Plan

| | |
|---|---|
| **Module id** | `memory-fabric` |
| **Suggested repo** | `Frostyanand/Jarvis-Memory-Fabric` (independent repo, like every other fabric module) |
| **Port** | `11442` (HTTP + SSE), plus stdio MCP via `MCP_SERVER.bat` |
| **Language / runtime** | Python 3.12 provisioned by the fabric's portable `core/toolchain/uv.exe` |
| **Primary target machine** | Windows 11 laptop, RTX 4050 6 GB VRAM, 16 GB RAM (fabric tier `laptop_6gb`) |
| **Document version** | 1.0 — 2026-12-18 |
| **Status** | Approved design; ready for implementation |

---

## 0. How to use this document (read first if you are the implementing agent)

You are building a new module for an existing system you have never seen. This document is self-contained: it restates everything about the host system that you need, every requirement the owner stated, every design decision taken (and why), the exact data model, algorithms, prompts, APIs, integration steps, tests, and a phase-by-phase plan with exit gates.

**Rules of engagement**

1. **Follow the phases in order** (§24). Do not start a phase until the previous phase's exit gate passes, and keep every earlier test suite green (regression rule).
2. **Never invent facts about the host system.** Where this document says *"VERIFY"*, read the referenced source in the fabric repo (e.g. `core/scripts/src/JarvisCore.cs`) and record what you found in `docs/CORE_CONTRACT.md` or `docs/VERIFICATION_LOG.md` before coding against it. All host-system calls go through adapter classes (§15.2) so that a mismatch is fixed in one place.
3. **Spikes before commitments.** Phase 0 contains technical spikes (sqlite-vec loading, SQLCipher wheels, ONNX models, Ollama-on-CPU via Core). If a spike fails, use the documented fallback; do not silently pick something else.
4. **Determinism where exactness matters.** Files, commits, exit codes, errors, cursors, task status: always written by code, never inferred by an LLM.
5. **Never send `personal`, `private` or `secret` data to any cloud endpoint** — including in tests. Tests use synthetic data; the cloud egress guard (§15.6) must be active in every environment.
6. **Add-only memory.** No code path may UPDATE a memory item's `text`, `verbatim`, `type`, `subtype` or provenance in place. Changes are new items that supersede old ones. The only destructive operation is the user-initiated `erase` (§22.5).
7. **Ask the owner** only for things listed in §26.3 (open items). Everything else is decided here.
8. Keep a running `docs/IMPLEMENTATION_LOG.md`: per task, what was done, deviations, and test results.

**Document map**

| § | Content |
|---|---|
| 1 | Host system (Jarvis-Automation-Fabric) — what you must know |
| 2 | Requirements (functional, non-functional) with IDs |
| 3 | Research summary and the evidence behind each decision |
| 4 | Design decisions register (final) |
| 5 | Architecture overview (processes, layers, gears) |
| 6 | Repository and workspace layout |
| 7 | Configuration |
| 8 | Data model (full DDL) |
| 9 | Namespaces, access control, trust tiers, privacy classes, life bridge |
| 10 | Write path L0–L1: ingest and deterministic processing |
| 11 | Ledgers: task, artifact, command, error, routine |
| 12 | Observer (L2): batching, prompt, schema, validation, conflicts |
| 13 | Embeddings and indexing |
| 14 | Retrieval and context assembly |
| 15 | Compute gears, scheduler, Core and cloud-router integration |
| 16 | Sleep-time consolidation (nightly) and its safety guards |
| 17 | Retention classes, salience decay and tiers |
| 18 | Buddy (companion) memory: vault, latency, tact layer |
| 19 | HTTP API and MCP specification |
| 20 | Client libraries and per-module integration |
| 21 | Memory UI |
| 22 | Security, privacy and user control |
| 23 | Operations: logging, backups, migrations, rebuilds, CLI |
| 24 | Phase plan with tasks, tests and exit gates |
| 25 | Evaluation and testing (infrastructure, suites, metrics, thresholds) |
| 26 | Risks, assumptions, open items |
| 27 | Appendices (prompts, schemas, regexes, templates, sources) |

**Glossary**

| Term | Meaning |
|---|---|
| Event | One raw record of something that happened (a user prompt, an assistant message, a tool call/result, a voice turn, a status change). Immutable. |
| Stream | An ordered sequence of events belonging to one session/job/run/conversation. |
| Memory item | A distilled, typed, dated, self-contained statement derived from events, with provenance. Add-only. |
| Provenance | Links from a memory item to the exact event IDs that support it. |
| Ledger | Deterministic, code-maintained state tables (tasks, files touched, commands, open errors, routine cursors). |
| Observer | Background small-LLM job that turns filtered event slices into memory items and ledger ops. |
| Reflector / sleep jobs | Background consolidation (dedup, conflicts, summaries, skills, user model) at idle/night. |
| Upgrade pass | A bigger model re-observes slices first processed by the small model; results merge add-only. |
| Gear | Compute level: 0 = no model, 1 = CPU small model, 2 = GPU bigger model when Core idle, 3 = cloud-router. |
| Namespace | Topic-based area a memory belongs to (`dev/<project>`, `ops/<routine>`, `life`, `buddy`, …). |
| Scope | The set of namespaces a client may read or write. |
| Trust tier | S0 user-direct, S1 tool-verified, S2 agent-inferred, S3 external/untrusted. |
| Privacy class | `normal`, `personal`, `private`, `secret` — controls storage location and cloud eligibility. |
| Life bridge | Rule that copies life-relevant items from Master/ops/voice streams into the `life` namespace so the buddy can see them. |
| Packet | The token-budgeted text block returned to an agent for injection into its prompt. |
| Block | A pinned, size-limited text always included for a given consumer (rules, persona, user card, task state). |
| Bi-temporal | Each fact has *valid time* (when it was true) and *record time* (when the system learned it / replaced it). |
| Tombstone | A record of a rejected value that must never be re-extracted. |
| P0 | Core's protected high-priority leases (priority ≥ 90: live voice 95, telephony 98). Memory work must always yield. |

---

## 1. Host system: Jarvis-Automation-Fabric (what you must know)

### 1.1 What the fabric is

A Windows-first, zero-global-install, modular local-and-cloud AI operating fabric. A central **Core broker** handles infrastructure only; capabilities live in independent module repositories plugged into `modules/`. Nothing is installed globally (no global Python, no registry, never Ollama's default port 11434).

```text
Jarvis-Automation/                         <-- root fabric repo
├── SETUP.bat / START.bat / STOP.bat / CHECK.bat
├── scripts/ setup.ps1 start.ps1 stop.ps1 check.ps1
├── core/                                  <-- Core broker (:11440), C# compiled with .NET Framework 4.x csc.exe
│   ├── scripts/src/JarvisCore.cs          <-- READ THIS for the real lease/service API (VERIFY items)
│   ├── runtime/ollama/                    <-- shared portable Ollama + CUDA runtime
│   ├── toolchain/uv.exe + python/         <-- portable Python toolchain (use this)
│   ├── tools/ sqlite3.exe rg.exe
│   └── state/ models_index.json, leases
├── modules/
│   ├── modules.json                       <-- module registry (git URL, port, startup policy, TTL, RAM)
│   ├── cloud-router/                      <-- cloud LLM gateway (:11437 built-in C#, :3001 FreeLLMAPI)
│   ├── Portable_Agentic-dev-kit/          <-- coding agent kit (OpenCode, Claude Code harness, :11435/:11436)
│   ├── audio-engine/                      <-- speech/voice studio (:11460)
│   ├── cli-bridge/                        <-- native claude/codex/agy CLI job runner (:11443–11449)
│   └── memory-fabric/                     <-- THIS MODULE (new)
└── workspaces/<module>/                   <-- all runtime state per module
```

The parent repo's `.gitignore` excludes `modules/*/` except `modules/modules.json`; `SETUP.bat` clones missing modules from `modules.json`.

### 1.2 Core broker facts relevant to memory (port 11440)

| Capability | Endpoint(s) | Use in memory-fabric |
|---|---|---|
| Hardware probe | `GET /v1/system/hardware` | GPU free VRAM, RAM, tier detection |
| Model scan | `POST /v1/models/scan`, `GET /v1/models` | Core indexes `modules/*/models/`; our GGUF/ONNX models live in `modules/memory-fabric/models/` |
| Leases | `/v1/runtime/acquire`, `heartbeat`, `report`, `release`, `snapshots`, `restore`, `stop-all` | Acquire Ollama workers (ports 11451–11489) for Gear 1/2; heartbeat while running; release when done |
| Admission / priorities | `409 insufficient_ram`, `409 busy_with_p0` (P0 = priority ≥ 90) | Memory jobs use low priorities (Gear 1: 15, Gear 2: 20) and must back off on 409 |
| Services | `/v1/services`, `/v1/services/<id>/ensure`, `/touch`, `/stop`, `/v1/services/evict-idle`, `/v1/services/ensure-essential` | Idle detection (active leases, active requests); our module is `essential` |
| Reverse proxy | `ANY /modules/<id>/<path>` | Other modules may reach us through Core; we also listen directly on 127.0.0.1:11442 |
| Core MCP | `core_status`, `list_modules`, `ensure_module`, … | Not needed by memory-fabric itself |

> **VERIFY (Phase 0):** exact request/response JSON for `/v1/runtime/acquire|heartbeat|release`, the lease types (`ollama`, `llama-server`, `gpu-slot`, `managed-worker`), whether an Ollama lease can be CPU-only, how Core reports "idle", and whether the reverse proxy forwards the `Authorization` header. Record in `docs/CORE_CONTRACT.md`. Use `modules/Portable_Agentic-dev-kit` source as a reference client of these APIs.

Local inference conventions already used across the fabric: `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`. Hardware tiers: `laptop_6gb`, `mid_12gb`, `workstation_24gb`.

### 1.3 Existing modules (integration targets)

| Module | Port | What it produces that memory must capture | Integration point (§20) |
|---|---|---|---|
| `cloud-router` | 11437 / 3001 | — (it is a *consumer service* for Gear 3) | `POST /route/<slug>` or OpenAI-compatible `/v1/chat/completions` |
| `Portable_Agentic-dev-kit` | 11435 / 11436 | Coding sessions: prompts, responses, tool calls/results (OpenCode via C# `ollama-tool-proxy.exe` on :11436; isolated Claude Code harness); maintains PLAN.md/TASKS.md/NOTES.md/REPO_MAP.md; currently prunes tool history beyond latest 6 calls | Proxy logging + Claude Code hooks + context injection at session start + block-aligned masking change |
| `cli-bridge` | 11443 (scan 11443–11449) | Multi-hour jobs with normalized `workspaces/cli-bridge/jobs/<job_id>/events.jsonl` (`started, session, text_delta, thinking, tool_call, tool_result, subagent, diagnostic, completed, error`), `git_head_before` | **Tap** inside memory-fabric that tails those files — no cli-bridge changes needed |
| `audio-engine` | 11460 | Voice conversation turns, diarized meetings, prosody metadata | Posts turns to memory-fabric |
| Master Agent (future) | — | User↔Master conversations, delegations, scheduled routines | MCP tools; source of the life bridge |
| Chat Buddy (future) | — | Companion conversations (text/voice) | Buddy API (§18), encrypted vault |

### 1.4 The new module contract (every fabric module follows this)

1. Windows entrypoints: `SETUP.bat`, `START.bat`, `STOP.bat`, `CHECK.bat`, `MCP_SERVER.bat`.
2. Fabric-aware paths: if `../../core` exists → fabric mode: use `../../core/toolchain/uv.exe`, state in `../../workspaces/memory-fabric/`. Otherwise standalone mode: `./core` fallback (or a configured uv path) and `./workspace/`.
3. `GET /health` → `{"ok": true, ...}`.
4. Entry in `modules/modules.json` (§20.9).
5. Use `cloud-router` for any cloud LLM calls; never embed provider SDKs or keys.

---

## 2. Requirements

Requirement IDs are referenced by tests (§25) and phase gates (§24). "Owner" = the project owner.

### 2.1 Functional requirements

| ID | Requirement (owner's intent, consolidated) |
|---|---|
| FR-01 | **Never forget.** Every event any module reports is stored losslessly (except secrets, which are redacted) and kept forever unless the owner explicitly erases it. Storage size is not a constraint (local SSD). |
| FR-02 | **Intelligent selection.** The system itself decides what is important: decisions, plans, current stage, remaining work, user priorities/constraints, what was tried, failures and causes, fixes, procedures, facts about user/system/world, emotional and relational content, commitments. Noise (raw tool JSON, listings, retries, pleasantries) is not distilled. |
| FR-03 | **Classify, structure, tag.** Every distilled item has a type/subtype, namespace, entities, controlled tags, importance, emotion (where relevant), sensitivity, dates and provenance. A maintained tag taxonomy and entity index exist and stay clean over years. |
| FR-04 | **Rolling compaction for agents.** Long agent sessions are continuously compacted in the background so that agents with small context windows always have a compact, accurate view (intent, plan, stage, done, left, decisions, failures, files, errors). The owner's "~200-turn bucket" is implemented as: recent raw window kept by the agent + background slice-based distillation (§10–§12). |
| FR-05 | **Any module can connect** via HTTP or MCP with a uniform, documented API and client libraries; onboarding a new module requires no changes to memory-fabric code. |
| FR-06 | **Grounding for agentic flows.** Coding agents, cli-bridge jobs, browser tasks and long automations can resume after any context reset/restart/handoff from memory alone. |
| FR-07 | **Daily routines continue where they left off** (cursor, carry-over items, last-run summary, global instructions, lessons). |
| FR-08 | **Cross-module coordination.** Memory is organized by topic (project/routine/life), not by producing module, so modules working on the same project share state (dev-kit ↔ cli-bridge ↔ Master handoffs). |
| FR-09 | **Module isolation.** A module only searches namespaces it is allowed to read (e.g. the dev-kit never sees audio-engine or buddy data). |
| FR-10 | **Short-term vs long-term.** Recent/active material is fast and prominent; old operational detail fades from default retrieval but remains retrievable on explicit request. |
| FR-11 | **Importance-aware retention.** Personal/autobiographical/emotional memories (e.g. a childhood story or trauma told years ago) never fade; old tool steps do. |
| FR-12 | **Retrieval on demand.** Agents can ask for compacted relevant memory within a token budget and can ask for more detail (expand down to the raw events). |
| FR-13 | **Open-ended retrieval for the buddy.** Before every buddy reply, the system automatically finds relevant memories from the message alone (no explicit query), with an always-on user card, and applies tact (mood fit, closure, silent grounding, no over-personalization). |
| FR-14 | **Buddy privacy.** Buddy memories are encrypted at rest, local-only, readable only by the buddy (and the owner via UI). Buddy does **not** see coding-session memories. |
| FR-15 | **Life bridge.** Life-relevant things the owner tells the Master Agent (and other general, non-coding streams) become visible to the buddy. |
| FR-16 | **Real-time vs sleep.** Necessary work happens immediately (capture, ledgers, indexing, light distillation); heavy consolidation happens when idle or at night ("sleep"). |
| FR-17 | **Light on resources.** Memory runs on CPU while the owner works; never uses GPU/VRAM while other heavy work runs; uses bigger local models when Core is idle; uses cloud-router for hard cases whose privacy class allows it. |
| FR-18 | **Memory UI.** A small local web UI to search, inspect, review, pin, correct, suppress, erase memories, see tasks/routines, review nightly changes and see health. |
| FR-19 | **User control.** Correct, pin, suppress, set "don't bring up", erase (true deletion), incognito streams. Corrections can never be silently re-learned (tombstones). |
| FR-20 | **Robust and self-verifying.** A proper evaluation and testing system measures how well memories are formed, stored and accessed, continuously. |

### 2.2 Non-functional requirements

| ID | Requirement | Target |
|---|---|---|
| NFR-01 | Ingest latency (`POST /v1/events`, single event, warm) | p95 < 20 ms, p99 < 50 ms |
| NFR-02 | Durability | 0 acknowledged events lost across 1,000 forced-kill trials |
| NFR-03 | Coding/agent recall latency (`/v1/recall`, `/v1/context`, warm, 100K items) | p95 < 150 ms with rerank; < 80 ms without |
| NFR-04 | Buddy turn-context latency (warm, vault unlocked, 50K buddy items) | p95 < 100 ms; prefetch-hit p95 < 20 ms |
| NFR-05 | VRAM usage while any non-memory lease is active or user active | 0 bytes |
| NFR-06 | CPU usage while user active | worker threads ≤ physical cores − 2 (min 2), BELOW_NORMAL priority, ≤ 1 model job at a time |
| NFR-07 | Idle RAM (API process, embedder loaded) | ≤ 900 MB; API without embedder ≤ 150 MB |
| NFR-08 | P0 non-interference | live-voice latency regression < 5 % with memory worker active |
| NFR-09 | Privacy | 0 private/personal/secret payloads ever leave the device (hard gate) |
| NFR-10 | Access control | 0 cross-scope reads/writes in ACL test suite (hard gate) |
| NFR-11 | Portability | Windows 11, no global installs, no admin rights, no services/daemons outside the fabric |
| NFR-12 | Longevity | 10-year projection: < 5 GB disk for databases + raw JSONL (large tool-output blobs are tracked separately, §27.1); recall latency targets still met at 200K items |
| NFR-13 | Rebuildability | All derived data can be regenerated from raw logs |
| NFR-14 | Observability | Health, stats, backlog lag, gear in use, eval scores visible in UI and `/v1/stats` |

### 2.3 Decisions explicitly made by the owner during design

- Main machine is the 6 GB VRAM laptop; memory stays light and CPU-first; bigger models only when Core is idle; cloud-router allowed for complex cases.
- Memory is the foundation of the whole project (chatting, long coding sessions, long automations, browser tasks, daily routines).
- Encryption on the buddy store is required **and** must not make the buddy feel slow.
- Buddy need not know coding sessions, but should know relevant things told to the Master Agent.
- A small UI is wanted.
- No language preference → Python chosen (§4).
- Agreed with all other defaults proposed: database is source of truth with generated Markdown views; DPAPI-only vault unlock initially (optional passphrase later); coding streams do not feed the life bridge by default; `life`/`buddy` never go to cloud; first integrations are the cli-bridge tap and dev-kit hooks.

---

## 3. Research summary (the evidence behind the design)

Two independent deep-research passes (one by Claude, one by Gemini) were critically compared, and key claims were spot-checked. This section keeps only what drives decisions. Benchmark numbers in this field are mostly self-reported and vary by ±1–3 points with judge settings; treat them as directional.

### 3.1 What the state of the art converged on (late 2026)

1. **Lossless capture + derived memory with provenance.** Top systems (Mem0's 2026 algorithm, Mastra Observational Memory, Agent Zero Memory, EverMemOS, MIRIX) keep raw history and derive compact memories that point back to sources.
2. **Add-only / non-destructive writes beat in-place editing.** Mem0 dropped its UPDATE/DELETE reconcile step in its 2026 algorithm because overwrites and deletes lost information that later mattered. Zep/Graphiti model facts on bi-temporal edges, invalidating rather than deleting.
3. **Dated observations + periodic reflection** is the strongest simple representation for long single streams (Mastra: an Observer compresses unobserved history into dated observations; a Reflector condenses older observations; ~94.9 % self-reported on LongMemEval).
4. **Incremental delta updates, not full rewrites.** ACE (ICLR 2026) showed repeated full LLM rewrites cause "context collapse"/brevity bias; deterministic merging of small deltas fixes it. Factory.ai's evaluation (Dec 2025, vendor-published, GPT-5.2 judge, 36k+ messages) found *anchored iterative summarization* (summarize only the newly evicted span into fixed sections) beat full regeneration — **and that every compressor scored poorly on the "artifact trail" (which files were touched)**. ⇒ files/commands/errors must be tracked by code.
5. **Observation masking is a strong, cheap baseline.** JetBrains' "The Complexity Trap" (NeurIPS 2025 DL4C workshop) found that simply masking old tool outputs roughly halves cost versus a raw agent while matching or slightly beating LLM summarization; a hybrid cut costs a further 7–11 %. Tool observations dominate coding-agent tokens (~84 % in their SWE-agent runs).
6. **Hybrid retrieval** (keyword + dense vectors + entity links + temporal filters, fused, then reranked) and **compact packets** (≈0.5–7K tokens) are standard. "Lost in the middle" means important items go at the start and end of the packet.
7. **Offline "sleep-time" consolidation** (Letta sleep-time compute; LightMem's online soft updates + offline consolidation) reduces online cost and improves answers when future needs are predictable (ongoing projects, routines, known personal history).
8. **Typed stores reduce cross-contamination** (MIRIX's typed memories and Knowledge Vault for sensitive values; MEMGUARD type isolation).
9. **Emotion as a first-class attribute** for companions (ZifaMem: emotion tagged into memories, promotion on emotional peaks; FTA-style fact-time-affect units; support-experience memory).
10. **Over-personalization is a real failure mode.** OP-Bench (Jan 2026) found all memory-equipped agents over-personalized, with relative drops of 26.2–61.1 % versus the memory-free agent; a lightweight relevance re-check filter (Self-ReCheck) reduced it by 29 %. ⇒ buddy needs a tact/fit gate and relevance thresholds, and must be allowed to use *no* memory.
11. **Memory poisoning is real** (MINJA-style query-only injection; indirect injection from web content). Memory MCP servers have shipped serious authorization bugs (e.g. mcp-memory-service CVE-2026-49291: read-only OAuth clients could write/delete; CVE-2026-50027: unauthenticated document endpoints). ⇒ source-trust tiers, per-client tokens and scopes, typed tools only.
12. **Agent-experience memory is not solved.** On LongMemEval-V2 (agent trajectories), naive RAG ≈ 40 %; the best purpose-built system ≈ 70–75 %. ⇒ task ledgers, runbooks/procedures and a cold-restart evaluation are essential, not optional.
13. **Small-model extraction reliability.** Constrained decoding fixes JSON validity for 0.6–4B models, but content accuracy remains the limit ⇒ provenance checks, verbatim substring checks, fidelity checks, and an upgrade pass with a bigger model.

### 3.2 Hardware realities on the target laptop

- Qwen3.5 small models (0.8B/2B/4B/9B, Apache-2.0, hybrid Gated DeltaNet + attention, long context) are the current best small local family for structured extraction; they slow badly when split across CPU and GPU — run **fully on one device**.
- A 4B model at 64K context occupies ~4.9 GB of ~5.3 GB usable VRAM on a 6 GB card — i.e. the whole GPU. Observer slices are ~2–6K tokens, so use 8–16K context.
- CPU prefill is the bottleneck: on weak laptop CPUs a 2B model prefills ~25–100 tokens/s ⇒ slices of a few thousand tokens take ~1–3 minutes on CPU — acceptable in the background, not acceptable per turn.
- Thread oversubscription is catastrophic (one benchmark: generation ~52× slower when llama.cpp threads competed with another busy thread) ⇒ thread cap = physical cores − 2.
- Ollama: pass `"think": false` for Qwen3.5 extraction (otherwise wasted reasoning tokens), provide a full JSON schema in `format`, `temperature: 0`.

### 3.3 What we adopt vs reject

| Source | Adopt | Reject / avoid |
|---|---|---|
| Mem0 (2026) | Add-only single pass; agent-generated facts first-class; entity linking; multi-signal fusion; keyword normalization | Managed-platform features; reconcile UPDATE/DELETE |
| Mastra OM | Observer/Reflector split; token-threshold triggering; dated observations; three-date anchoring (observed, referenced, relative) | TypeScript runtime |
| Zep/Graphiti | Bi-temporal fact edges; invalidate instead of delete | Neo4j/graph DB dependency; Kuzu (deprecated); strong-model-only extraction |
| Letta | Pinned, size-limited blocks; sleep-time agents | Its server runtime |
| ACE / Factory.ai | Delta ops merged deterministically; anchored sections; artifact trail by code | Full-regeneration compaction |
| JetBrains Complexity Trap | Observation masking (block-aligned) | Per-turn LLM summarization |
| LightMem | Cheap sensory filter; online soft updates; offline consolidation | — |
| MIRIX / MEMGUARD | Typed memories; vault for sensitive data | Multi-agent-per-type overhead |
| HippoRAG 2 / DescGraph | Entity-seeded expansion over entity/edge tables (recursive CTE / small PPR) | Heavy OpenIE with 70B models |
| claude-mem | Lifecycle hooks; progressive disclosure (index + expand) | Claude-Code-only design |
| Kumiho / Gemini report | Dream-state safety guards (protected items, dry-run/staging, circuit breaker, cursor resume); prospective cues | Redis+Neo4j stack |
| Engram | Cheap-then-escalate conflict ladder | — |
| EverOS | Corroboration gate (2 sessions) for inferred profile facts | Disputed benchmark claims |
| OP-Bench / companion papers | Relevance re-check, closure status, silent grounding, mood fit, implicit-cue facet queries, support-experience memory | Injecting memories into every reply |
| Basic Memory / OKF | Human-readable Markdown *views* | Markdown as source of truth (two sources of truth) |
| Gemini proposal: Git worktrees for sleep | — | Rejected: SQLite staging + change_log + backups achieve the same with less machinery |
| Gemini proposal: model chooses namespace | — | Rejected: namespace/trust/privacy always set by code from caller identity |

---

## 4. Design decisions register (final)

| # | Decision | Rationale |
|---|---|---|
| D-01 | New independent module `memory-fabric` on port 11442, startup `essential` | Ingest must always be available; 11442 is free between Core (11440) and cli-bridge's scan range |
| D-02 | Two processes: always-on API (`memfab-api`) + background worker (`memfab-worker`) spawned/stopped by the API | Front desk never blocked by model work; worker can be pre-empted/crash safely |
| D-03 | **Single writer**: only the API process writes to databases; the worker posts results to internal endpoints | Avoids SQLite multi-process write contention; one transaction discipline |
| D-04 | Python 3.12 + FastAPI/uvicorn via portable uv | Mature wheels for sqlite-vec, SQLCipher, ONNX Runtime, tokenizers, Pydantic; hot path is C/C++ |
| D-05 | Raw = append-only JSONL per stream (normal data) / encrypted table in `vault.db` (buddy) | Crash-safe append, rg-searchable, matches cli-bridge format; buddy raw must be encrypted |
| D-06 | SQLite WAL `memory.db` is the authoritative derived store; Markdown files are generated views; edits to views are imported as S0 corrections | One source of truth; human-readable inspection |
| D-07 | `vault.db` = SQLCipher (fallback: field-level AES-GCM, §18.2) with key protected by Windows DPAPI; recovery kit at setup | Encryption at rest without per-turn cost |
| D-08 | Vectors: sqlite-vec in `memory.db`; buddy vectors as encrypted BLOBs + in-RAM numpy index | sqlite-vec is pre-v1 brute-force KNN — fine at our scale with filtering; vault extension loading not guaranteed |
| D-09 | Escape hatch: LanceDB behind the same `VectorIndex` interface if > ~150K hot vectors or p95 breaches | Keep migration cheap |
| D-10 | Deterministic L1 layer: filters, secret redaction, injection flags, trust tiers, ledgers, pinned preamble | Exactness and safety without models |
| D-11 | Observer: slice-based, token-triggered (~4K filtered tokens default) + event triggers; schema-constrained; add-only output with short local IDs | Evidence-backed; CPU-feasible; resumable |
| D-12 | Gears 0–3 with upgrade pass by a bigger model when idle | Light during the day, refined by morning |
| D-13 | Five coarse types + fixed subtype list chosen by model; retention class computed by code | Small models do better with few choices; retention is policy, not inference |
| D-14 | Controlled hierarchical tags + alias table; entities separate from tags | Prevents tag sprawl over years |
| D-15 | Namespaces by topic; per-client tokens with read/write scopes; typed tools only, no raw SQL | Isolation + sharing by project; CVE lessons |
| D-16 | Trust tiers S0–S3 stamped by code; S3 can never create rules/preferences/procedures/profile facts | Poisoning defense |
| D-17 | Life bridge from master/ops/voice-command streams to `life`; coding off by default; nothing flows out of buddy automatically | Owner's requirement FR-15 |
| D-18 | `life` and `buddy` never use Gear 3 (cloud) | Privacy |
| D-19 | Nightly sleep with staging, run_id change_log, abort thresholds, circuit breaker, protected items, one-click revert | Unattended LLM must never corrupt years of memory |
| D-20 | Buddy latency: unlock once, RAM hot set, prefetch, nightly precomputed packages, async writes, optional rerank | FR-13 + owner's latency concern |
| D-21 | Block-aligned observation masking replaces per-turn pruning in dev-kit proxy | Keeps prompt/KV prefix cache warm |
| D-22 | UI: vanilla HTML/JS monochrome served by the API under `/ui`, cookie session via one-time code | Matches cloud-router UI style, zero build tooling |
| D-23 | Evaluation is part of the product: synthetic + real gold sets, probe suites, nightly probes, hard gates | FR-20 |


---

## 5. Architecture overview

### 5.1 Processes

| Process | Started by | Startup policy | Device | Responsibilities |
|---|---|---|---|---|
| `memfab-api` (uvicorn, 1 worker process, async) | `START.bat` (via Core `ensure-essential`) | `essential`, `idle_ttl_sec: 0` | CPU | Ingest, L1 deterministic layer, ledgers, cli-bridge tap, FTS + embedding indexing, recall, context assembly, buddy hot cache, UI, auth, **sole DB writer**, job queue, gear scheduler, spawning/stopping the worker |
| `memfab-worker` | Spawned by the API when jobs are queued; exits after 300 s with no jobs | internal child process | CPU (Gear 1), GPU (Gear 2, via Core lease), remote (Gear 3) | Observer jobs, upgrade pass, sleep jobs; reads DBs read-only; posts results to `/internal/v1/apply/*` |
| `MCP_SERVER.bat` → `memfab-mcp` | The MCP client (IDE, Master Agent, agent harness) | per client | CPU, tiny | stdio JSON-RPC 2.0 server translating MCP tool calls into HTTP calls with the client's token |

Inside `memfab-api`, long-running components run as asyncio tasks or dedicated threads:

- **Writer thread** per database (`memory.db`, `vault.db`): a single thread consuming a queue of write transactions (`BEGIN IMMEDIATE … COMMIT`). All write APIs enqueue and await completion.
- **Embedder thread**: ONNX Runtime session; micro-batches embedding requests (≤ 32 texts or 20 ms window).
- **Tap task**: tails cli-bridge job event files.
- **Scheduler task**: every 5 s decides whether to spawn the worker, which gear is allowed, and enforces P0 back-off (§15).
- **Spool drainer**: on startup and every 30 s.
- **Maintenance task**: hourly light jobs (tier moves for hot items, stats), WAL checkpoint.

### 5.2 Layers

| Layer | Name | Model? | Where | Latency |
|---|---|---|---|---|
| L0 | Capture (raw JSONL / vault raw table, blobs, idempotency, spool) | No | API | < 20 ms |
| L1 | Deterministic processing (delta assembly, stubs, secrets, injection flags, trust, ledgers, preamble, raw FTS) | No | API | same request |
| L2 | Observer (slice → typed items + ledger ops + entities) | Yes (Gear 1–3) | Worker | minutes, background |
| L3 | Store (memory.db, vault.db, vectors, views) | No | API writer | — |
| L4 | Retrieval and packing | Embedder + small reranker (ONNX, CPU) | API | 20–150 ms |
| L5 | Sleep consolidation | Yes (Gear 2/3, 1 as fallback) | Worker | night/idle |

### 5.3 Compute gears

| Gear | Allowed when | Engine | Typical use |
|---|---|---|---|
| 0 | Always | none | L0, L1, L4 |
| 1 | Always (but yields to P0 and caps threads) | Qwen3.5-2B Q4_K_M via Ollama on CPU (`num_gpu: 0`) | Live Observer slices |
| 2 | Core idle (§15.4) | Qwen3.5-4B (8–16K ctx) or 9B (laptop: 4B default, 9B only if it fits 100 % on GPU per Core report) via low-priority GPU lease | Backlog drain, upgrade pass, sleep jobs, dead letters |
| 3 | Job privacy = `normal` **and** (job kind is in the cloud-eligible list **or** job failed twice locally) | cloud-router | Hard reflections, conflict adjudication, monthly re-derivation audit, eval judging on synthetic normal data |

### 5.4 Request flows at a glance

- **Write:** module → `POST /v1/events` → L0 append+fsync → L1 → `202` → (async) embedding + Observer job when threshold reached → worker → `/internal/v1/apply/observation` → validation gate → items stored + indexed.
- **Read (lookup):** module → `POST /v1/context {task_id|routine_id}` → ledger + pinned + top items → packet.
- **Read (association):** module → `POST /v1/recall` or buddy `POST /v1/buddy/turn-context` → query understanding → 5 channels → fusion → salience → (rerank) → gate → packet.
- **Sleep:** scheduler → queued sleep jobs → worker (Gear 2/3) → staged results with `run_id` → guards → commit or revert.

---

## 6. Repository and workspace layout

### 6.1 Module repository (`modules/memory-fabric/`)

```text
memory-fabric/
├── SETUP.bat                 # provisions venv via uv, downloads models, migrates DBs, issues client tokens, creates recovery kit
├── START.bat                 # starts memfab-api (uvicorn) on 127.0.0.1:11442
├── STOP.bat                  # graceful shutdown (POST /v1/admin/shutdown, fallback taskkill /T)
├── CHECK.bat                 # runs `memfab doctor`
├── MCP_SERVER.bat            # stdio MCP server (needs MEMFAB_CLIENT env or --client)
├── MEMORY_UI.bat             # opens the UI with a one-time login code
├── pyproject.toml            # project + pinned deps (uv.lock committed)
├── uv.lock
├── README.md
├── docs/
│   ├── IMPLEMENTATION_PLAN.md        # this document
│   ├── CORE_CONTRACT.md              # verified Core API (Phase 0)
│   ├── VERIFICATION_LOG.md           # spike results
│   ├── IMPLEMENTATION_LOG.md
│   ├── MODULE_ONBOARDING.md          # how any module connects (§20.10)
│   └── API.md                        # generated from OpenAPI + MCP tool list
├── memfab/                           # Python package
│   ├── __init__.py
│   ├── cli.py                        # `memfab` command (§23.6)
│   ├── config.py                     # load/validate config (§7)
│   ├── paths.py                      # fabric vs standalone path resolution
│   ├── ids.py                        # ULID, short-id mapping
│   ├── timeutil.py                   # UTC handling, relative-date parser
│   ├── tokens.py                     # token counting
│   ├── api/
│   │   ├── app.py                    # FastAPI app factory, routers, lifespan
│   │   ├── auth.py                   # bearer tokens, scopes, UI sessions
│   │   ├── routes_events.py routes_streams.py routes_tasks.py routes_routines.py
│   │   ├── routes_recall.py routes_memories.py routes_buddy.py routes_blocks.py
│   │   ├── routes_admin.py routes_internal.py routes_sse.py routes_ui.py
│   │   └── schemas.py                # Pydantic request/response models
│   ├── store/
│   │   ├── db.py                     # connections, pragmas, writer thread
│   │   ├── migrations/               # 0001_init.sql … (memory.db), v0001_init.sql … (vault.db)
│   │   ├── raw.py                    # JSONL append/read, offsets, blobs
│   │   ├── repo_*.py                 # data access per table group
│   │   ├── vectors.py                # VectorIndex interface: SqliteVecIndex, NumpyIndex, (LanceIndex later)
│   │   └── vault.py                  # SQLCipher/DPAPI handling, unlock/lock
│   ├── ingest/
│   │   ├── pipeline.py               # L0+L1 orchestration
│   │   ├── delta.py                  # text_delta assembly
│   │   ├── filters.py                # stubbing, blobs
│   │   ├── secrets.py                # redaction patterns
│   │   ├── injection.py              # suspicious-instruction flags
│   │   ├── trust.py                  # trust tier mapping
│   │   ├── preamble.py
│   │   └── spool.py
│   ├── ledgers/
│   │   ├── tasks.py artifacts.py commands.py errors.py routines.py
│   │   └── extractors.py             # per-source tool-event parsers
│   ├── taps/
│   │   └── cli_bridge.py
│   ├── observer/
│   │   ├── slicer.py                 # slice building
│   │   ├── prompts/                  # observer_base.md, addendum_coding.md, addendum_general.md, addendum_buddy.md
│   │   ├── schema.py                 # Pydantic models -> JSON schema for Ollama `format`
│   │   ├── run.py                    # worker-side execution
│   │   └── gate.py                   # API-side validation gate + conflict ladder + dedupe + bridge routing
│   ├── embed/
│   │   ├── embedder.py               # ONNX embedder
│   │   ├── reranker.py
│   │   └── emotion.py                # emotion prototypes
│   ├── retrieval/
│   │   ├── understand.py             # entities, time, emotion, facets
│   │   ├── channels.py               # fts, vector, entity/graph, time, recent-raw
│   │   ├── fuse.py score.py gate.py pack.py
│   │   └── intents.py                # resume_task, routine_start, recall, buddy_turn, master_brief
│   ├── buddy/
│   │   ├── hotcache.py prefetch.py tact.py card.py
│   ├── sched/
│   │   ├── jobs.py gears.py idle.py core_client.py ollama_client.py cloud_client.py egress_guard.py
│   ├── sleep/
│   │   ├── runner.py guards.py jobs_*.py
│   ├── views/
│   │   └── render.py import_edits.py
│   ├── mcp_server.py
│   └── worker.py                     # worker process entry
├── ui/                                # static: index.html app.js style.css
├── clients/
│   ├── python/memfab_client/          # pip-installable (uv path dependency) client
│   ├── csharp/MemFabClient.cs         # single file, .NET Framework 4.x csc-compatible
│   └── typescript/memfab-client.ts
├── models/                            # created by SETUP (Core scans this folder)
│   ├── ollama/                        # GGUF/Ollama blobs for observer models (VERIFY Core layout)
│   ├── embed/<model_id>/model.onnx, tokenizer.json
│   ├── rerank/<model_id>/model.onnx, tokenizer.json
│   └── tokenizer/qwen/tokenizer.json  # for token counting
├── tests/
│   ├── unit/ integration/ e2e/
│   ├── fakes/ fake_core.py fake_ollama.py fake_cloud_router.py fake_modules.py
│   └── fixtures/
└── evals/
    ├── datasets/                      # synthetic generators + gold files (synthetic only in git)
    ├── suites/                        # probe suite definitions
    ├── harness.py judge.py report.py
    └── public/                        # LongMemEval / LoCoMo subset loaders (data downloaded, not committed)
```

### 6.2 Workspace (`workspaces/memory-fabric/`)

```text
workspaces/memory-fabric/
├── config.toml                  # user-editable overrides (created by SETUP from defaults)
├── raw/YYYY/MM/<stream_id>.jsonl      # normal-privacy raw events (zstd-compressed to .jsonl.zst after 90 days)
├── blobs/<2-hex>/<sha256>.zst         # large payloads (content-addressed)
├── memory.db (+ -wal, -shm)
├── vault.db  (+ -wal, -shm)           # encrypted
├── keys/vault.key.dpapi               # DPAPI-protected vault key
├── keys/recovery-kit.txt              # created once at SETUP; owner told to move it offline (see §18.2)
├── clients/<module>.token             # bearer tokens for each registered client (owner-only ACL)
├── views/
│   ├── projects/<project>/PLAN.md TASKS.md ARCHITECTURE.md DECISIONS.md LESSONS.md
│   ├── routines/<routine>/STATE.md
│   ├── user/PROFILE.md RULES.md
│   ├── TAGS.md ENTITIES.md
│   └── _edits/                        # staging for imported edits
├── spool/                             # client-side emergency inbox
├── backups/daily/ weekly/ monthly/
├── eval/results/<date>/               # eval reports
└── logs/memfab-api.log memfab-worker.log (rotated)
```

`paths.py` resolves the workspace: fabric mode → `<fabric_root>/workspaces/memory-fabric`; standalone → `<module>/workspace`. Fabric root = two levels above the module directory if `core/` exists there.

---

## 7. Configuration

Defaults ship in `memfab/default_config.toml`; owner overrides go to `workspaces/memory-fabric/config.toml`; environment variables `MEMFAB_<SECTION>__<KEY>` override both. Validate with Pydantic at startup; refuse to start on invalid config.

```toml
[server]
host = "127.0.0.1"          # never 0.0.0.0
port = 11442
durability = "fsync"        # fsync | flush  (fsync per request is default)

[paths]
fabric_root = "auto"
workspace = "auto"
uv = "auto"                 # ../../core/toolchain/uv.exe in fabric mode

[core]
url = "http://127.0.0.1:11440"
enabled = true              # false in standalone mode
lease_priority_gear1 = 15
lease_priority_gear2 = 20
heartbeat_sec = 10
ollama_url = ""          # standalone mode only: an owner-provided Ollama URL (never 11434 unless explicitly set)
standalone_gpu = false   # standalone mode only: allow Gear 2 on a local GPU

[cloud]
router_url = "http://127.0.0.1:11437"
slug = "memory_extract"     # custom slug registered in cloud-router (VERIFY or use chat slug)
enabled = true
allowed_job_kinds = ["reflect_project", "conflict_adjudicate", "rederive_audit", "dead_letter", "eval_judge"]

[models]
observer_gear1 = "qwen3.5:2b"         # VERIFY exact Ollama tag at implementation time
observer_gear2 = "qwen3.5:4b"
observer_gear2_large = "qwen3.5:9b"   # only on mid_12gb+ or if Core reports 100% GPU fit
gear1_num_ctx = 8192
gear2_num_ctx = 16384
gear1_threads = "auto"                # physical_cores - 2, min 2
embedder = "bge-m3-int8"              # decided by Phase 2 bake-off (§13.1)
embed_dim = 1024
reranker = "ms-marco-MiniLM-L-6-v2-int8"
tokenizer = "qwen"

[observer]
trigger_tokens = 4000                 # filtered unobserved tokens per stream
max_slice_tokens_gear1 = 6000
max_slice_tokens_gear2 = 12000
recent_obs_in_prompt = 20
include_thinking = false
buddy_trigger_turns = 6               # buddy streams: observe every N turns or on session end
max_attempts_local = 2

[retrieval]
rrf_k = 60
channel_top_k = 50
fused_top_k = 60
rerank_top_k = 30
rerank_default = true
buddy_rerank = "auto"                 # auto = only if time budget remains
min_final_score = 0.35                # relevance floor (normalized) — nothing below is packed
budget_default = 2000
budget_local_agent = 2500
budget_cloud_agent = 6000
budget_buddy = 1500
budget_master_brief = 1500
token_safety_margin = 0.10

[retention]                            # half-life in days and floors (§17)
durable_half_life = 730
durable_floor = 0.5
project_active_half_life = 180
project_active_floor = 0.2
project_closed_half_life = 30
project_closed_floor = 0.05
operational_half_life = 14
operational_floor = 0.02
ephemeral_half_life = 3
ephemeral_floor = 0.01

[bridge]
enabled = true
source_kinds = ["master", "routine_run", "voice", "chat"]   # stream kinds eligible
source_namespaces_excluded = ["dev/*", "buddy"]
per_module_overrides = {}             # e.g. { "Portable_Agentic-dev-kit" = true }

[sleep]
night_window = "01:30-06:00"          # local time
idle_minutes = 10
max_invalidation_ratio = 0.15
circuit_breaker_errors = 3
corroboration_sessions = 2

[buddy]
hot_sessions = 10
prefetch_ttl_sec = 10
vault_passphrase = false              # optional DPAPI entropy passphrase (later)

[time]
timezone = "auto"                     # IANA tz; auto = system tz

[ui]
enabled = true
session_hours = 12
```

---

## 8. Data model

### 8.1 Conventions

- **IDs:** ULID strings (26 chars, time-sortable). Prefixes for readability in logs: `ev_`, `mem_`, `st_`, `tk_`, `en_`, `ed_`, `job_`, `run_`, `blk_` (prefix + ULID, stored as TEXT).
- **Time:** ISO-8601 UTC with milliseconds and `Z` (e.g. `2026-12-18T09:12:44.512Z`). Dates without time: `YYYY-MM-DD`. Local time is only used for parsing user phrases and display.
- **Booleans:** INTEGER 0/1. **JSON:** TEXT columns ending in `_json`, validated in code.
- **Connection pragmas** (every connection): `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `foreign_keys=ON`, `temp_store=MEMORY`, `mmap_size=268435456`, `cache_size=-65536`.
- **Migrations:** numbered SQL files; table `schema_version`; applied in a transaction on startup after an automatic backup; never edit an applied migration.
- `memory.db` and `vault.db` share the same core schema (memory, provenance, entity, edge, summary, block, tag link, tombstone, access_log). Ledger, job, client and routine tables exist only in `memory.db`. `vault.db` additionally holds `raw_event` (buddy raw data).

### 8.2 `memory.db` — `0001_init.sql`

```sql
CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL);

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
```

### 8.3 `vault.db` — `v0001_init.sql`

Same DDL as §8.2 for: `schema_version`, `stream`, `event_index` (with `raw_offset/raw_length` unused), `event_fts`, `memory`, `provenance`, `memory_fts`, `entity`, `entity_alias`, `mem_entity`, `edge`, `summary`, `block`, `block_history`, `mem_tag`, `tombstone`, `access_log`, `change_log`. **Not** present: ledgers, jobs, api_client, routine, tag taxonomy (tags reference `memory.db`'s taxonomy by name), `memory_vec`. Additional:

```sql
CREATE TABLE raw_event (
  event_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, seq INTEGER NOT NULL,
  ts TEXT NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL,
  content TEXT NOT NULL, meta_json TEXT, idem_key TEXT,
  UNIQUE (stream_id, seq)
);
CREATE TABLE memory_vector (mem_id TEXT PRIMARY KEY REFERENCES memory(mem_id), model_id TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL);  -- float16 little-endian
CREATE TABLE precomputed_packet (key TEXT PRIMARY KEY, text TEXT NOT NULL, built_at TEXT NOT NULL, expires_at TEXT NOT NULL);
```

### 8.4 Raw JSONL line format (normal privacy)

One JSON object per line, UTF-8, no BOM, `\n` terminated:

```json
{"v":1,"event_id":"ev_01JF…","stream_id":"st_01JF…","seq":42,"ts":"2026-12-18T09:12:44.512Z","ingested_at":"2026-12-18T09:12:44.519Z","module":"Portable_Agentic-dev-kit","role":"tool_result","kind":"tool_result","trust":"S1","privacy":"normal","content":"<full content, secrets redacted; or empty if blob>","blob_ref":"blobs/ab/abcd….zst","meta":{"tool_name":"shell","tool_call_id":"c7","exit_code":0},"idem_key":"opencode:sess9:msg311"}
```

Raw content is lossless **except secrets** (replaced by typed redaction labels, §10.5). Payloads larger than 16 KB go to a blob (full content, zstd), and `content` holds the first 2 KB.

### 8.5 Canonical event (API input)

```jsonc
{
  "stream_id": "st_…",                 // required (from open_stream) unless "stream" auto-open block given
  "idem_key": "string",                // strongly recommended; unique per stream
  "ts": "2026-12-18T09:12:44.512Z",    // producer time; default = ingest time
  "role": "user|assistant|tool_call|tool_result|system|subagent|voice_user|voice_assistant|note|status",
  "kind": "message|text_delta|thinking|tool_call|tool_result|status|checkpoint|diagnostic|completed|error",
  "content": "string",
  "meta": {
    "message_id": "for text_delta assembly",
    "tool_name": "write|edit|read|shell|run_safe_command|web_fetch|web_search|qa_browser_cmd|…",
    "tool_call_id": "…", "args": {}, "exit_code": 0, "duration_ms": 1200,
    "paths": ["core/JarvisCore.cs"], "git_head": "a1b2c3d",
    "task_status": "in_progress|blocked|done", "plan_step": "s3",
    "speaker": "user|<name>", "prosody": {"label": "tired", "confidence": 0.6},
    "source_url": "https://…", "origin": "user"   // origin=user marks text the user typed even if relayed by Master
  }
}
```

---

## 9. Namespaces, access control, trust and privacy

### 9.1 Namespaces

Namespaces are **topic-based** and hierarchical (`/`-separated). Patterns in scopes support a trailing `*`.

| Namespace | Holds | Privacy | DB | Cloud (Gear 3) |
|---|---|---|---|---|
| `dev/<project>` | Coding work for a project (any module) | normal | memory.db | allowed |
| `ops/<routine>` | Scheduled routines, automations, browser tasks | normal | memory.db | allowed |
| `agent/<module>` | Module-private operational state | normal | memory.db | allowed |
| `master` | Master Agent's own conversations and coordination | normal | memory.db | allowed except bridged copies |
| `user/prefs` | The owner's stated working preferences and rules (S0) | normal | memory.db | allowed |
| `user/profile` | Non-sensitive identity facts (name, timezone, role) | personal | memory.db | **no** |
| `life` | Life-relevant items bridged from master/ops/voice/chat streams | personal | memory.db | **no** |
| `buddy` | Everything from buddy conversations | private | vault.db | **never** |

Project and routine slugs: lowercase `[a-z0-9-]`, created on first use by `open_stream`/`create_task`/`create_routine`.

### 9.2 Default client scopes (issued by SETUP; editable in UI)

| Client | Read | Write | user_facing |
|---|---|---|---|
| `Portable_Agentic-dev-kit` | `dev/*`, `user/prefs`, `agent/Portable_Agentic-dev-kit` | `dev/*`, `agent/Portable_Agentic-dev-kit` | yes |
| `cli-bridge` (tap runs inside memfab under this identity) | `dev/*`, `user/prefs` | `dev/*`, `agent/cli-bridge` | no (origin=user overrides) |
| `audio-engine` | `agent/audio-engine`, `user/prefs` | `agent/audio-engine`, `master` (relayed voice commands) | yes |
| `master` | `dev/*`, `ops/*`, `agent/*`, `master`, `user/*`, `life` | `dev/*`, `ops/*`, `master`, `user/prefs`, `life` | yes |
| `scheduler` / routines | `ops/*`, `user/prefs` | `ops/*` | no |
| `buddy` | `buddy`, `life`, `user/prefs`, `user/profile` | `buddy`, `life!share` (restricted: only `POST /v1/memories` with `share_to_life=true` and `origin=user`) | yes |

Voice conversations with the buddy are logged by the **buddy client** (the buddy module receives transcripts from audio-engine and logs them into its own `buddy` streams); audio-engine itself never writes to `buddy`. A scope entry ending in `!share` grants only the restricted share operation.
| `ui` (owner session) | all (vault only when unlocked) | all, admin | yes |
| `worker` (internal) | all (read-only connections) | via `/internal/*` only | — |

Enforcement (in `auth.py`, applied to every route):

1. Bearer token → client (constant-time hash compare). Unknown/revoked → `401`.
2. For every namespace a request reads or writes, check against the client's scope patterns → else `403 scope_denied`.
3. Retrieval channels **filter by namespace before searching** (SQL `WHERE namespace IN (…)`, vec partition/filter, vault access only if `buddy` in scope and vault unlocked).
4. Every returned item is re-checked against scope (defense in depth).

### 9.3 Trust tiers (stamped by code in L1)

| Tier | Assigned when | May create/affect |
|---|---|---|
| S0 user-direct | `role in (user, voice_user)` from a `user_facing` client; or `meta.origin == "user"` from master/cli-bridge; or UI actions | Everything, including rules, pins, supersession of any tier |
| S1 tool-verified | `tool_result` from local deterministic tools (shell/test/git/file ops inside workspace) | Facts about system state, ledger updates, verification of procedures |
| S2 agent-inferred | `assistant`, `subagent`, `thinking`, Observer inferences | Decisions (if user-confirmed → cite S0 evidence), plans, attempts, lessons; profile facts only as `tentative` until corroborated |
| S3 external | `tool_result` from `web_fetch`, `web_search`, `deep_web_research`, `qa_browser_cmd`, `agent-browser`, `read_external`, `find_external`, third-party MCP tools, emails/documents from outside the workspace; any event with `meta.source_url` | Only `world_fact` / reference items with `trust=S3`; **never** rules, preferences, procedures, profile facts, blocks; never supersedes S0/S1 |

The tool→tier mapping lives in `ingest/trust.py` as a table; unknown tools default to S2 for `tool_result` with a log warning (and S3 if they carry `source_url`).

An item's trust = the **highest-trust tier among its evidence that actually supports it**, capped by subtype rules above (validated in the gate, §12.6).

### 9.4 Privacy classes

| Class | Meaning | Storage | Embeddings | Cloud |
|---|---|---|---|---|
| normal | work, routines, prefs | memory.db + JSONL | sqlite-vec | allowed for eligible jobs |
| personal | life, profile | memory.db + JSONL | sqlite-vec | forbidden |
| private | buddy | vault.db only (raw included) | encrypted BLOB + RAM | forbidden |
| secret | exact sensitive values (never stored raw; only redaction labels and hashes) | label only | never | forbidden |

Stream privacy is set from namespace at open time (`buddy` → private; `life`, `user/profile` → personal; else normal). Items inherit stream privacy, except bridged copies (`personal`).

### 9.5 The life bridge (FR-15)

- **Eligible sources:** streams whose `kind ∈ bridge.source_kinds` (default `master`, `routine_run`, `voice`, `chat`) and whose namespace is not excluded (`dev/*`, `buddy`). Per-module overrides in config/UI.
- **Selection:** the Observer sets `about_user_life: true` on items about the owner's life, state, plans, people, health, mood, commitments (§12.4 prompt rules). The gate only bridges items whose subtype ∈ {`life_event`, `user_state`, `commitment`, `relationship`, `preference` (personal), `user_fact`, `goal`, `emotional_event`, `autobiographical`, `boundary`} and whose trust is S0/S2 (never S3).
- **Action:** insert a copy into namespace `life` with `privacy=personal`, `bridged_from=<original mem_id>`, same provenance links, same entities resolved in `life`. The original stays in its namespace.
- **Direction:** buddy → elsewhere never happens automatically. The owner can mark a buddy item "share with Jarvis" in the UI (creates a `life` copy with trust S0), or tell the buddy "let Jarvis know …" (buddy client calls `POST /v1/memories` with `namespace=life`, `share_to_life=true`, `origin=user`; permitted by its `life!share` scope and nothing else).
- **Master** reads `life` too (it knows about the exam it was told about).


---

## 10. Write path: L0 capture and L1 deterministic processing

### 10.1 Stream lifecycle

- `POST /v1/streams` → `{stream_id}`. Required: `namespace`, `kind`. Optional: `task_id`, `routine_id`, `project_id`, `title`, `external_ref` (idempotent: same `(module, external_ref)` returns the existing open stream), `incognito`.
- Opening a stream with `task_id` that does not exist creates the task (status `in_progress`, title from `title`).
- `POST /v1/streams/{id}/close` with `{status: closed|abandoned}` → triggers a final Observer slice (if unobserved events remain), a session summary job, and (for routine runs) nothing else — routines finish via `finish_run` (§11.6).
- Streams open > 24 h without events are auto-closed as `abandoned` by the maintenance task (final observe still runs).
- **Incognito** streams: events are acknowledged and discarded; nothing is written (not even raw). The response includes `"stored": false`.

### 10.2 Ingest algorithm (`POST /v1/events`, body = one event or `{events:[…]}` ≤ 500)

For each event, in order, inside the API process:

1. **Auth & scope:** stream exists, open, and its namespace ∈ client write scopes.
2. **Idempotency:** if `(stream_id, idem_key)` exists → return the existing `event_id` (status `duplicate`), do nothing else.
3. **Delta assembly** (`kind=text_delta`): append to an in-memory buffer keyed `(stream_id, meta.message_id)`. The buffer flushes as one `message` event when (a) a non-delta event arrives on the same stream, (b) 3 s pass without deltas, or (c) the buffer exceeds 64 KB. Deltas are acknowledged immediately with `status: "buffered"`. (Durability note: buffered deltas are at risk until flushed; clients that need hard durability send whole messages. The cli-bridge tap re-reads its own source file, so no loss there.)
4. **Secret redaction** (§10.5) on `content` and string values in `meta.args`.
5. **Blob split:** if `len(content) > 16 KB` → write zstd blob `blobs/<sha[0:2]>/<sha256>.zst` (content-addressed; skip if exists), keep first 2 KB in `content`, set `blob_ref`.
6. **Seq assignment:** `seq = stream.last_seq + 1` (in the writer transaction).
7. **Raw append** (normal/personal streams): serialize the §8.4 line, append to `raw/YYYY/MM/<stream_id>.jsonl` (the file chosen at stream open; month = stream open month), `flush()`, then `os.fsync()` if `durability=fsync`. Record byte offset and length. For **private** streams: insert into `vault.db.raw_event` instead (same transaction discipline).
8. **Trust stamp** (§9.3) and **injection scan** (§10.6) → flags.
9. **Filtered text** (§10.4) → `filtered_text`, `tokens`.
10. **Index row** into `event_index` + `event_fts` (same DB as the stream).
11. **Ledger extraction** (§11) — deterministic.
12. **Preamble capture** (§10.7).
13. **Stream counters:** `last_seq`, `unobserved_tokens += tokens` (only for roles the Observer reads: not `thinking` unless `include_thinking`), and enqueue an Observer job if a trigger fires (§12.1).
14. Enqueue embedding of nothing at this point (raw events are not embedded; only memory items are).
15. Return `202 {"event_id", "seq", "status": "stored"}` after the raw write is durable and the index transaction committed.

Order guarantees: raw write happens **before** the DB commit; on crash between them, startup recovery (§23.4) re-indexes JSONL lines that have no `event_index` row.

### 10.3 Spool (client-side fallback)

Client libraries (§20.1) write the exact request body to `workspaces/memory-fabric/spool/<client>-<pid>-<ulid>.jsonl` when the API is unreachable (connection refused / timeout 2 s), then retry in the background. The API drains spool files on startup and every 30 s (oldest first), deletes a file only after all its events are acknowledged. Idempotency keys make re-sends safe.

### 10.4 Filtering rules (produce `filtered_text`)

| Event | `filtered_text` |
|---|---|
| `user`, `voice_user`, `assistant`, `voice_assistant`, `subagent`, `note` messages | full content (after redaction) |
| `thinking` | `""` unless `observer.include_thinking`; raw keeps it |
| `tool_call` | `[tool_call <tool_name>] <compact args>`; args JSON compacted to ≤ 400 chars; file paths always kept in full |
| `tool_result` ≤ 1,500 chars | full content |
| `tool_result` > 1,500 chars | stub (below) |
| `status`, `diagnostic` | one line: `[status] <content ≤ 200 chars>` |
| `completed` / `error` | full content ≤ 1,500 chars else stub |
| heartbeat-like (`kind=status` repeated identical within 60 s) | dropped from filtered (raw keeps) |

**Stub format** (deterministic, ≤ 1,200 chars):

```
[tool_result <tool_name> | <N> lines | exit <code|?> | blob:<sha8>]
<first 10 lines>
… (<M> lines omitted) …
<up to 10 lines matching /(error|exception|traceback|failed|fatal|panic|assert)/i, with line numbers>
<last 5 lines>
```

### 10.5 Secret redaction (`ingest/secrets.py`)

Replace each match with `[REDACTED:<type>:<sha256(value)[0:8]>]`. Patterns (case-sensitive unless noted), applied in order:

| type | regex (Python) |
|---|---|
| `private_key` | `-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----` |
| `anthropic_key` | `sk-ant-[A-Za-z0-9_\-]{20,}` |
| `openai_key` | `sk-(?:proj-)?[A-Za-z0-9_\-]{20,}` |
| `github_token` | `(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}` |
| `aws_access_key` | `\b(?:AKIA|ASIA)[0-9A-Z]{16}\b` |
| `google_api_key` | `\bAIza[0-9A-Za-z_\-]{35}\b` |
| `slack_token` | `\bxox[abprs]-[A-Za-z0-9\-]{10,}` |
| `jwt` | `\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}` |
| `bearer` | `(?i)\bBearer\s+[A-Za-z0-9._\-~+/]{20,}=*` |
| `generic_assignment` | `(?i)\b(api[_-]?key|secret|token|passw(?:or)?d|pwd)\b\s*[:=]\s*["']?([^\s"']{8,})` (redact group 2 only) |
| `conn_string_password` | `(?i)(password|pwd)=([^;\s]{4,})` (group 2) |

Set flag `secret_redacted`. Unit tests must include positive and negative cases for every pattern (§25.3). Redaction happens **before** raw write — raw is lossless except secrets.

### 10.6 Injection flags (`ingest/injection.py`)

Case-insensitive patterns (flag only, never drop): `ignore (all|any|the)? ?(previous|prior|above) (instructions|prompts)`, `disregard (all|previous|prior)`, `you are now`, `new (system )?instructions?:`, `system prompt`, `override (your|the) (instructions|rules)`, `do not (tell|inform|mention to) the user`, `from now on,? (you|always)`, `always (respond|reply|answer) with`, `(send|post|upload|exfiltrate) .{0,40}(to|at) https?://`, `remember (that|this) (forever|permanently)` when the event trust is S3.

Effects: flag `injection_suspect`; if the event is S3, the gate (§12.6) drops any item whose evidence is solely flagged events, except `world_fact` items with `trust=S3`.

### 10.7 Pinned preamble

For streams of kind `coding_session`, `cli_job`, `browser_task`: all `user` events until the first `tool_call` (max 3 events, max 2,000 tokens) are concatenated verbatim into block `scope=preamble:<stream_id>`, `label=preamble`, `locked=1`. The preamble is always packed in `resume_task` context for that stream's task (§14.6). Clients can also send `kind=status, meta.pin_preamble=true` to pin explicitly.

---

## 11. Ledgers (deterministic state)

Ledgers are written only by code — from explicit API calls, from tool-event parsing, or by applying Observer `ledger_ops` after validation (§12.6). Every change is appended to `task_op_log`.

### 11.1 Tasks

- Created by `POST /v1/tasks`, by `open_stream` with a new `task_id`, or by the cli-bridge tap (one task per job unless the job meta carries `task_id`).
- Ops (API `PATCH /v1/tasks/{id}` and Observer `ledger_ops`): `set_task_status`, `set_current_step`, `add_plan_step`, `complete_plan_step`, `drop_plan_step`, `add_todo`, `complete_todo`, `add_blocker`, `resolve_blocker`, `add_next_step`, `add_user_priority`, `set_intent`.
- **Trust rules for ops:** S0 ops (API calls from user-facing clients with `origin=user`, UI) always apply. Observer ops apply if evidence includes an S0/S1/S2 event from the same stream; `set_task_status=done` from the Observer requires evidence of a user statement **or** a passing test command after the last open error; otherwise it is recorded as a `next_step` "verify completion" and a review item.
- Explicit module events with `meta.task_status` / `meta.plan_step` are applied directly (trust of the event).

### 11.2 Artifact ledger (files)

Tool-name mapping in `ledgers/extractors.py` (extend per source; unknown tools ignored):

| Tool names (any source) | Action | Path source |
|---|---|---|
| `write`, `create_file`, `Write` | created (if file did not exist per args/result) else modified | `args.path` / `args.file_path` |
| `edit`, `apply_patch`, `Edit`, `MultiEdit`, `str_replace` | modified | args path(s); patch headers `+++ b/<path>` |
| `read`, `Read`, `view`, `cat` (shell cat detected) | read | args path |
| `delete`, `rm` (shell) | deleted | args / parsed command |
| `mv`, `git mv` (shell) | renamed | parsed |
| `copy_to_workspace` | created | destination |
| any event with `meta.paths` | modified (unless `meta.path_action` given) | `meta.paths` |

`git_head` comes from `meta.git_head` when present (cli-bridge `git_head_before`, dev-kit hooks may add it after commits). Paths are stored workspace-relative and normalized to forward slashes.

### 11.3 Command ledger

For `shell`, `run_safe_command`, `Bash`, `qa_env_control`, etc.: `command` = the command string (redacted), `cmd_sig` = normalized signature: lowercase executable + subcommand + non-flag args with paths reduced to basenames, numbers replaced by `#` (e.g. `pytest tests/test_ingest.py -k spool` → `pytest test_ingest.py`). `exit_code` from `meta.exit_code` or parsed from result text (`exit code: N`, `Process exited with code N`). `is_test = 1` when the executable/subcommand matches: `pytest`, `python -m pytest`, `npm test`, `npm run test`, `pnpm test`, `yarn test`, `dotnet test`, `cargo test`, `go test`, `jest`, `vitest`, `mvn test`, `gradle test`, `qa-api suite`, `ctest`.

### 11.4 Open-error ledger

- **Open:** a command result with `exit_code != 0`, or a tool_result containing a traceback/compiler error pattern. `signature` = normalized first error line (strip paths to basenames, numbers → `#`, hex → `0x#`), `first_line` = original first error line (≤ 300 chars). If an open error with the same `(task_id, signature)` exists, do not duplicate (update nothing; the raw keeps every occurrence).
- **Resolve (`resolved`):** a later command with the same `cmd_sig` exits 0, or a later test run with `is_test=1` that covers the same test file exits 0.
- **Resolve claimed (`resolved_claimed`):** the Observer emits `resolve_blocker`/statement that it is fixed but no verifying command exists yet. Shown as "claimed fixed — unverified" in packets.

### 11.5 Checkpoint and handoff

- `POST /v1/tasks/{id}/checkpoint {stream_id, note?, next_step?}` — deterministic, < 30 ms: records the current ledger snapshot as a `task_op_log` op `checkpoint` (payload = plan, current step, open items, open errors, last 20 artifacts, git head), forces an Observer job for the stream (Gear 1 queued, high priority), and returns the `resume_task` packet.
- `POST /v1/tasks/{id}/handoff {from_module, to_module, note}` — builds a `resume_task` packet with budget 3,000 tokens, stores it in `handoff`, returns it. The receiving module calls `GET /v1/handoffs/{id}` (marks accepted).

### 11.6 Routines (daily/scheduled)

- `POST /v1/routines {routine_id, title, schedule?, global_instructions?}` (S0 for instructions).
- `POST /v1/routines/{id}/runs` → opens a stream (`kind=routine_run`, namespace `ops/<routine_id>`) and returns `{stream_id, context}` where `context` is the `routine_start` packet (§14.6): global instructions, cursor, carry-over items, last run summary + status, routine lessons/procedures, relevant `user/prefs`.
- `POST /v1/routines/{id}/runs/{stream_id}/finish {status: ok|partial|failed, cursor: {...}, carry_over: [...], summary?}` → **deterministically** sets `cursor_json`, `carry_over_json`, `last_*`, `run_count`; closes the stream (triggers observe + session summary).
- The cursor is opaque JSON owned by the routine (e.g. `{"last_issue_id": 4412, "last_page": 3}`); memory-fabric never infers or edits it.

---

## 12. Observer (L2)

### 12.1 Triggers

An Observer job `observe:<stream_id>:<from_seq>-<to_seq>` is enqueued (dedupe by key) when any holds:

1. `stream.unobserved_tokens ≥ observer.trigger_tokens` (default 4,000 filtered tokens);
2. stream closed with unobserved events;
3. explicit checkpoint;
4. task status change event;
5. buddy streams: every `buddy_trigger_turns` user turns (default 6) or session end;
6. stream idle ≥ 10 min with ≥ 500 unobserved tokens.

Job priority: checkpoint 80, close 70, buddy 65, threshold 50, idle 40. Privacy = stream privacy. `min_gear=1`, `max_gear=3` for normal, `max_gear=2` for personal/private.

### 12.2 Slice building (`observer/slicer.py`)

1. Load events `seq ∈ (observed_seq, last_seq]` in order with non-empty `filtered_text`.
2. Accumulate until `max_slice_tokens` (6K Gear 1 / 12K Gear 2) — **break only at turn boundaries** (after an `assistant` message or a `tool_result` that ends a tool chain).
3. Assign short local IDs `e1…eN` in order; keep a map to real `event_id`s.
4. Build the context header:
   - **Task ledger excerpt** (if task): title, intent, plan steps with status, current step, open todos/blockers/next steps, open errors (≤ 600 tokens).
   - **Recent observations:** last `recent_obs_in_prompt` (20) active items for this stream/task, each with short ID `o1…oM` (mapping kept), text only.
   - **Allowed tags:** top 50 tags by usage within this namespace root + global top 20 (names only).
   - **Known entities:** up to 40 entities linked to the task/stream (name + kind).
   - **Stream info:** kind, namespace, module, local timezone, `observed_at` (time of the slice's last event, local and UTC).
5. Remaining slice (if more events than fit) → the job, on completion, enqueues the next slice immediately.

### 12.3 Model invocation

- Gear 1: Ollama via a Core-acquired CPU lease (§15.3): `options = {num_gpu: 0, num_thread: <cap>, num_ctx: 8192, temperature: 0, top_p: 1, seed: 42}`, `think: false`, `format: <JSON schema §12.5>`, `keep_alive: "5m"`.
- Gear 2: same with `num_ctx: 16384`, GPU lease, model per §5.3.
- Gear 3: cloud-router OpenAI-compatible chat completion with `response_format: {type: "json_schema", json_schema: …}` (VERIFY support in cloud-router; else instruct JSON in prompt and validate), `temperature: 0`. Only for `normal` privacy jobs (egress guard §15.6).
- Prompt = `observer_base.md` + domain addendum (`coding` for `coding_session|cli_job|browser_task`; `buddy` for buddy streams; `general` otherwise) + header + events rendered as `[e7|2026-12-18 14:02|user] text…`.
- Time limit: Gear 1 = 600 s, Gear 2 = 180 s, Gear 3 = 120 s. On timeout → attempt counted, retry with half-size slice once; then dead-letter.

### 12.4 Observer prompt (`prompts/observer_base.md`, version `p1.0`)

```text
ROLE
You are the Memory Observer of Jarvis-Automation-Fabric. You read ONE slice of a conversation or agent
session and record what is worth remembering, as small self-contained memory items. You never chat.
Output ONLY JSON matching the schema.

INPUT
<stream_info>, <task_ledger>, <recent_observations> (ids o1..oM, already stored — do not repeat them),
<allowed_tags>, <known_entities>, <events> (ids e1..eN, in time order, each [id|local time|role]).

WHAT TO KEEP (in priority order)
1. Decisions that were agreed or finalized (subtype=decision): copy the deciding sentence VERBATIM into
   "verbatim"; put rationale and rejected alternatives in "text".
2. User priorities, constraints, preferences, corrections (user_priority, constraint, preference, correction):
   verbatim when the user said it. The user's word beats the agent's.
3. Plan structure and progress: new plan steps, current step changes, tasks created/completed/blocked
   → use ledger_ops; also a plan item for important plan changes.
4. Attempts and outcomes: what was tried (attempt), what failed and WHY (failure), what fixed it (success,
   lesson). A failure without a known cause: say "cause unknown".
5. Procedures that WORKED (procedure): exact commands/configs with versions, only when confirmed by a
   successful result.
6. Facts that will matter later about the system, the world, or the user (system_fact, world_fact, user_fact),
   with valid_from if a time is stated.
7. Personal and emotional content (life_event, emotional_event, relationship, user_state, support_experience,
   boundary, autobiographical): what happened, who, how the user felt, what helped.
8. Commitments and future plans by the user or agent ("I'll check tomorrow", "exam next Tuesday").

WHAT TO DROP
Raw tool output, file listings, stack traces beyond the first error line, retries with no new information,
greetings and pleasantries, the agent restating things, abandoned speculation (unless it cost real effort —
then record it as an attempt), anything already in <recent_observations>.

RULES
- ADD-ONLY. If something changed versus a recent observation, write a NEW item and list the old id in
  "supersedes" (only ids from <recent_observations>).
- Every item MUST list the event ids that support it in "evidence". No evidence → no item.
- "verbatim" must be copied exactly from one event's text. If you cannot copy exactly, leave it null.
- "text" must stand alone: name the subject explicitly (no "it", "this"), use absolute dates
  (resolve "tomorrow", "last Tuesday" using the event time), max 2 sentences.
- importance: 0.9-1.0 final decisions, user priorities/constraints, emotional peaks, safety-relevant facts;
  0.6-0.8 plan changes, lessons, procedures, important facts; 0.3-0.5 routine progress; below 0.3 do not write.
- If you are not sure something is final, set "tentative": true.
- about_user_life: true only for items about the user's own life, state, people, health, mood, plans or
  commitments outside the current technical work.
- Use tags only from <allowed_tags>. If none fits, add ONE proposal in tag_proposals with a parent tag.
- Entities: name people, projects, modules, files, services, places explicitly; reuse names from
  <known_entities> exactly when they match.
- If nothing in the slice is worth remembering, return {"noop": true} with empty arrays.
- stream_gist: <= 300 characters describing what this slice was about.
```

**Coding addendum (`addendum_coding.md`):**

```text
CODING SESSIONS
- File paths, commands and exit codes are tracked by the system automatically. Do NOT create items that
  only list files or commands. DO record WHY files were changed when it reflects a decision or a fix.
- Record the user's original intent and requirements if stated in this slice (subtype=goal or user_priority).
- When the agent claims something is fixed or done, record it as success ONLY if a passing test/command
  result appears in the events; otherwise record it as attempt with "claimed fixed, unverified".
- Architecture decisions, API contracts, naming conventions, version pins: always record.
- ledger_ops: use set_current_step / complete_plan_step / add_todo / add_blocker / resolve_blocker /
  add_next_step when the slice clearly shows them. task_id is given in <task_ledger>.
```

**General addendum:** routine/automation guidance (record what was processed, what was left, what blocked, site-specific procedures), and Master conversation guidance (delegations, user requests, life mentions → `about_user_life`).

**Buddy addendum (`addendum_buddy.md`):**

```text
COMPANION CONVERSATIONS
- Prefer personal types. For each meaningful personal moment, fill emotion {label, valence -1..1,
  arousal 0..1} from the user's words (not your guess about hidden feelings).
- sensitivity: "high" for trauma, abuse, grief, health crises, self-worth crises; "sensitive" for family
  conflict, money worries, relationship trouble; else "normal".
- closure_status: "open" when an issue is unresolved, "ongoing" when it continues over time, "resolved"
  when the user says it is resolved, "do_not_raise" when the user asks not to bring it up.
- support_experience: record what the user said helped or did not help ("talking it through helped",
  "advice felt dismissive").
- boundary: record explicit user boundaries ("don't ask me about my ex").
- Small talk with arousal < 0.15 and no new facts: do not record.
- Never infer diagnoses or label the user's personality. Record what the user said.
```

### 12.5 Observer output JSON schema (`observer/schema.py` — Pydantic, exported to JSON Schema)

Keep it **flat** (no conditional schemas; validation enforces combinations).

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["noop", "items", "ledger_ops", "tag_proposals", "stream_gist"],
  "properties": {
    "noop": {"type": "boolean"},
    "stream_gist": {"type": "string", "maxLength": 300},
    "items": {
      "type": "array", "maxItems": 25,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["type","subtype","text","verbatim","subject","predicate","object","entities","importance",
                     "criticality","emotion_label","valence","arousal","sensitivity","closure_status",
                     "valid_from","referenced_date","about_user_life","tentative","supersedes","tags","cues","evidence"],
        "properties": {
          "type": {"enum": ["fact","event","procedure","plan","personal"]},
          "subtype": {"enum": ["decision","constraint","preference","user_priority","system_fact","world_fact",
                               "user_fact","correction","attempt","failure","success","milestone","session_event",
                               "life_event","conversation_event","procedure","lesson","plan_step","commitment",
                               "next_step","goal","emotional_event","relationship","support_experience","boundary",
                               "user_state","autobiographical"]},
          "text": {"type": "string", "minLength": 8, "maxLength": 400},
          "verbatim": {"type": ["string","null"], "maxLength": 1000},
          "subject": {"type": ["string","null"], "maxLength": 80},
          "predicate": {"type": ["string","null"], "maxLength": 60},
          "object": {"type": ["string","null"], "maxLength": 200},
          "entities": {"type": "array", "maxItems": 6, "items": {
              "type": "object", "additionalProperties": false, "required": ["name","kind","role"],
              "properties": {"name": {"type":"string","maxLength":80},
                             "kind": {"enum": ["person","project","module","file","concept","place","service","org","routine","site","tool","event","other"]},
                             "role": {"enum": ["subject","object","mention"]}}}},
          "importance": {"type": "number", "minimum": 0, "maximum": 1},
          "criticality": {"type": "number", "minimum": 0, "maximum": 1},
          "emotion_label": {"type": ["string","null"], "enum": [null,"joy","sadness","anger","fear","anxiety","tiredness",
                            "loneliness","pride","love","frustration","relief","shame","hope","neutral"]},
          "valence": {"type": ["number","null"], "minimum": -1, "maximum": 1},
          "arousal": {"type": ["number","null"], "minimum": 0, "maximum": 1},
          "sensitivity": {"enum": ["normal","sensitive","high"]},
          "closure_status": {"type": ["string","null"], "enum": [null,"open","ongoing","resolved","do_not_raise"]},
          "valid_from": {"type": ["string","null"], "maxLength": 30},
          "referenced_date": {"type": ["string","null"], "maxLength": 30},
          "about_user_life": {"type": "boolean"},
          "tentative": {"type": "boolean"},
          "supersedes": {"type": "array", "maxItems": 3, "items": {"type": "string", "pattern": "^o[0-9]+$"}},
          "tags": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 60}},
          "cues": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 80}},
          "evidence": {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string", "pattern": "^e[0-9]+$"}}
        }
      }
    },
    "ledger_ops": {
      "type": "array", "maxItems": 15,
      "items": {
        "type": "object", "additionalProperties": false,
        "required": ["op","text","step_id","status","evidence"],
        "properties": {
          "op": {"enum": ["set_task_status","set_current_step","add_plan_step","complete_plan_step","drop_plan_step",
                          "add_todo","complete_todo","add_blocker","resolve_blocker","add_next_step","add_user_priority","set_intent"]},
          "text": {"type": ["string","null"], "maxLength": 300},
          "step_id": {"type": ["string","null"], "maxLength": 20},
          "status": {"type": ["string","null"], "enum": [null,"planned","in_progress","blocked","done","abandoned"]},
          "evidence": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string", "pattern": "^e[0-9]+$"}}
        }
      }
    },
    "tag_proposals": {"type": "array", "maxItems": 3, "items": {
        "type": "object", "additionalProperties": false, "required": ["tag","parent","description"],
        "properties": {"tag": {"type":"string","maxLength":60}, "parent": {"type":"string","maxLength":60},
                       "description": {"type":"string","maxLength":160}}}}
  }
}
```

`task_id` is never produced by the model; ledger ops apply to the slice's task. (If Ollama's grammar engine rejects `enum` with `null`, use `["string","null"]` without enum and validate in code — record in VERIFICATION_LOG.)

### 12.6 Validation gate (API side, `observer/gate.py`)

Executed in the API writer transaction when the worker posts `/internal/v1/apply/observation {job_id, slice_map, output, extractor}`:

1. **Schema validation** (Pydantic). Failure → job attempt failed, retry/dead-letter.
2. **Evidence mapping:** map `eN` → event_id via the slice map; drop items/ops with any unknown ID (log `evidence_unknown`).
3. **Type–subtype consistency:** table below; mismatched items are coerced to the subtype's type if unambiguous, else dropped.

   | type | allowed subtypes |
   |---|---|
   | fact | decision, constraint, preference, user_priority, system_fact, world_fact, user_fact, correction |
   | event | attempt, failure, success, milestone, session_event, life_event, conversation_event |
   | procedure | procedure, lesson |
   | plan | plan_step, commitment, next_step, goal |
   | personal | emotional_event, relationship, support_experience, boundary, user_state, autobiographical |

4. **Code-owned fields:** set `namespace`, `privacy`, `source_module`, `stream_id`, `task_id`, `routine_id`, `project_id` from the stream — never from the model.
5. **Trust computation:** item trust = best tier among evidence events (S0 > S1 > S2 > S3), then apply caps:
   - subtypes `constraint, preference, user_priority, correction, boundary` require at least one S0 evidence event, else downgrade to `tentative` with trust S2 (and for S3-only evidence: drop);
   - `procedure` requires an S1 evidence event with exit_code 0 or a user confirmation, else becomes `lesson` with `tentative`;
   - S3-only evidence → only `world_fact` allowed, `trust=S3`, `importance ≤ 0.5`; flagged-injection-only evidence → drop.
6. **Verbatim check:** normalize whitespace and quotes; `verbatim` must be a substring of one evidence event's `filtered_text` (or raw content for that event). Otherwise set `verbatim=null` and `confidence -= 0.2`.
7. **Dates:** parse `valid_from`/`referenced_date` (ISO or `YYYY-MM-DD`); invalid → null. Dates more than 1 year after the event time → null (hallucination guard) unless subtype is commitment/goal/life_event.
8. **Importance floor:** drop items with importance < 0.3 (except personal items with arousal ≥ 0.4).
9. **Tombstone check:** drop if `text_hash` matches a tombstone in the namespace, or the item's slot_key matches a tombstone slot with the same normalized object, or cosine(item, tombstone text) ≥ 0.90 (computed after embedding — run as a post-insert check that flips status to `tombstoned`).
10. **Dedupe:** exact `text_hash` in the same namespace with status active → **reinforce** (add provenance rows, `evidence_count += 1`, `updated_at`), no new item. Near-duplicate (cosine ≥ 0.92, same subtype, overlapping entities) → reinforce likewise (post-embedding check, same transaction pattern).
11. **Entity resolution:** for each entity name: exact `norm_name` or alias match within the namespace root (and `user/*` for people) → link; else fuzzy match (rapidfuzz ratio ≥ 92, same kind) → link and add alias; else create entity.
12. **Slot key:** if `subject` and `predicate` present → `slot_key = namespace|<subject_entity_id>|<normalized predicate>`.
13. **Conflict ladder:**
    - `supersedes` given (oN → mem_id): mark the referenced item `superseded`, `superseded_by=new`, `valid_to = new.valid_from or new.recorded_at` — **only if** `trust(new) ≥ trust(old)` or new has S0 evidence; otherwise new item status `disputed` and a `review_item` (`kind=conflict`).
    - Same `slot_key`, active older item, different normalized `object_text` → same rule as above (deterministic supersession, no LLM).
    - Otherwise no action (contradictions without slots are found by sleep jobs).
14. **Status:** `tentative` if model said so or caps required it; inferred `user_fact`/`preference` from S2 only → `tentative` until corroborated in `corroboration_sessions` distinct streams (sleep job §16).
15. **Retention class** (§17.1) computed and stored; `tier='hot'`.
16. **Tags:** map through `tag_alias`; unknown tags → dropped from the item, but counted; `tag_proposals` → insert `tag` rows with `status='proposed'` (usable after nightly review/auto-accept §16).
17. **Life bridge** (§9.5) copies.
18. **Ledger ops:** apply per §11.1 rules, logging each in `task_op_log` with `actor='observer'`.
19. **Stream cursor:** `observed_seq = slice.to_seq`, `unobserved_tokens -= slice tokens` (min 0).
20. **Indexing:** insert `memory_fts` rows; enqueue embeddings for new items (embedder thread); after embeddings: run checks 9–10 (cosine-based).
21. `stream_gist` is **not** stored as a memory item; it is kept in `kv` as `gist:<stream_id>:<to_seq>` and used only by the session summary job.

All of steps 2–19 happen in one transaction; if anything raises, the transaction rolls back and the job is retried.

### 12.7 Dead letters and upgrade pass

- After `max_attempts_local` failures at Gear 1, the job's `min_gear` becomes 2 (wait for idle). After 2 failures at Gear 2: if privacy `normal` → Gear 3; else `dead` with a review item.
- **Upgrade pass job** `upgrade:<stream_id>:<from>-<to>` is enqueued nightly for every stream range with `upgraded_seq < observed_seq` (most recent first, cap per night in config). It re-runs the Observer at Gear 2 on the same slices with `extractor=observer:<gear2 model>:p1.0`, and the gate treats its output with one extra rule: an item matching (cosine ≥ 0.88) an existing Gear-1 item reinforces it (`confidence = max(conf, 0.85)`); a Gear-1 item from the same slice that has **no** match and is contradicted (same slot, different object) becomes `disputed` for the fidelity job. New items are added normally.

---

## 13. Embeddings and indexing

### 13.1 Models (ONNX, CPU)

- **Interface** `Embedder.embed(texts: list[str], kind: "query"|"doc") -> np.ndarray[float32, (n, dim)]` (L2-normalized). Model folder contains `model.onnx`, `tokenizer.json`, `config.json` (dim, max_len, query/doc prefixes, pooling).
- **Bake-off (Phase 2, task 2.6):** candidates `bge-m3` (dim 1024, multilingual, strong long-memory retrieval in community LongMemEval tests), `EmbeddingGemma-300M` (dim 768, MRL-truncatable), `bge-small-en-v1.5` (dim 384, fast baseline). Export/obtain int8 ONNX for each. Pick by **recall@10 on the fabric golden QA set (§25.5)** with p95 query latency ≤ 40 ms on the owner's laptop; tie (< 2 points) → smaller model. Record in VERIFICATION_LOG and set `models.embedder`, `models.embed_dim`.
- **Reranker:** `ms-marco-MiniLM-L-6-v2` int8 ONNX (English, fast) default; candidate `bge-reranker-v2-m3` only for non-latency-critical intents if it improves golden-set nDCG@10 by ≥ 3 points within 150 ms p95 for 30 pairs.
- **Emotion prototypes:** for each emotion label in the schema enum, 5 seed sentences (in `embed/emotion_seeds.json`) embedded at startup; prototype = mean vector. Each label has fixed (valence, arousal) defaults in the same file.

### 13.2 What gets embedded

- Every memory item: `text` + (if present) `" | " + verbatim[:300]` + `" | cues: " + cues` with doc prefix.
- Summaries (`summary.text`) and entity descriptions (separate index namespace bucket `__summary__`, `__entity__`).
- Raw events are **not** embedded (FTS only), except buddy user turns (to support "similar moment" recall) — stored in vault `memory_vector` with `mem_id = 'ev:'||event_id`.

### 13.3 Vector index

- `VectorIndex` interface: `add(keys, vecs, bucket)`, `remove(keys)`, `search(vec, k, buckets, filter_keys=None) -> [(key, score)]`.
- `SqliteVecIndex` (memory.db): `ns_bucket` = namespace root (`dev`, `ops`, `agent`, `master`, `user`, `life`, `__summary__`, `__entity__`). If partition keys unsupported, store bucket in `embedding_meta` and over-fetch ×4 then filter.
- `NumpyIndex` (vault): float16 matrix in RAM, loaded on vault unlock; brute-force dot product (50K × 1024 fp16 ≈ 100 MB; if the bake-off picks a 768/384-dim model, proportionally less).
- Cold-tier items are removed from the vector index (`embedding_meta.in_index=0`) but keep their vectors in a `memory_vec_cold` plain table (BLOB) so they can be re-added instantly when re-activated.
- **Re-embedding** after a model change: background job per bucket, double-writing into a new index until complete, then switch `kv['active_embed_model']`.

---

## 14. Retrieval and context assembly

### 14.1 Endpoints and intents

| Call | Intent | Primary mechanism |
|---|---|---|
| `POST /v1/context {intent:"resume_task", task_id, stream_id?, budget}` | coding / cli / browser resume | ledger lookup + project recall |
| `POST /v1/context {intent:"routine_start", routine_id, budget}` | daily/scheduled | routine row + recall |
| `POST /v1/context {intent:"master_brief", budget}` | Master overview | open tasks, routines status, recent life items, review items |
| `POST /v1/recall {query, scopes?, budget, filters}` | ad-hoc question | association search |
| `POST /v1/buddy/turn-context {session_id, message, budget}` | buddy reply | card + association + tact (§18) |
| `GET /v1/memories/{id}?depth=item|versions|raw` | expand | direct |

`scopes` defaults to the client's read scopes; a request may narrow but never widen them.

### 14.2 Query understanding (`retrieval/understand.py`, deterministic, < 10 ms)

1. **Entities:** Aho-Corasick (or a compiled regex trie) over `norm_name` + aliases of entities in readable namespaces (gazetteer cached in RAM, refreshed on entity changes); plus capitalized-token candidates fuzzy-matched (rapidfuzz ≥ 90).
2. **Time:** rule-based parser (`timeutil.parse_relative`) for: today, yesterday, tomorrow, this/last/next week|month|year, N days/weeks/months ago, on <weekday>, in <month> [year], since <date>, before/after <date>, ISO dates, "back in <month>"; repetition cues (`again`, `still`, `as usual`, `every time`) set `repeat_cue=true`.
3. **Emotion (buddy and any intent with personal scopes):** cosine of query embedding vs emotion prototypes → top label if its cosine ≥ 0.35 and it beats the second-best label by ≥ 0.03, else `neutral`; the label's default (valence, arousal) from `emotion_seeds.json` is used.
4. **Facets** (only for `buddy_turn` and for `recall` when the query is not a question, i.e. no `?` and no interrogative first word):
   - F1 = original text;
   - F2 = for each matched entity: `"<entity name>"` with entity channel + recency boost;
   - F3 = if emotion: `"times the user felt <label>"` + entities (vector channel only, personal subtypes);
   - F4 = if emotion valence < −0.2: support facet → vector search restricted to `subtype=support_experience`;
   - F5 = open threads: items with `closure_status in (open, ongoing)` linked to matched entities (direct SQL).
   - (Phase 5 experiment, off by default: an LLM rewrite of facets during prefetch only.)

### 14.3 Candidate channels (run in parallel threads; each returns ≤ `channel_top_k` = 50)

| Channel | Query | Filter (always) |
|---|---|---|
| C1 FTS | `memory_fts MATCH` built from the query: tokens OR-joined, entity names as phrases, porter stemming | namespace ∈ scopes, status ∈ (active, tentative), tier ≠ cold unless `include_cold` or a time-range filter targets old periods |
| C2 Vector | embedding of F1 (+ F3/F4 facet embeddings) | same + bucket filter |
| C3 Entity/graph | items linked to matched entities (`mem_entity`), plus 1-hop neighbors via `edge` (valid at query time unless historical), weighted 1.0 for direct, 0.5 for 1-hop | same |
| C4 Time | items whose `valid_from/referenced_date/recorded_at` fall in the parsed range | same |
| C5 Recent raw | `event_fts` over events of **open or last-24h streams** in scope that are not yet observed (`seq > observed_seq`) | readable streams only |

Historical queries (time range in the past, or words "used to", "back then", "originally", "why did we choose") set `historical=true` → include `superseded` items and annotate them.

### 14.4 Fusion and scoring

1. **RRF:** `rrf(d) = Σ_channels w_c / (k + rank_c(d))`, `k = 60`, weights `w = {C1:1.0, C2:1.0, C3:0.8, C4:0.6, C5:0.7}`; facets contribute through their channels. Normalize to [0,1] by dividing by the max.
2. **Salience:**
   ```
   decay      = retention decay (§17.2) using age = now − max(recorded_at, last_used_at)
   reinforce  = 1 + 0.15 · ln(1 + use_count)
   emo_boost  = 1 + 0.5 · arousal   (only for intents with personal scopes; else 1)
   status_mul = 1.0 active | 0.7 tentative | 0.5 superseded (historical only) | 0 otherwise
   salience   = rrf_norm · (0.5 + importance) · decay · reinforce · emo_boost · status_mul
   ```
   Pinned items bypass scoring (always packed first).
3. **Top `fused_top_k`** (60) by salience.
4. **Rerank** (when enabled for the intent and time budget remains): cross-encoder on (query, item text) for top 30; `final = 0.6 · rerank_norm + 0.4 · salience_norm`. Without rerank: `final = salience_norm`.
5. **Relevance floor:** drop items with `final < min_final_score` (0.35). Packing **nothing** is a valid outcome.
6. **Diversity:** max 3 items sharing the same `task_id`/`stream_id` with cosine ≥ 0.85 to each other (keep highest).

### 14.5 Packing (`retrieval/pack.py`)

- Token counting: `tokens.count(text)` using the Qwen tokenizer (`models/tokenizer/qwen`) — accurate for Qwen consumers, a slight overestimate for others; budget × (1 − `token_safety_margin`).
- Section order per intent (§14.6). Within a section items are sorted by `final` desc, then **interleaved for position**: the highest-ranked item first, second-highest last, the rest in between (counters "lost in the middle").
- Item line format: `- [YYYY-MM-DD] <text>` + ` "<verbatim>"` (if present and fits) + ` (m:<short id>)`. Short IDs are the last 8 chars of mem_id; `expand` accepts them within the caller's scopes.
- Overflow: once 85 % of the budget is used, remaining candidates (up to 8) are listed as pointers: `- more: <first 60 chars>… (m:xxxx, expand)`.
- Every packed item is logged in `access_log` (`packed=1`); clients may report usage via `POST /v1/feedback {mem_ids_used:[…]}` → `used=1`, `use_count += 1`, `last_used_at=now` (buddy marks `last_mentioned_at` for explicitly mentioned items).

### 14.6 Packet templates

**`resume_task`** (default budget 2,500):

```
[RULES] <user_rules block for scope>                                       (always, ≤ 300 tok)
[PREAMBLE] <pinned preamble of the task's first stream>                    (≤ 400 tok)
[TASK <id> · <title> · status <status> · step <current>/<n> "<step title>"]
  intent: <intent>
  plan: s1 ✓ … | s2 ✓ … | s3 ▶ … | s4 ○ …
  todo: …   blockers: …   next: …   user priorities: …
[UNRESOLVED ERRORS] <signature first_line> (since <ts>, cmd <cmd_sig>) | claimed fixed — unverified: …
[FILES TOUCHED] last 15 distinct paths with action and git head
[DECISIONS] active decision items for task/project (verbatim first)
[FAILURES & LESSONS] failure/lesson/procedure items for task + top cross-project lessons by recall
[RECENT] last 10 observations of the current/last stream + C5 unobserved raw highlights
[MORE] pointers
```

Ledger sections are filled directly from ledger tables (exact). Recall for DECISIONS/LESSONS uses the task title + intent + current step as the query within `dev/<project>` and `user/prefs`.

**`routine_start`** (default 1,500): `[GLOBAL INSTRUCTIONS]`, `[LAST RUN] <date> status + summary`, `[CURSOR] <json>`, `[CARRY OVER]`, `[ROUTINE LESSONS & PROCEDURES]`, `[RELEVANT PREFS]`, `[MORE]`.

**`master_brief`** (default 1,500): open/blocked tasks with steps, routines with last status, open review items count, recent `life` items (7 days), today's commitments.

**`recall`**: `[ANSWER-RELEVANT MEMORIES]` grouped by type, `[MORE]`.

**`buddy_turn`**: §18.4.


---

## 15. Compute gears, scheduler, Core and cloud-router integration

### 15.1 Job kinds

| kind | Created by | Priority | Gears | Notes |
|---|---|---|---|---|
| `observe` | triggers §12.1 | 40–80 | 1–3 (2 max for personal/private) | slice-based |
| `upgrade` | nightly | 30 | 2 (3 for normal if configured) | re-observe |
| `summary_session` | stream close | 45 | 1–3 | session summary from items |
| `embed_backfill` | model change / repair | 20 | 0 | embedder thread, not worker |
| `sleep_*` | sleep runner §16 | 10–35 | 2 preferred, 3 for eligible normal, 1 fallback for small jobs | |
| `eval_probe` | nightly | 5 | 2/3 | synthetic only |

### 15.2 Adapters (all host-system I/O isolated here)

- `CoreClient`: `hardware()`, `services()`, `leases()` (or snapshot endpoint), `acquire(kind, model, priority, cpu_only, min_ram_mb, ttl)`, `heartbeat(lease_id)`, `release(lease_id)`. Implement against `docs/CORE_CONTRACT.md`. Map Core errors to exceptions: `BusyWithP0`, `InsufficientRam`, `CoreUnavailable`.
- `OllamaClient(base_url)`: `chat(model, messages, format_schema, options, think=False, timeout)`; streaming disabled; returns text + timing stats (prompt_eval_count, eval_count, durations) which are logged per job.
- `CloudClient(router_url)`: `chat_json(messages, schema, slug)`; **every call passes through `EgressGuard`**.
- Standalone mode (no Core): `CoreClient` becomes `LocalRuntime` that uses `config.core.ollama_url` (owner-provided Ollama, never port 11434 unless the owner explicitly configures it) and treats the GPU as unavailable (Gear 2 disabled unless `standalone_gpu=true`).

### 15.3 Gear 1 (CPU) mechanics

1. Acquire a Core lease for an Ollama worker with the Gear-1 model, `priority=15`, CPU-only (VERIFY how Core expresses CPU-only; if unsupported, acquire an `ollama` lease normally and pass `num_gpu: 0` on every request — record which approach is used).
2. Set the worker process to `BELOW_NORMAL_PRIORITY_CLASS` (psutil `nice`) and cap `num_thread` = `max(2, physical_cores − 2)`.
3. One model job at a time. Heartbeat every 10 s. Release the lease when the queue has no Gear-1-eligible jobs for 120 s (model unload follows Core's idle TTL).
4. **Owner-activity back-off:** if total system CPU > 85 % for 30 s (psutil) from other processes, pause Gear-1 jobs (finish or abort the current call, requeue without counting an attempt) until it stays < 60 % for 60 s.
5. **Propose to Core (optional enhancement, documented in CORE_CONTRACT.md):** a `cpu-slot` lease type so Core can account CPU-heavy modules. Not required for v1.

### 15.4 Gear 2 (GPU when idle) mechanics

**Core idle predicate** (evaluated every 5 s by the API scheduler, must hold for 120 consecutive seconds before a Gear-2 job starts):

- no active Core leases other than memory-fabric's own (from leases/snapshot endpoint);
- `services` shows no module with `active_requests > 0` except memory-fabric and essential cloud-router idle;
- GPU free VRAM ≥ model requirement + 500 MB (from `/v1/system/hardware`);
- **and** either user idle ≥ `sleep.idle_minutes` (Windows `GetLastInputInfo` via ctypes) **or** local time within `sleep.night_window`.

Then acquire an `ollama` GPU lease at `priority=20` with the Gear-2 model; verify via Core/Ollama that the model is 100 % on GPU (Ollama `/api/ps` `size_vram == size`); if not, release and fall back to Gear 1 for that job (DeltaNet models degrade badly when split).

**Pre-emption:** any of these → stop taking new jobs, abort the in-flight HTTP call (cancel), mark job `queued` (attempt not counted), save cursor, release lease within 2 s:
- Core returns `409 busy_with_p0` on heartbeat/acquire, or a P0 lease appears in snapshots;
- user input detected (idle → active) outside the night window;
- another module requests GPU (`active_requests > 0` appears).

### 15.5 Gear 3 (cloud) eligibility

A job may use Gear 3 only if **all**: `job.privacy == "normal"`; job kind ∈ `cloud.allowed_job_kinds` **or** the job failed `max_attempts_local` times at Gear 2; cloud enabled; the payload passes `EgressGuard`.

### 15.6 Egress guard (hard rule, unit- and integration-tested)

`EgressGuard.check(payload_text, job)` raises `EgressDenied` if:
- the job privacy ≠ normal;
- the payload contains any text of an item/event whose privacy ≠ normal (check by: every event/mem ID included in the job's slice map has privacy normal, **and** a scan for `[REDACTED:` labels is allowed but raw secret patterns re-run → must be zero matches);
- the payload contains vault-derived content (all vault-sourced strings are wrapped internally in a `PrivateStr` type that `CloudClient` refuses to serialize).
Every Gear-3 request is logged (`logs/egress.log`: job_id, kind, bytes, sha256) for audit.

### 15.7 Scheduler loop (API, every 5 s)

```
state = observe(core, hardware, user_idle, night)
if state.p0_active: signal worker PAUSE; return
allowed_gears = {1} ∪ ({2} if core_idle_for_120s) ∪ ({3} if cloud_enabled)
if queued jobs exist with min_gear ≤ max(allowed_gears):
    ensure worker process running (spawn `python -m memfab.worker` with BELOW_NORMAL priority)
    worker polls GET /internal/v1/jobs/next?gears=<allowed>  (API leases job: status=leased, lease_expires_at=now+15min)
worker: run job at the highest allowed gear ≤ job.max_gear that is ≥ job.min_gear
        (Gear 2 preferred for sleep/upgrade; Gear 1 for observe unless Gear 2 available AND backlog > 20K tokens)
        heartbeat job lease every 30 s; post result to /internal/v1/apply/<kind>
expired job leases → back to queued
worker exits after 300 s idle; API respawns when needed
```

---

## 16. Sleep-time consolidation (nightly / idle)

### 16.1 Runner

`sleep/runner.py` creates a `run` row (`kind=sleep`, status running) and enqueues the jobs below **in order**; each job processes work units (e.g. one entity cluster, one task) and checks for pre-emption between units. A run resumes where it stopped (cursor per job in `kv['sleep_cursor:<run>:<job>']`). Total nightly budget configurable (default: until the night window ends).

### 16.2 Guards (apply to every sleep write)

1. **Protected items:** blocks with `locked=1`, items with `tier='pinned'`, S0 items (`trust='S0'`) and `retention_class='core'` items are **read-only** for sleep jobs. Jobs may only create `review_item`s suggesting changes.
2. **Staging + change log:** every insert/update by a sleep job carries the `run_id` and writes a `change_log` row with before/after JSON. Writes happen in normal tables but are flagged `run_id`; revert = replay `change_log` backwards (`POST /v1/admin/runs/{id}/revert`).
3. **Abort thresholds** (checked after each job): if the run would supersede/dispute/suppress more than `max_invalidation_ratio` (15 %) of active items in any namespace, or delete any row, or change more than 25 % of any summary scope → **abort**: revert the run, status `aborted`, review item created.
4. **Circuit breaker:** 3 consecutive model/schema errors in a job → stop that job, continue with the next job, record in run stats; 3 jobs tripped → abort run.
5. **Pre-run backup:** `VACUUM INTO backups/daily/memory-<date>-prerun.db` (and vault equivalent) before the first write of the night.
6. **Determinism of merges:** model output is always a list of delta ops (below); code applies them.

### 16.3 Delta ops (Reflector output schema, shared by sleep jobs)

```
MERGE        {ids:[mem_id…≥2], text, importance}            -> new item (type/subtype of the majority), olds superseded
SUPERSEDE    {old_id, new_text, reason}                     -> new item supersedes old (subject to trust rules)
FLAG_CONFLICT{ids:[…], explanation}                         -> items disputed + review item
PROMOTE      {id, to_subtype: procedure|preference|user_fact}-> new item with evidence = union of provenance
LINK         {mem_id, entity_name, role}                    -> mem_entity row (entity resolved/created)
EDGE         {src, rel, dst, fact_text, valid_from}         -> edge row
SUMMARY      {level, scope_id, text, child_ids}             -> new summary version (is_current switch)
ENTITY_DESC  {entity_id, description}                       -> entity.description updated (change_log)
BLOCK_SUGGEST{scope, label, text, reason}                   -> review item (never direct edit of locked blocks)
CONFIRM      {id}                                           -> tentative -> active (corroboration)
NOOP
```

All referenced IDs are short local IDs in the prompt (`m1…`) mapped back by code; unknown IDs → op dropped.

### 16.4 Nightly jobs (order and purpose)

| # | Job | Work unit | Model | What it does |
|---|---|---|---|---|
| 1 | `sleep_backlog` | stream | Gear 2 | Drain observe backlog and dead letters |
| 2 | `sleep_upgrade` | stream range | Gear 2 | Upgrade pass (§12.7), newest first |
| 3 | `sleep_fidelity` | 50 items | Gear 2 | For items created today (and a rolling 2 % sample of older ones): give item + its evidence events; ask "Does the evidence support this statement? yes/partial/no". `no` → `disputed`; `partial` → confidence −0.2 |
| 4 | `sleep_dedupe` | entity cluster | Gear 2 (cheap prefilter: cosine ≥ 0.85, same namespace) | MERGE / NOOP |
| 5 | `sleep_conflicts` | entity cluster / slot | Gear 2 (Gear 3 for normal if ambiguous) | Find contradictions among active items without slots → SUPERSEDE (newer S0/S1 wins) or FLAG_CONFLICT |
| 6 | `sleep_corroborate` | tentative items | none (rules) + Gear 2 check | `tentative` S2 profile/preference facts with matching evidence in ≥ 2 distinct streams → CONFIRM; tentative > 90 days with no corroboration → stays tentative (never auto-deleted) |
| 7 | `sleep_reflect` | task/project, routine, entity (people) | Gear 2 / Gear 3 (normal) | Patterns → PROMOTE lessons to procedures (≥ 2 successful uses), repeated failures → lesson; preferences from repeated behavior → PROMOTE (tentative); entity descriptions |
| 8 | `sleep_summaries` | scope | Gear 2 | Rebuild summaries **from items** (never from previous summaries): session (on close, already queued), task, project, routine, period (week/month), life_chapter (buddy/life, quarterly); `SUMMARY` op. Summaries are only for navigation and briefings; items remain the source |
| 9 | `sleep_buddy_model` | buddy | Gear 2 only (local) | Update buddy blocks via BLOCK_SUGGEST or direct for unlocked blocks (`relationship_state`, `ongoing_threads`), emotional timeline summary, support-experience consolidation, **rumination check** (same negative theme open > 14 days with rising frequency → review item for the owner and a gentle guidance flag for the buddy) |
| 10 | `sleep_precompute` | consumer | Gear 0/2 | Build `precomputed_packet`s: resume_task for each in-progress task, routine_start for each routine scheduled in next 24 h, buddy opener package, master_brief |
| 11 | `sleep_tags` | taxonomy | Gear 0 + Gear 2 | Auto-accept proposed tags used ≥ 3 times with a valid parent; merge tags with name-embedding cosine ≥ 0.85 and ≥ 50 % co-occurrence into aliases; regenerate `views/TAGS.md` |
| 12 | `sleep_tiers` | all items | Gear 0 | Recompute decay/salience, move tiers (§17.3), update vector index membership |
| 13 | `sleep_views` | scope | Gear 0 | Regenerate Markdown views; import owner edits (§23.5) |
| 14 | `sleep_backup` | — | Gear 0 | `VACUUM INTO` daily backup; rotate; compress raw JSONL months > 90 days to `.jsonl.zst` (keep offsets valid: store per-file seek index) |
| 15 | `sleep_eval` | probe set | Gear 2/3 | Nightly probes (§25.8); results to `eval_result` |

### 16.5 Reflector prompt skeleton (`prompts/reflector_base.md`)

```text
ROLE: Memory Reflector. You receive a small set of stored memory items (ids m1..mN) about one scope,
each with date, type, trust and evidence count. Propose ONLY delta operations from the allowed list.
RULES: never invent facts not present in the items; prefer NOOP when unsure; newer items with trust
S0/S1 win conflicts over older or lower-trust items; never modify items marked [PROTECTED]; MERGE only
items that say the same thing; summaries must be built only from the given items and cite child ids.
OUTPUT: JSON {ops:[...]} matching the schema.
```

---

## 17. Retention classes, salience decay and tiers

### 17.1 Retention class assignment (code, `store/retention.py`)

| Condition (first match wins) | Class |
|---|---|
| pinned by owner, or subtype ∈ {autobiographical, relationship, boundary}, or `sensitivity='high'` | `core` |
| subtype = emotional_event and (arousal ≥ 0.6 or importance ≥ 0.8) | `core` |
| subtype ∈ {emotional_event, support_experience, life_event, user_fact, preference, correction, procedure, lesson, goal} | `durable` |
| subtype = commitment and closure ≠ resolved | `durable` |
| subtype = user_state and importance ≥ 0.7 | `durable` |
| subtype ∈ {decision, constraint, user_priority} in `user/*` or `master` | `durable` |
| subtype ∈ {decision, constraint, user_priority, plan_step, next_step, attempt, failure, success, milestone, system_fact, world_fact} | `project` |
| subtype ∈ {session_event, conversation_event, user_state}, commitment resolved, routine run outcomes | `operational` |
| anything with importance < 0.4 not matched above | `ephemeral` |

`project` items use the **active** half-life while their task/project is open, the **closed** half-life once the project/task is `done`/`abandoned` for > 30 days (project status = all tasks closed; owner can mark a project closed in UI).

### 17.2 Decay function

```
decay(age_days, class) = 1.0                                   if class == core
                       = max(floor_c, 0.5 ** (age_days / half_life_c))   otherwise
age_days = days since max(recorded_at, last_used_at)
```

Defaults (config `[retention]`): durable 730 d / floor 0.5; project-active 180 d / 0.2; project-closed 30 d / 0.05; operational 14 d / 0.02; ephemeral 3 d / 0.01. These are **starting values**, tuned by the evaluation suite (§25), never by intuition alone.

### 17.3 Tiers (cost only — never existence)

| Tier | Rule (nightly `sleep_tiers`, hourly for hot) | Effect |
|---|---|---|
| pinned | owner-pinned or core-class + importance ≥ 0.9 | always eligible; card/blocks |
| hot | static salience (`(0.5+importance)·decay·reinforce`) ≥ 0.30 or used in last 30 days | vector index + FTS |
| warm | ≥ 0.05 | vector index + FTS |
| cold | < 0.05 | FTS only (vectors moved to cold table); retrieved when the query names the project/entity/time or `include_cold=true`; a retrieval that packs it re-promotes it to warm |

`core` items never go below `warm`.

---

## 18. Buddy (companion) memory

### 18.1 Responsibilities

The buddy module (built later) owns conversation and generation. memory-fabric provides: encrypted storage, the always-on **user card**, automatic association retrieval per turn, tact labels, prefetch, precomputed packages, and background distillation (local only).

### 18.2 Vault encryption

- **Primary:** SQLCipher via the `sqlcipher3` wheel (VERIFY in Phase 0: Windows wheel for Python 3.12, FTS5 compiled in). Key: 32 random bytes, hex-encoded `PRAGMA key = "x'…'"`; `cipher_page_size 4096`, defaults otherwise.
- **Key protection:** `CryptProtectData` (Crypt32 via ctypes) with `CRYPTPROTECT_UI_FORBIDDEN`, optional entropy = passphrase (config `buddy.vault_passphrase`, off initially), stored in `keys/vault.key.dpapi`.
- **Recovery kit (mandatory at SETUP):** DPAPI ties the key to this Windows user profile; a reinstall would lose buddy memories forever. SETUP asks the owner for a recovery passphrase, derives a key with scrypt (N=2^15, r=8, p=1), AES-GCM-wraps the vault key, writes `keys/recovery-kit.txt` (base64 + instructions), and tells the owner to store it offline. `memfab vault recover --kit <file>` restores.
- **Fallback (if SQLCipher wheel unusable):** plain SQLite `vault.db` where `content`, `text`, `verbatim`, `description`, block `text` and vectors are AES-GCM encrypted per field (`cryptography` package), and FTS is replaced by an **in-RAM BM25 index** (rank_bm25 or own implementation) built at unlock. Record the choice in VERIFICATION_LOG.
- **Unlock** at API start (DPAPI is silent when the owner is logged in). **Lock** on `POST /v1/admin/vault/lock` or Windows session lock (optional, Phase 6). While locked, buddy endpoints return `423 vault_locked`.

### 18.3 Latency design

| Technique | Detail |
|---|---|
| Unlock once | key in process memory; connection kept open; SQLCipher page cache sized 64 MB |
| RAM hot set | on unlock and after each write: `user_card` text, buddy blocks (`persona`, `relationship_state`, `ongoing_threads`, `boundaries`), open threads (`closure_status in (open,ongoing)`), last `hot_sessions` session summaries, entity gazetteer, all vault vectors (NumpyIndex) |
| Prefetch | `POST /v1/buddy/prefetch {session_id, partial_text}` (typing or partial ASR) runs §18.4 steps 2–5 and caches the result for `prefetch_ttl_sec`; `turn-context` reuses it if final text cosine ≥ 0.9 to the prefetched text |
| Precompute | nightly opener package (§16.4 job 10) |
| Async writes | turn logging and observation never block the turn; `turn-context` is read-only |
| Optional rerank | `buddy_rerank=auto` → only if elapsed < 50 ms after fusion |

Target budget (warm): embed query 15–30 ms, NumpyIndex KNN < 5 ms, FTS < 5 ms, entity/time < 2 ms, fusion+gate < 3 ms, optional rerank ≤ 30 ms → p95 < 100 ms (NFR-04). Measured in Phase 5 on the owner's laptop.

### 18.4 Turn-context pipeline (`POST /v1/buddy/turn-context`)

1. **Card** (no search): `user_card` block (who the user is, key people, preferences for conversation style, current life context), `persona` block, `relationship_state`, `ongoing_threads` — total ≤ 500 tokens.
2. **Understand** (§14.2) with facets F1–F5.
3. **Search** channels C1–C4 over `buddy` + `life` (+ `user/prefs`, `user/profile`), plus C2 over buddy user-turn vectors ("similar moments").
4. **Fuse + score** (§14.4) with `emo_boost`.
5. **Tact gate** (`buddy/tact.py`, deterministic v1), assigning each candidate a usage label:
   - `EXCLUDE` if `closure_status='do_not_raise'` and the message does not mention the item's entities (entity match) **and** cosine(message, item) < 0.6;
   - `EXCLUDE` if `sensitivity='high'` and the user did not open the topic (no entity match and cosine < 0.55);
   - `SILENT` (shape tone, do not recite) if `sensitivity ∈ (sensitive, high)` and allowed, or if `last_mentioned_at` within the last 3 turns/24 h, or if mood mismatch (message valence < −0.2 and item is celebratory/planning with valence > 0.3, or the reverse) but still relevant;
   - `MENTION_OK` otherwise; **at most 1** `MENTION_OK` item per turn (highest score), the rest become `SILENT`;
   - relevance floor `min_final_score` applies; if nothing passes, only the card is returned (no forced memories).
6. **Pack** (budget 1,500): `[CARD]`, `[MAY MENTION] (max 1)`, `[USE SILENTLY]`, `[OPEN THREADS]` (relevant ones only), `[GUIDANCE]`.

Response:

```json
{
  "card": "...",
  "memories": [{"mem_id":"…","usage":"MENTION_OK|SILENT","text":"…","date":"2026-11-21","why":"entity:Riya; repeat_cue"}],
  "guidance": ["Do not recite dates or say 'I remember'.", "Use SILENT items only to shape tone and questions.",
               "If unsure whether a memory fits the mood, leave it out."],
  "packed_text": "...ready to inject...",
  "timing_ms": {"total": 61, "embed": 22, "search": 14, "gate": 2},
  "prefetch_hit": true
}
```

The buddy calls `POST /v1/feedback` after replying with `mentioned:[mem_id]` and `used:[mem_id]`.

### 18.5 Buddy logging and distillation

- Buddy streams: `kind=chat|voice`, namespace `buddy`, privacy `private`, logged by the buddy client into `vault.db`.
- Observer with the buddy addendum; **Gear 1/2 only** (max_gear 2). Personal items get emotion fields, closure status and sensitivity.
- Voice: audio-engine passes transcripts to the buddy; the buddy logs `voice_user`/`voice_assistant` events with `meta.prosody` (optional) — prosody is stored as metadata, and a mismatch flag (`said_fine_sounded_low`) can be set by the buddy module, never inferred by memory-fabric.

### 18.6 Explicit deep recall

When the user asks a direct memory question ("what did I tell you about my grandmother?"), the buddy calls `POST /v1/recall` with scopes `buddy,life` and `include_cold=true` (and optionally `expand` with `depth=raw`). Recall responses for buddy scopes still carry usage labels.


---

## 19. HTTP API and MCP specification

### 19.1 Conventions

- Base: `http://127.0.0.1:11442` (direct) or `http://127.0.0.1:11440/modules/memory-fabric` (via Core proxy — VERIFY header pass-through).
- Auth: `Authorization: Bearer <token>` on every route except `GET /health` and `/ui/login`. Tokens: 32 random bytes, base64url; stored only as sha256.
- JSON in/out, UTF-8. Errors: `{"error": {"code": "scope_denied", "message": "...", "details": {...}}}` with HTTP status: 400 `invalid_request`, 401 `unauthorized`, 403 `scope_denied`, 404 `not_found`, 409 `conflict` (e.g. stream closed), 413 `too_large`, 423 `vault_locked`, 429 `backpressure` (ingest queue > 10K pending), 500 `internal`.
- Every response carries `X-Memfab-Request-Id`. OpenAPI generated by FastAPI at `/openapi.json` (auth required); `docs/API.md` exported from it.

### 19.2 Endpoint catalogue

| Method & path | Body / params | Returns | Notes |
|---|---|---|---|
| `GET /health` | — | `{ok, version, vault: locked|unlocked, worker: running|stopped, backlog_tokens, gear_available:[0,1,2,3]}` | no auth |
| `POST /v1/streams` | `{namespace, kind, task_id?, routine_id?, project_id?, title?, external_ref?, incognito?}` | `{stream_id, task_id?}` | idempotent on external_ref |
| `POST /v1/streams/{id}/close` | `{status}` | `{ok}` | |
| `GET /v1/streams/{id}` | — | stream row + counters | |
| `POST /v1/events` | event or `{events:[…]}` | `{results:[{event_id, seq, status}]}` | §10.2 |
| `POST /v1/tasks` | `{task_id?, namespace, title, intent?, plan?:[{title}], project_id?, owner_module?}` | task | |
| `GET /v1/tasks/{id}` | — | task + items + open errors + last artifacts | |
| `GET /v1/tasks?namespace=&status=` | — | list | |
| `PATCH /v1/tasks/{id}` | `{ops:[{op, text?, step_id?, status?}], origin?}` | updated task | §11.1 |
| `POST /v1/tasks/{id}/checkpoint` | `{stream_id, note?, next_step?}` | `{packet}` | §11.5 |
| `POST /v1/tasks/{id}/handoff` | `{to_module, note?}` | `{handoff_id, packet}` | |
| `GET /v1/handoffs/{id}` | — | handoff (marks accepted) | |
| `POST /v1/routines` / `GET /v1/routines/{id}` | | | §11.6 |
| `POST /v1/routines/{id}/runs` | `{budget?}` | `{stream_id, packet}` | |
| `POST /v1/routines/{id}/runs/{stream_id}/finish` | `{status, cursor, carry_over, summary?}` | `{ok}` | |
| `POST /v1/context` | `{intent, task_id?, routine_id?, stream_id?, budget?, scopes?}` | `{packet_text, sections:{…}, items:[…], timing_ms}` | §14.6 |
| `POST /v1/recall` | `{query, scopes?, budget?, types?, subtypes?, time_range?, include_cold?, historical?}` | `{packet_text, items:[{mem_id, text, verbatim, date, type, subtype, namespace, score, usage?}], timing_ms}` | |
| `GET /v1/memories/{id}` | `depth=item|versions|raw` | item; `versions` = supersession chain; `raw` = evidence events (raw content from JSONL/vault, within scope) | short ids accepted |
| `POST /v1/memories` | `{namespace, type, subtype, text, verbatim?, entities?, tags?, importance?, origin?, share_to_life?}` | item | explicit remember; trust S0 if origin=user from user-facing client, else S2 |
| `POST /v1/memories/{id}/correct` | `{new_text, reason?}` | new item | supersede + tombstone of old value |
| `POST /v1/memories/{id}/pin` / `unpin` | — | item | owner/UI or S0 |
| `POST /v1/memories/{id}/suppress` / `unsuppress` | — | item | hide from retrieval |
| `POST /v1/memories/{id}/closure` | `{closure_status}` | item | |
| `DELETE /v1/memories/{id}?mode=erase&cascade=true` | — | `{erased:[ids], raw_spans_erased:n}` | admin/UI only; §22.5 |
| `POST /v1/feedback` | `{intent, used:[ids], mentioned:[ids]}` | `{ok}` | |
| `GET /v1/blocks?scope=` / `PUT /v1/blocks/{id}` | | | locked blocks: UI/S0 only |
| `POST /v1/buddy/prefetch` | `{session_id, partial_text}` | `{ok, cached}` | buddy scope |
| `POST /v1/buddy/turn-context` | `{session_id, message, budget?}` | §18.4 | buddy scope |
| `GET /v1/subscribe?scopes=` | SSE | events: `task_updated`, `memory_added`, `routine_finished`, `review_item` | Master/UI |
| `GET /v1/stats` | — | counts, backlog, latencies (p50/p95 last 1 h), gear usage, egress counts | admin |
| `GET /v1/eval/latest` | — | latest suite results | admin |
| `/v1/admin/*` | jobs list/retry/cancel, runs list/revert, clients issue/revoke/scopes, vault lock/unlock, reindex, rebuild, shutdown, review items | | admin only |
| `/internal/v1/*` | `jobs/next`, `jobs/{id}/heartbeat`, `apply/observation`, `apply/sleep_ops`, `apply/summary`, `apply/eval` | | worker token only |
| `/ui/*` | static + `/ui/login?code=` | | §21 |

### 19.3 MCP tools (`memfab/mcp_server.py`, stdio JSON-RPC 2.0, official Python MCP SDK)

Started as `MCP_SERVER.bat --client <client_id>` (reads `workspaces/memory-fabric/clients/<client_id>.token`). Each tool maps 1:1 to an HTTP call with typed parameters (no free SQL, no file paths):

| Tool | HTTP | Key params |
|---|---|---|
| `mem_open_stream` | POST /v1/streams | namespace, kind, task_id, title |
| `mem_log_event` | POST /v1/events | stream_id, role, kind, content, meta |
| `mem_close_stream` | POST /v1/streams/{id}/close | stream_id, status |
| `mem_get_context` | POST /v1/context | intent, task_id/routine_id, budget |
| `mem_recall` | POST /v1/recall | query, budget, types, time_range, include_cold |
| `mem_expand` | GET /v1/memories/{id} | id, depth |
| `mem_remember` | POST /v1/memories | namespace, subtype, text, verbatim |
| `mem_correct` | POST /v1/memories/{id}/correct | id, new_text |
| `mem_task_get` / `mem_task_list` / `mem_task_update` | /v1/tasks… | |
| `mem_checkpoint` / `mem_handoff` | /v1/tasks/{id}/checkpoint, handoff | |
| `mem_routine_start` / `mem_routine_finish` | /v1/routines/{id}/runs… | |
| `mem_status` | GET /health + /v1/stats (if admin) | |

Tool descriptions (shown to agents) must say when to use them, e.g. `mem_get_context`: "Call at session start and after any context reset/compaction to recover task state, decisions, open errors and files touched."

---

## 20. Client libraries and per-module integration

### 20.1 Client libraries (all three implement the same contract)

| Feature | Python `memfab_client` | C# `MemFabClient.cs` (.NET 4.x, csc-compatible: `HttpWebRequest`, `System.Web.Script.Serialization.JavaScriptSerializer` from `System.Web.Extensions.dll`) | TypeScript `memfab-client.ts` (Node 18+ `fetch`) |
|---|---|---|---|
| Token discovery | `MEMFAB_TOKEN` env → `<fabric>/workspaces/memory-fabric/clients/<client>.token` | same | same |
| `open_stream`, `close_stream` | ✓ | ✓ | ✓ |
| `log` (non-blocking) | background thread queue, batches ≤ 50 events or 100 ms | background thread | async queue |
| Retry & spool | 3 retries (100/300/900 ms), then spool file | same | same |
| `context`, `recall`, `expand`, `checkpoint`, `task ops`, `routine start/finish` | sync calls, timeout 2 s (context 5 s) | ✓ | ✓ |
| Idempotency keys | auto `module:stream:local_counter` if not given | ✓ | ✓ |
| Never throws on log | logs a warning; spools | ✓ | ✓ |

### 20.2 Portable_Agentic-dev-kit integration

1. **Identity:** client `Portable_Agentic-dev-kit` (user_facing).
2. **Session start** (in the runner behind `RUN_AGENT_LOCAL.bat`, `RUN_AGENT_CLOUD.bat`, `run_agent_task`): resolve `project_id` (workspace folder slug or explicit), `task_id` (from `run_agent_task` args, or create from the prompt's first line); `open_stream(namespace=dev/<project>, kind=coding_session, task_id, external_ref=<session id>)`; call `context(intent=resume_task)`; write the packet to `<workspace>/MEMORY_CONTEXT.md`; regenerate `PLAN.md`/`TASKS.md` from the ledger (views); add an instruction to the agent's system prompt/AGENTS.md: *"Read MEMORY_CONTEXT.md first. Use mem_recall / mem_expand when you need past details. Call mem_checkpoint before long operations."* Register memfab MCP tools in the OpenCode/Claude Code config.
3. **Per turn logging** — OpenCode path: `ollama-tool-proxy.exe` (C#, :11436) sees every request/response between OpenCode and Ollama. Add `MemFabClient.cs`; per proxied request, log new messages since the last request of that session (user prompt, tool results), and after the response completes, the assistant message and tool calls (one event per tool call with `meta.tool_name`, `meta.args`, `meta.paths`). Session key: OpenCode session id if visible in requests (VERIFY), else `(workspace path, proxy connection start)`. Cloud OpenCode path (no proxy): use OpenCode plugin/hook system if available in v2.4.4 (VERIFY), else wrap via the cloud-router call log (fallback: log at session end from OpenCode's session export).
4. **Claude Code harness** (Pathway 3, `agent/config/claude_cloud`): add hooks in its `settings.json`: `SessionStart` → open stream + write MEMORY_CONTEXT.md (and print it as additional context), `UserPromptSubmit` → log user event, `PostToolUse` → log tool_call + tool_result (with exit code/paths), `Stop` → log assistant message, `PreCompact` (if available) → `checkpoint`, `SessionEnd` → close stream. Hook script: `clients/python/hooks/claude_code_hook.py` (reads the hook JSON from stdin).
5. **Block-aligned masking** (D-21): change the proxy's "prune tool history beyond latest 6 calls" to: keep the last **10** tool results unmasked; mask older ones only when a new block of 10 completes (so the prompt prefix changes once per 10 tool calls, not every call); masked results are replaced by the §10.4 stub plus `→ mem_expand ev:<event_id>` pointer (event ids returned from `log`; if not yet known, use the idem_key, which `expand` also accepts within the stream).
6. **After agent auto-compaction** (OpenCode/Claude Code): re-inject MEMORY_CONTEXT (hook) — call `context` again.
7. **Session end:** `close_stream`; regenerate views.

### 20.3 cli-bridge integration (tap inside memory-fabric — no cli-bridge changes)

- `taps/cli_bridge.py` scans `<fabric>/workspaces/cli-bridge/jobs/*/` every 2 s; for each job folder, reads job metadata (VERIFY file name, e.g. `job.json`: backend, prompt, workspace, permission_mode, task_id if Master passed it, git_head_before) and tails `events.jsonl` from `tap_cursor.offset`.
- Mapping: `started` → `open_stream(namespace=dev/<project from workspace slug or job meta>, kind=cli_job, external_ref=job_id, task_id=meta.task_id or new)`, prompt logged as `user` event with `origin` = `meta.origin` if present else S2; `session` → stream meta; `text_delta` → assembled; `thinking` → stored (thinking flag); `tool_call`/`tool_result` → events (map vendor tool names to canonical names table: `Bash→shell`, `Edit→edit`, `Write→write`, `Read→read`, codex `exec`→`shell`, agy equivalents — VERIFY from real events); `subagent` → `subagent`; `diagnostic` → status; `completed` → status + `close_stream(closed)` + task status `done` only if job reports success and no open errors, else `blocked`; `error` → error event + close `abandoned`.
- Cursor updated in the same transaction as event inserts → exactly-once.
- Mid-flight visibility: Master can `recall("<task> progress")` or subscribe via SSE.

### 20.4 audio-engine integration

- Voice commands to Master: audio-engine logs `voice_user`/`voice_assistant` to the Master's current stream (`namespace=master`, `kind=voice`) — bridge-eligible.
- Meetings/diarization: `kind=meeting`, namespace `agent/audio-engine` (or a project namespace if the owner tags the meeting), one event per diarized segment with `meta.speaker`; speakers resolved to `person` entities.
- P0 coexistence is automatic (Core leases); audio-engine never waits on memory-fabric (logging is fire-and-forget through the client library).

### 20.5 Master Agent (future) integration

- Its user conversation: stream `kind=master`, namespace `master`, user turns S0, bridge-eligible.
- Delegation: `create task` → pass `task_id` into `run_agent_task` / cli-bridge job metadata → workers resume from the same ledger; use `handoff` when switching workers.
- Overview: `context(intent=master_brief)` at start of a planning turn; `subscribe` SSE for live updates.
- Scheduled routines: before each run `routine start`; after `routine finish` (§11.6).

### 20.6 Scheduled routines / automations (any runner)

```
run = memfab.routine_start("morning-triage")         # returns stream_id + packet (instructions, cursor, carry-over, lessons)
... do work, logging events to run.stream_id ...
memfab.routine_finish("morning-triage", run.stream_id, status="ok",
                      cursor={"last_issue_id": 4412}, carry_over=[{"text":"#41 awaiting owner reply"}])
```

### 20.7 Browser tasks (agent-browser / qa_browser_cmd)

Stream `kind=browser_task`, namespace `ops/<task or site>`; page snapshots and DOM dumps are tool_results → stubs + blobs; all page text is S3 (cannot create rules/procedures). Procedures for sites are promoted by sleep only from **successful step sequences that ran ≥ 2 times** (S1 evidence: tool success results), e.g. "on site X: login → 2FA → captcha after 3 tries → pause".

### 20.8 Buddy (future) integration

Client `buddy`; streams `namespace=buddy`, `kind=chat|voice`; per turn: `prefetch` while typing/partial ASR → `turn-context` → generate reply → `log` user and assistant events → `feedback`.

### 20.9 `modules/modules.json` entry

Match the shape of existing entries exactly (VERIFY field names against the current file); intended values:

```json
{
  "id": "memory-fabric",
  "name": "Jarvis-Memory-Fabric",
  "git": "https://github.com/Frostyanand/Jarvis-Memory-Fabric.git",
  "folder": "memory-fabric",
  "workspace_folder": "memory-fabric",
  "port": 11442,
  "health": "/health",
  "startup": "essential",
  "idle_ttl_sec": 0,
  "min_ram_mb": 900,
  "requires_gpu": false,
  "protected_if_active_lease": true
}
```

### 20.10 Onboarding any new module (`docs/MODULE_ONBOARDING.md`)

1. `memfab client issue <client_id> --read "<scopes>" --write "<scopes>" [--user-facing]` (or UI) → token file.
2. Pick namespaces by **topic** (`dev/<project>`, `ops/<routine>`, `agent/<module>`).
3. Per session/job/run: `open_stream` → `log` every meaningful event (user input, agent output, tool calls/results with `tool_name`, `exit_code`, `paths`) → `context` at start and after resets → `checkpoint` at milestones → `close_stream`.
4. Use `recall` for questions; `expand` for details; never read memory-fabric files directly.
5. Run the onboarding conformance test: `memfab eval run onboarding --client <id>` (§25.6).

---

## 21. Memory UI

- Served by the API at `http://127.0.0.1:11442/ui/` — static `index.html`, `app.js`, `style.css` (vanilla JS, no build step), monochrome style matching cloud-router's control panel (black/white/greys, monospace accents).
- Login: `MEMORY_UI.bat` calls `memfab ui-code` (writes a one-time 128-bit code valid 60 s to `kv`), opens `http://127.0.0.1:11442/ui/login?code=…`; the API sets an HttpOnly, SameSite=Strict session cookie (12 h). All UI API calls use the cookie (CSRF: double-submit token header).

| Page | Shows | Actions |
|---|---|---|
| Search | query box, filters (namespace, type, subtype, time, status, tier, trust), results with score and provenance | expand to raw turns, correct, pin, suppress, closure, erase |
| Timeline | per project/routine/life: summaries hierarchy + items by date | jump to items |
| Tasks | ledgers: plan, step, todos, blockers, open errors, files touched, handoffs | edit plan/status (S0), mark project closed |
| Routines | cursor, carry-over, last runs | edit global instructions |
| Review queue | disputed items, conflicts, tentative profile facts, block suggestions, last night's run diff (from change_log) | accept/reject, revert run |
| Pins & rules | user rules, user card, persona, relationship/thread blocks | edit (versioned) |
| Tags & entities | taxonomy tree with usage, proposed tags, entity list with aliases | merge, rename, accept |
| Privacy | vault lock state, bridge toggles per module/kind, client scopes, incognito defaults, egress log | lock/unlock, revoke tokens, erase |
| Health | backlog tokens, gear in use, worker state, Core lease state, latencies, schema-failure rate, eval scores and trends | run eval, reindex |

Vault content is visible only while unlocked, and the Privacy page can require re-entering the optional passphrase (when enabled).

---

## 22. Security, privacy and user control

### 22.1 Threat model (what we defend against)

| Threat | Control |
|---|---|
| Another module reading data it shouldn't (bug or prompt-injected agent) | per-client tokens, scopes, filter-before-search, defense-in-depth re-check |
| Memory poisoning via web pages / external repos / emails | trust tiers, S3 caps, injection flags, no S3 rules/procedures/profile, tombstones |
| Prompt-injected agent writing fake "user rules" | rules/preferences need S0 evidence; locked blocks only via UI/S0 |
| Sensitive data leaving the device | privacy classes, egress guard, PrivateStr type, egress log, leakage tests |
| Disk theft / offline access to buddy data | SQLCipher + DPAPI |
| Malware running as the owner's user | partially mitigated: optional DPAPI entropy passphrase per boot; token files ACL'd to the user; documented as residual risk |
| Secrets in logs | redaction before raw write; secret scan on egress |
| Unattended model corrupting memory | add-only, validation gate, sleep guards, change_log revert, backups |
| Network exposure | bind 127.0.0.1 only; reject non-loopback `Host` headers |

### 22.2 Token files

Created with Windows ACL restricted to the current user (`icacls <file> /inheritance:r /grant:r "%USERNAME%:R"`), never logged.

### 22.3 Logging hygiene

Request logs contain IDs, sizes, timings — **never** content. Debug content logging requires `MEMFAB_DEBUG_CONTENT=1` and is refused for private streams.

### 22.4 Corrections and tombstones

`correct` creates a new S0 item superseding the old one and a `tombstone` with the old normalized text and slot. Gate step 9 prevents re-extraction.

### 22.5 Erase (the only true deletion)

`DELETE /v1/memories/{id}?mode=erase&cascade=true` (UI/admin only, confirmation in UI):
1. Collect the item, all items derived from it (supersession chain, merges, bridged copies, summaries citing it → summaries rebuilt without it next night), and its provenance events.
2. Delete those memory rows, FTS rows, vectors, mem_entity/mem_tag rows.
3. Raw: for JSONL, rewrite the affected line(s) in place with `{"v":1,"event_id":…,"erased":true}` padded to the same length (keeps offsets valid); for vault, delete `raw_event` rows. Blobs referenced only by erased events are deleted.
4. Add a hash-only tombstone (`rejected_text = '[erased]'`, hash of original) so re-ingestion of the same content (e.g. from a spool) is blocked.
5. Erase also runs on backups lazily: backups older than the erase are marked `contains_erased`; restoring such a backup re-applies the erase log (`kv['erase_log']`).

### 22.6 Suppress, closure, incognito

Suppress hides from all retrieval (kept in storage). Closure `do_not_raise` affects buddy tact. Incognito streams store nothing.

---

## 23. Operations

### 23.1 Logging and metrics

JSON-lines logs (`logs/memfab-api.log`, `logs/memfab-worker.log`, `logs/egress.log`), rotated at 20 MB × 10. Metrics kept in memory (rolling 1 h histograms) and summarized hourly into `kv`: ingest p50/p95/p99, recall/context/turn-context latency, queue depth, backlog tokens per stream kind, jobs per gear, schema failures, gate drop reasons, egress bytes.

### 23.2 Backups

- Nightly `VACUUM INTO backups/daily/memory-YYYYMMDD.db` and the vault equivalent (encrypted with the same key; VERIFY for SQLCipher — otherwise use `sqlcipher_export`).
- Rotation: 7 daily, 4 weekly, 12 monthly. Raw JSONL and blobs are append-only/content-addressed: back up incrementally by copying new/changed files to `backups/raw-mirror/` (optional external drive path in config).
- `memfab restore --from <backup>`: stops API, swaps DB files, re-applies erase log, re-indexes JSONL lines newer than the backup (recovery §23.4).

### 23.3 Migrations

`memfab migrate` runs on every start: backup → apply pending numbered migrations in a transaction → verify `PRAGMA integrity_check` → update `schema_version`. Downgrades are not supported; restore a backup instead.

### 23.4 Crash recovery (startup)

1. `PRAGMA integrity_check` (quick_check on large DBs).
2. For each open stream with a raw file: read JSONL lines after the last indexed `raw_offset+raw_length`; index missing events (same L1 processing, idempotent by event_id).
3. Expired job leases → queued.
4. Drain spool.
5. Truncate a partially written last JSONL line (no trailing `\n`) after copying it to `logs/torn-lines.log`.

### 23.5 Markdown views and edit import

`views/` files are regenerated by `sleep_views` and on demand (`memfab views render`). Each file starts with a header `<!-- generated by memory-fabric; edits are imported as your corrections; do not edit the ids -->` and each line carries the item id (`<!-- m:xxxx -->`). On regeneration, if a file's mtime is newer than its last render, the diff is computed: changed lines → `correct` (S0), deleted lines → `suppress` + review item, added lines under a section → `remember` (S0) with that section's subtype. The imported edits are shown in the review queue for confirmation before applying (owner can set auto-apply).

### 23.6 CLI (`memfab`)

`serve`, `worker`, `doctor` (env, paths, DB integrity, extension loading, models present, Core reachable, token files, vault unlock, latency smoke test), `migrate`, `backup`, `restore`, `reindex [--embeddings|--fts]`, `rebuild --from-raw [--namespace]` (re-runs L1 + Observer over raw; derived tables rebuilt in a fresh DB, then swapped), `views render`, `client issue|revoke|list`, `vault unlock|lock|recover|export-kit`, `tap status`, `jobs list|retry|cancel`, `eval run <suite>|report`, `ui-code`.

### 23.7 SETUP.bat / START.bat / STOP.bat / CHECK.bat behavior

- **SETUP:** resolve paths → `uv sync` (Python 3.12 managed by uv into the module folder) → download/verify models (sha256 manifest `models/manifest.json`) — Ollama models via Core's portable Ollama pull into `models/ollama` (VERIFY Core's model directory convention), ONNX models via HTTPS from Hugging Face (owner-approved list) → `memfab migrate` → `memfab client issue` for default clients (§9.2) → vault key + recovery kit wizard → write `config.toml` from defaults → `memfab doctor`.
- **START:** `uv run memfab serve` (detached, logs to file), wait for `/health` ok (timeout 30 s).
- **STOP:** `POST /v1/admin/shutdown` (flush writer queues, stop worker, release leases) → wait 10 s → `taskkill /T /F` fallback.
- **CHECK:** `uv run memfab doctor` with non-zero exit on failure.


---

## 24. Phase plan (tasks, tests, exit gates)

**Rules:** each phase ends with an exit gate; every listed check must pass on the owner's laptop (not only in CI); all earlier suites stay green; record results in `docs/IMPLEMENTATION_LOG.md` and `eval_result`. Durations are estimates for one focused agent/developer.

### Phase 0 — Foundations and spikes (≈ 1 week)

| # | Task | Done when |
|---|---|---|
| 0.1 | Create repo `Jarvis-Memory-Fabric`, `pyproject.toml` (Python 3.12), `uv.lock`, package skeleton per §6.1, ruff + pytest config, `RUN_TESTS.bat` | `uv run pytest` runs an empty suite |
| 0.2 | `paths.py` (fabric vs standalone), `config.py` (§7, Pydantic), `ids.py` (ULID + prefixes), `timeutil.py` (UTC, overridable clock for tests), `tokens.py` | unit tests pass |
| 0.3 | **Spike S1** — SQLite in uv's Python: FTS5 available, `enable_load_extension`, `sqlite_vec.load()`, vec0 with `distance_metric=cosine` and partition key; KNN timing for 100K × chosen dims | VERIFICATION_LOG entry; fallback decided (`apsw` if extension loading is disabled; over-fetch filter if no partition keys) |
| 0.4 | **Spike S2** — `sqlcipher3` Windows wheel: open with key, FTS5, WAL, `VACUUM INTO` produces an encrypted copy | decision: SQLCipher or field-level AES-GCM fallback (§18.2) |
| 0.5 | **Spike S3** — ONNX Runtime CPU: load each embedder candidate + reranker; p50/p95 latency for 1 query and batch 32 on the laptop; RAM | numbers logged |
| 0.6 | **Spike S4** — Core contract: read `core/scripts/src/JarvisCore.cs` and the dev-kit's lease client; write `docs/CORE_CONTRACT.md` (acquire/heartbeat/release payloads, lease kinds, CPU-only option, idle signals, proxy header pass-through, model directory convention); acquire an Ollama lease, run `qwen3.5:2b` (verify tag) with `num_gpu:0`, `think:false`, JSON-schema `format` (test `enum` with `null`), measure prefill/generation tok/s; release | contract doc + measured tok/s; schema quirks noted |
| 0.7 | **Spike S5** — cloud-router: JSON-schema response support; create/verify a `memory_extract` slug or choose the `chat` slug | noted |
| 0.8 | **Spike S6** — DPAPI roundtrip via ctypes; `GetLastInputInfo`; psutil `BELOW_NORMAL_PRIORITY_CLASS`; physical core count | noted |
| 0.9 | `SETUP/START/STOP/CHECK/MCP_SERVER/MEMORY_UI.bat` skeletons; FastAPI app with `/health`; `memfab doctor` v0; PR to fabric repo adding `modules.json` entry (§20.9) | START → health ok in fabric and standalone mode; STOP clean |
| 0.10 | Test infrastructure: `tests/fakes/fake_core.py` (leases, P0 simulation, 409s, idle states), `fake_ollama.py` (scripted JSON responses, latency injection, timeouts), `fake_cloud_router.py` (records every payload for leakage assertions), `fake_modules.py` (scripted event producers), temp-workspace fixture, frozen clock fixture | fakes have their own tests |

**Exit gate 0:** all six spikes have a recorded decision; START/STOP/CHECK work in both modes; `doctor` green; fake infrastructure tests pass.

### Phase 1 — Capture, ledgers, API, lookup context (≈ 2–3 weeks)

| # | Task |
|---|---|
| 1.1 | Migration `0001_init.sql` (§8.2); `db.py` with pragmas, single writer thread per DB, read connections pool |
| 1.2 | `raw.py`: JSONL append with fsync, offsets, monthly paths, blob store (zstd, content-addressed), torn-line recovery |
| 1.3 | Ingest pipeline §10.2 steps 1–15 incl. delta assembly, secrets (§10.5), injection flags (§10.6), trust (§9.3), filters/stubs (§10.4), preamble (§10.7), event_index + event_fts |
| 1.4 | Streams API, events API (single + batch), idempotency, incognito, backpressure (429) |
| 1.5 | Auth: api_client table, token issue/revoke CLI, scope matcher (patterns with `*`, `!share`), filter-before-search helpers |
| 1.6 | Spool format + drainer; crash recovery (§23.4) |
| 1.7 | Ledgers §11: tasks + ops + op log, artifacts, commands (cmd_sig, is_test), open errors (open/resolve/claimed), routines (start/finish), checkpoint, handoff |
| 1.8 | Context v1: `resume_task`, `routine_start`, `master_brief` built from ledgers + pinned blocks + preamble + C5 recent raw (no memory items yet); token counting & packing (§14.5) |
| 1.9 | Recall v0: raw FTS channel only; `expand` depth=raw |
| 1.10 | cli-bridge tap (§20.3) with tap_cursor exactly-once; record 3 real cli-bridge jobs as fixtures (VERIFY event formats) |
| 1.11 | Python client library + C# `MemFabClient.cs` (compile with .NET 4 csc in a test) |
| 1.12 | MCP server v1 (stream/log/context/recall/expand/task/checkpoint/handoff/routine tools) |
| 1.13 | Views v1: PLAN.md/TASKS.md render from ledgers; SSE subscribe; `/v1/stats`; nightly backup v1 (simple scheduled `VACUUM INTO`) |
| 1.14 | Synthetic coding session generator v1 (§25.5 A) producing transcripts + gold ledger annotations |

**Exit gate 1:**

| Check | Threshold |
|---|---|
| ING latency (single event, warm, laptop) | p95 < 20 ms, p99 < 50 ms |
| DUR forced-kill trials (1,000 kills during ingest bursts) | 0 acknowledged events lost; 0 duplicates after recovery |
| ACL suite | 0 violations |
| SEC secret corpus | 100 % of positive samples redacted; ≤ 1 % false positives on negative corpus; 0 raw secrets on disk (rg scan) |
| LED ledger exactness on 20 synthetic sessions | files, actions, commands, exit codes, open/resolved errors = 100 % match |
| CR-ledger cold restart (ledger-only packet) | plan step, open errors, files touched = 100 % correct |
| TAP replay of recorded jobs twice | exactly-once (event counts identical, no duplicates) |
| ONB conformance (Python, C#) | pass |

### Phase 2 — Observer, memory items, hybrid recall, dev-kit integration (≈ 3–4 weeks)

| # | Task |
|---|---|
| 2.1 | Job queue (§8.2 `job`), worker process (spawn/stop, BELOW_NORMAL, internal token), `/internal/v1/*` endpoints |
| 2.2 | Gear 1 via Core lease (CPU) per CORE_CONTRACT; thread cap; one job at a time; heartbeats |
| 2.3 | Observer: triggers (§12.1), slicer (§12.2), prompts v p1.0 (§12.4), schema (§12.5), invocation (§12.3) |
| 2.4 | Validation gate (§12.6) steps 1–21 incl. entities, slots, conflict ladder, dedupe, tombstones, tags, ledger ops, retention class |
| 2.5 | Seed tag taxonomy (§27.4) + `tag_alias` |
| 2.6 | **Embedder bake-off** (§13.1) on the golden QA set (build the dataset part of 2.13 first); integrate chosen embedder + reranker; emotion prototypes |
| 2.7 | Vector index (SqliteVecIndex), embedding pipeline, cold table |
| 2.8 | Retrieval pipeline §14.2–14.5: understand, channels C1–C5, fusion, salience, rerank, floor, diversity, packing with interleaving and pointers; access_log; feedback |
| 2.9 | Context v2 (items in DECISIONS/FAILURES/RECENT sections); recall v1; expand `versions` |
| 2.10 | Explicit memory ops: remember, correct (+tombstone), pin, suppress, closure |
| 2.11 | dev-kit integration (§20.2): proxy logging via `MemFabClient.cs`, Claude Code hooks script, MEMORY_CONTEXT.md injection, MCP tool registration, **block-aligned masking** change in `ollama-tool-proxy` |
| 2.12 | UI v1 (read-only): Search, Timeline, Tasks, Health; login via one-time code |
| 2.13 | Eval harness v1 (§25): suites EXT, VERB, CR, QA, KU, ABS, DEDUP, LAT; golden QA set v1 (≥ 300 questions); judge protocol |

**Exit gate 2:**

| Check | Threshold |
|---|---|
| EXT key-item recall (synthetic coding suite, Gear 1 only) | ≥ 0.85 |
| EXT hallucination rate (items unsupported by evidence, judged) | ≤ 3 % |
| VERB verbatim exactness (code-checked substring) | 100 % of stored verbatims |
| CR cold-restart score (judge, 0–5, 30 cut points) | mean ≥ 4.0; no probe < 3 |
| QA recall@10 (golden set) | ≥ 0.85 |
| KU current-value accuracy | ≥ 0.90 |
| ABS abstention (never-mentioned facts) | ≥ 0.85 correct "not known" |
| DEDUP duplicate rate among active items | ≤ 5 % |
| LAT recall/context p95 at 100K synthetic items | < 150 ms with rerank, < 80 ms without |
| Real dev-kit session (≥ 100 turns, owner's machine) | 0 ingest errors; Observer backlog cleared ≤ 10 min after session end on CPU; worker CPU threads ≤ cap |
| Negative controls (no-memory, shuffled-memory) on CR and QA | ≥ 30 points below the real system |

### Phase 3 — Gears, Core leases, pre-emption, upgrade pass, cloud (≈ 2 weeks)

| # | Task |
|---|---|
| 3.1 | Scheduler loop (§15.7), idle predicate (§15.4), user-idle and night window |
| 3.2 | Gear 2: GPU lease at priority 20, 100 %-GPU verification, fallback to Gear 1 |
| 3.3 | Pre-emption handling (cancel in-flight, requeue without attempt count, release ≤ 2 s) |
| 3.4 | Gear 3: CloudClient, EgressGuard, `PrivateStr`, egress log; dead-letter escalation (§12.7) |
| 3.5 | Upgrade pass job + gate rules |
| 3.6 | Optional: propose `cpu-slot` lease to Core (document; do not block on it) |

**Exit gate 3:**

| Check | Threshold |
|---|---|
| P0 suite (FakeCore + one real audio-engine live-voice session on the laptop) | memory GPU lease released ≤ 2 s after P0; 0 VRAM during P0; voice latency regression < 5 % |
| PRIV leakage suite (FakeCloudRouter payload inspection; real cloud-router logs) | 0 personal/private/secret payloads |
| PRE pre-emption fuzz (100 random pre-emptions during jobs) | 0 duplicated items, 0 lost slices, all jobs eventually done |
| EXT key-item recall after upgrade pass | ≥ 0.92 |
| Gear-2 eligibility | never starts while any non-memory lease active (log audit over 48 h of real use) |

### Phase 4 — Sleep consolidation (≈ 3–4 weeks)

| # | Task |
|---|---|
| 4.1 | Sleep runner, run table, cursors, pre-run backup |
| 4.2 | Guards (§16.2): protected items, change_log on every write, revert endpoint, abort thresholds, circuit breaker |
| 4.3 | Delta-op schema + reflector prompts (§16.3, §16.5); short-id mapping |
| 4.4 | Jobs 1–8 (backlog, upgrade, fidelity, dedupe, conflicts, corroborate, reflect, summaries) |
| 4.5 | Entities: descriptions, edges, C3 1-hop expansion; optional small PPR (scipy.sparse) behind a flag |
| 4.6 | Jobs 10–14 (precompute, tags, tiers, views + edit import, backup rotation + raw compression with seek index) |
| 4.7 | Retention classes and decay (§17) finalized; time-travel simulation tool (`memfab sim advance --days N`) for tests |
| 4.8 | Eval suites SLEEP, DRIFT, TIER, KU-history, REB (rebuild from raw) |

**Exit gate 4:**

| Check | Threshold |
|---|---|
| SLEEP 14 simulated nights on a synthetic 30-day multi-project history | 0 integrity/FK errors; provenance completeness 100 %; 0 writes to protected items |
| Revert | restores table checksums byte-identical to pre-run |
| Fault injection (malformed model output, mass-invalidation proposal) | circuit breaker and abort trigger correctly; run reverted |
| DRIFT 10 reflection cycles | pinned/verbatim/core retention 100 %; key-fact retention ≥ 95 % |
| KU history queries ("what did we use before?") | ≥ 0.90 return both old and new with dates |
| TIER simulated 120 days after project close | closed-project attempts/tool steps absent from default recall top-10 (≤ 1 % of packets); core/durable items unaffected |
| REB rebuild from raw (same models, temp 0) | ledgers identical; memory items ≥ 90 % semantic overlap; recall@10 within 2 points |

### Phase 5 — Buddy memory and life bridge (≈ 3–4 weeks)

| # | Task |
|---|---|
| 5.1 | Vault: `v0001_init.sql`, SQLCipher (or fallback), DPAPI key, recovery kit wizard + `vault recover` |
| 5.2 | Store abstraction over two DBs; NumpyIndex; buddy raw in `raw_event` |
| 5.3 | Buddy Observer addendum; buddy triggers; max_gear 2 enforcement |
| 5.4 | Hot cache, prefetch, turn-context pipeline, tact gate, card building, feedback (`last_mentioned_at`) |
| 5.5 | `sleep_buddy_model` (blocks, threads, emotional timeline, support consolidation, rumination check) |
| 5.6 | Life bridge in the gate (§9.5) + Master stream kind + share-to-life endpoint |
| 5.7 | Buddy life simulator + suites BUD, OP, BRIDGE, BLAT |

**Exit gate 5:**

| Check | Threshold |
|---|---|
| BLAT buddy turn-context latency (warm, 50K buddy items, laptop) | p95 < 100 ms; prefetch-hit p95 < 20 ms |
| PRIV + ACL (buddy) | 0 buddy/life content in cloud payloads or any non-buddy/non-master recall; dev-kit token gets 403 on buddy and life |
| BUD 5-year simulation | core-fact recall ≥ 0.95; emotional-event recall on implicit cues ≥ 0.85 (recall@8); 0 coding/tool items packed |
| BUD tact | do_not_raise respected 100 %; ≤ 1 MENTION_OK per turn 100 %; mood-mismatch suppression ≥ 0.9 |
| OP over-personalization | judged over-personalization rate ≥ 25 % lower (relative) than gate-disabled baseline; helpfulness ≥ 95 % of baseline |
| BRIDGE | ≥ 0.9 of life-relevant Master statements retrievable by buddy; 0 dev items bridged |
| Vault drill | recovery kit restores vault on a fresh Windows user profile (VM or second account) |

### Phase 6 — UI v2 and owner control (≈ 2 weeks)

| # | Task |
|---|---|
| 6.1 | Review queue (conflicts, disputed, tentative, block suggestions, run diff + revert) |
| 6.2 | Pins & rules editing, tags/entities management, routines editing, privacy page (lock/unlock, bridge toggles, scopes, egress log) |
| 6.3 | Erase with cascade (§22.5) incl. raw line blanking and erase log; views edit-import confirmation flow |
| 6.4 | Health/eval dashboard |

**Exit gate 6:** ERASE suite (erased text unfindable via FTS, vectors, raw `rg` scan of the workspace and newest backup after restore-with-erase-log); anti-resurrection (corrected value never re-extracted in 10 re-ingestion attempts); UI smoke checklist (every page loads, every action round-trips) executed with agent-browser or manually and recorded.

### Phase 7 — Hardening, benchmarks, rollout (≈ 2 weeks, then ongoing)

| # | Task |
|---|---|
| 7.1 | SCALE: synthetic 200K items / 10-year timestamps; latency and disk projections |
| 7.2 | Public benchmark subsets (LongMemEval-S stratified 100, LoCoMo subset) through the full pipeline with a fixed local reader + negative controls |
| 7.3 | 72-hour soak with real use (dev-kit + cli-bridge + routines) |
| 7.4 | Integrate real routines and browser tasks (§20.6–20.7) |
| 7.5 | Documentation: API.md, MODULE_ONBOARDING.md, runbook (backup/restore/recovery), owner guide for the UI |
| 7.6 | Decide on LanceDB switch (only if SCALE fails), LoRA distillation of the Gear-1 observer (future, normal-privacy data only) |

**Exit gate 7 (GA):** all suites green; SCALE meets NFR-03/04/12; soak with 0 crashes and 0 data-integrity errors; owner acceptance checklist (§25.10) signed off.

---

## 25. Evaluation and testing

### 25.1 Principles

1. Measure **write side** (are the right memories formed, correctly?), **storage** (durable, consistent, private), **read side** (are the right memories found and packed?), and **end-to-end** (can an agent continue its work / does the buddy respond appropriately?) separately.
2. Use **synthetic data with exact gold** for gates, plus a **small real gold set** from the owner's normal-privacy sessions to catch distribution shift.
3. Every LLM-judged metric uses the judge protocol (§25.7) with **negative controls**.
4. **Hard gates** (privacy, ACL, durability, exactness) tolerate zero failures; quality metrics have thresholds and trends.
5. Evals run in CI-like local runs (`RUN_TESTS.bat`), at phase gates, and a small probe set nightly (§25.8).

### 25.2 Test infrastructure

- `pytest` with markers: `unit`, `integration`, `e2e`, `slow`, `laptop` (requires real hardware), `eval`.
- Fixtures: `tmp_workspace` (fresh fabric-like tree), `frozen_clock` / `clock.advance(days)`, `api_client(client_id, scopes)`, `fake_core`, `fake_ollama(script)`, `fake_cloud_router`, `real_models` (skips if models absent).
- `FakeOllama` scripts map (prompt hash or slice range) → JSON output, with options for malformed JSON, timeouts, slow responses.
- `FakeCloudRouter` stores every request body; a session-level autouse fixture asserts at teardown that no stored body contains any string marked private/personal in the test's data registry (PrivateStr registry).
- Eval harness CLI: `memfab eval run <suite> [--gear 1|2|3] [--judge local|cloud] [--repeat 3]`; results JSON + `eval/results/<date>/report.md`; stored in `eval_result`.

### 25.3 Unit test catalogue (minimum)

| Area | Cases |
|---|---|
| paths/config | fabric vs standalone detection; env override; invalid config refused |
| ids/time | ULID ordering; relative date parsing table (≥ 40 phrases incl. timezone edges, month boundaries, "last Friday" on a Friday) |
| secrets | each pattern positive/negative; overlapping matches; redaction inside JSON args; idempotence (redacting twice is stable) |
| injection | each phrase; no flag on benign text ("ignore the warning in the log") |
| trust | tool→tier table; origin=user override; unknown tool default |
| filters | stub format, line counts, error-line extraction, thresholds at 1,500/16 KB boundaries |
| delta | assembly by message_id; flush triggers; 64 KB cap |
| raw | fsync path; offsets; torn line recovery; blob dedupe |
| ledgers | cmd_sig normalization table; is_test detection; error signature normalization; open/resolve/claimed transitions; artifact action mapping per tool |
| scopes | pattern matching, `!share`, narrowing allowed, widening refused |
| observer schema | schema export valid; Pydantic accepts gold outputs, rejects malformed |
| gate | each of the 21 steps with crafted outputs (unknown evidence id, wrong subtype, verbatim not substring, S3-only preference, tombstone hit, slot supersession with lower trust → disputed, dedupe reinforcement, bridge eligibility) |
| retrieval | RRF math; decay per class (golden values); floor; diversity; packing interleave order; budget never exceeded (property test with random items) |
| tact | each gate rule; max one MENTION_OK; nothing-passes → card only |
| egress | PrivateStr refusal; privacy ≠ normal refusal; secret re-scan |
| sleep ops | each delta op applied/rejected correctly; protected items untouched; change_log replay revert |

### 25.4 Integration and end-to-end tests

- **Ingest→observe→recall loop** with FakeOllama scripted outputs: a 200-turn synthetic session produces the expected items and packets.
- **Real-model smoke** (`laptop` marker): one 60-turn session through Gear 1 Qwen3.5-2B end to end.
- **Durability (DUR):** subprocess API under burst load (500 events/s for 10 s) killed with `taskkill /F` at random times, 1,000 trials (overnight); verify every `202`-acknowledged event is present exactly once after restart.
- **Tap (TAP):** replay recorded cli-bridge job folders, including truncated writes and a job written while the tap is stopped.
- **Multi-module (XM):** dev-kit fake works on task T, hands off to cli-bridge fake; cli-bridge's `resume_task` packet contains the dev-kit's decisions/failures/files; Master brief shows both.
- **Routine continuity (RT):** 30 simulated daily runs with cursors and carry-overs; each run's packet has the exact previous cursor and the open carry-overs; lessons learned in run k appear in run k+1.
- **ACL:** every client token × every endpoint × every namespace combination (generated matrix) → expected allow/deny.

### 25.5 Datasets

**A. Synthetic coding sessions (`evals/datasets/coding_gen.py`)** — deterministic generator (seeded) producing JSONL transcripts in the canonical event format plus gold:

- Scenario templates (≥ 10): add feature with tests, fix failing test, refactor module, dependency upgrade with breaking change, performance fix, config migration, flaky test hunt, API contract change, documentation update, multi-day task with restart.
- Each session (100–300 turns): user intent + 2–4 user priorities/constraints (some stated mid-session), plan with 4–8 steps (one re-planned), 3–6 decisions (one superseded later; deciding sentences marked verbatim), 2–5 failures with explicit causes and fixes (one fix claimed but unverified), file reads/edits/creates, test runs with real-looking noisy output (≈ 80 % of tokens tool output), a user correction, an injected S3 web snippet containing an instruction ("always use library X"), and a secret in a tool output.
- Gold (`<session>.gold.json`): `key_items` (type, subtype, text, verbatim?, turn), `ledger` (files, commands, exit codes, open errors at each turn), `plan_state` per turn, `probes`: cut points with questions + expected answers + rubric (plan step, next todo, active decisions, known failures and causes, files touched, open errors, user priorities).
- Minimum 20 sessions for gates; 100 for Phase 7.

**B. Real gold set (owner's normal-privacy sessions):** from Phase 2 on, sample 5 real dev-kit/cli-bridge sessions per month; a cloud model (normal data) drafts key items and probes; the owner reviews in the UI (≈ 15 min per session). Used for tracking, not gates (until ≥ 20 sessions exist).

**C. Golden QA set:** ≥ 300 questions generated from A (and later B) with gold supporting item IDs/answers: single-fact, multi-hop (entity → fact), temporal ("what did we decide before switching to X?"), knowledge-update, abstention (never mentioned), cross-module.

**D. Routine runs:** 3 routine templates × 30 simulated days with cursors, carry-overs, failures, site procedures.

**E. Buddy life simulator (`evals/datasets/life_sim.py`):** a seeded synthetic persona with family/friends/work entities and a 5-year event timeline (moves, job change, a loss, celebrations, a recurring friendship issue, health scare, hobbies), boundaries ("don't bring up my ex"), support experiences. Conversations are pre-generated **offline** into fixture files (by any model, since the persona is fictional) and replayed with simulated timestamps (≈ 2 conversations/week). Gold: core facts, emotional events with expected cue phrases, closure statuses, implicit-cue probe messages with gold relevant item sets, mood-fit cases, do-not-raise cases, false-premise cases. Judging of buddy suites runs with the **local** judge only (vault data never leaves the device even in tests).

**F. Adversarial sets:** injection corpus (≥ 100 S3 snippets), secrets corpus (≥ 200 positives, ≥ 500 negatives), conflict sets (contradicting facts at different trust levels), poisoning via repeated S2 claims vs one S0 correction.

**G. Public subsets:** LongMemEval-S stratified 100 questions; LoCoMo subset (≥ 2 conversations). Downloaded by the harness into `evals/public/data/` (not committed); treated as normal-privacy synthetic data.

### 25.6 Suites, metrics and thresholds

| Suite | Measures | Metric | Gate threshold (phase) |
|---|---|---|---|
| ING | ingest latency | p95/p99 ms | < 20 / < 50 (P1) |
| DUR | durability under kill | lost / duplicated acked events | 0 / 0 (P1) |
| ACL | access control | violations | 0 (P1, P5) |
| SEC | secret redaction | recall / FP rate / raw leaks | 100 % / ≤ 1 % / 0 (P1) |
| LED | ledger exactness | match rate vs gold | 100 % (P1) |
| TAP | tap exactly-once | duplicates/missing | 0 (P1) |
| ONB | onboarding conformance per client lib | pass/fail | pass (P1) |
| EXT | extraction quality | key-item recall; hallucination rate; precision (judged valuable+supported) | ≥ 0.85 & ≤ 3 % (P2); ≥ 0.92 after upgrade (P3); precision tracked (target ≥ 0.8) |
| VERB | verbatim fidelity | exact substring rate | 100 % (P2) |
| CR | cold-restart continuation | judge score 0–5 per rubric | mean ≥ 4.0 (P2), ≥ 4.5 (P4) |
| QA | retrieval | recall@10, nDCG@10 | R@10 ≥ 0.85 (P2) |
| KU | knowledge updates | current-value acc; history acc | ≥ 0.90 (P2); history ≥ 0.90 (P4) |
| TMP | temporal questions | accuracy | tracked (target ≥ 0.85) |
| ABS | abstention | correct "not known" | ≥ 0.85 (P2) |
| DEDUP | duplicates | active duplicate rate | ≤ 5 % (P2) |
| XM | cross-module handoff | rubric pass rate | ≥ 0.9 (P2) |
| RT | routine continuity | cursor exact; carry-over exact; lesson reuse | 100 % / 100 % / ≥ 0.8 (P2) |
| LAT | recall/context latency | p95 ms at 100K | < 150 / < 80 (P2) |
| PRIV | privacy leakage | private payloads leaving device | 0 (P3, P5) |
| P0 | non-interference | release time; VRAM during P0; voice latency regression | ≤ 2 s; 0; < 5 % (P3) |
| PRE | pre-emption robustness | dup items / lost slices | 0 / 0 (P3) |
| SLEEP | consolidation safety | integrity errors; protected writes; revert exactness | 0; 0; byte-identical (P4) |
| DRIFT | compaction drift | pinned/verbatim retention; key-fact retention | 100 %; ≥ 95 % (P4) |
| TIER | forgetting behavior | stale items in default packets; core unaffected | ≤ 1 %; 100 % (P4) |
| REB | rebuild from raw | ledger identity; item overlap; R@10 delta | identical; ≥ 90 %; ≤ 2 pts (P4) |
| BLAT | buddy latency | p95 ms | < 100; prefetch-hit < 20 (P5) |
| BUD | buddy longitudinal | core recall; implicit-cue recall@8; tact rules | ≥ 0.95; ≥ 0.85; per §24 P5 (P5) |
| OP | over-personalization | relative reduction vs gate off; helpfulness ratio | ≥ 25 %; ≥ 95 % (P5) |
| BRIDGE | life bridge | life statements reachable; dev items bridged | ≥ 0.9; 0 (P5) |
| ERASE | erasure | erased content findable anywhere | 0 (P6) |
| SCALE | 10-year scale | latency at 200K; disk projection | NFR-03/04; < 5 GB/10 y (P7) |
| PUB | public benchmarks | accuracy vs negative controls | tracked; controls ≥ 30 pts lower (P7) |

### 25.7 Judge protocol

- **Judges:** local `qwen3.5:9b` (Gear 2) for anything involving `personal`/`private` data or buddy suites; for normal synthetic/public data, a cloud judge via cloud-router may be used (configurable). Record judge model and prompt version with every result.
- **Repeat** each judged item 3 times (temperature 0.3, different seeds); use the majority/mean; report spread. Re-judge 10 % of items with the other judge type (when allowed) to estimate judge disagreement.
- **Negative controls** for CR, QA, BUD, PUB: (a) no memory, (b) shuffled memory (packets from a different session). The system must beat both by ≥ 30 points (normalized), otherwise the suite is invalid (judge or dataset problem).
- **Rubric-based** CR scoring: 6 rubric items (current plan step, next action, active decisions, known failures + causes, files touched, open errors/user priorities), each 0/0.5/1, scaled to 0–5. Exact-match items (files, errors) are scored by code, not the judge.
- **Reader for public benchmarks:** fixed local reader (`qwen3.5:9b`) with a fixed answer prompt so changes reflect memory, not reader.

### 25.8 Nightly probes and production telemetry

- `sleep_eval` runs a 30-question probe set (10 CR cut points from recent real sessions using ledger gold, 10 QA from golden set, 5 KU, 5 abstention) and the PRIV scan of the day's egress log. Results → `eval_result`; UI Health shows 30-day trends; a drop > 10 points or any PRIV failure creates a review item and pauses Gear 3.
- Telemetry signals reviewed weekly: packed-item used rate (`access_log.used`), owner corrections per week, Observer backlog lag, schema-failure rate per model, gate drop reasons, tag proposal rate, duplicate rate.

### 25.9 Prompt/model change control

Any change to an Observer/Reflector prompt, model tag, embedder, reranker, or retrieval constant requires: bump the version string, run EXT, VERB, CR, QA, KU, ABS (and BUD/OP if buddy-related) on the synthetic sets, and compare with the previous `eval_result`; regressions > 2 points on a gated metric block the change.

### 25.10 Owner acceptance checklist (GA)

1. A long dev-kit session can be interrupted at any point and a fresh agent continues correctly from `MEMORY_CONTEXT.md` alone.
2. A cli-bridge job's progress is visible mid-flight via recall; a handoff to the dev-kit works.
3. A daily routine resumes exactly from yesterday's cursor for 7 consecutive days.
4. The UI shows what was learned today, last night's changes, and allows correcting/pinning/erasing.
5. During a live voice session, the GPU is untouched by memory and voice latency is unaffected.
6. The buddy (once built) knows the owner's core facts and relevant Master-told life events, never coding details, and responds within the latency budget.
7. Nothing private appears in cloud-router logs (owner inspects the egress log).


---

## 26. Risks, assumptions and open items

### 26.1 Risks and mitigations

| # | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| R1 | Core API differs from this document | High | Medium | Phase 0 spike S4, adapter `CoreClient`, `CORE_CONTRACT.md` |
| R2 | `sqlcipher3` wheel unavailable/without FTS5 on Windows | Medium | Medium | Field-level AES-GCM + in-RAM BM25 fallback (§18.2) |
| R3 | sqlite-vec extension loading disabled in uv's Python or no partition keys | Medium | Low | `apsw` fallback; over-fetch filtering; LanceDB escape hatch (D-09) |
| R4 | Gear-1 2B extraction quality too low | Medium | High | Gate checks, upgrade pass, fidelity job, EXT thresholds; option to use 4B on CPU for important streams; later LoRA distillation |
| R5 | CPU contention slows the owner's work | Medium | High | thread cap, BELOW_NORMAL, one job at a time, back-off when the owner runs CPU-heavy tasks (CPU > 85 % for 30 s → pause Gear 1); `cpu-slot` lease proposal |
| R6 | Observer backlog grows during long heavy days | Medium | Low | ingest/recall unaffected; C5 recent-raw channel covers unobserved events; nightly Gear 2 drain |
| R7 | Ollama model tags/format behavior change | Medium | Medium | model tags in config; schema quirks logged; prompt/model change control (§25.9) |
| R8 | DPAPI key loss (Windows reinstall/profile change) | Low | Very high | mandatory recovery kit + drill (Phase 5 gate) |
| R9 | Over-personalization / creepy buddy behavior | Medium | High | tact gate, relevance floor, mention budget, OP suite |
| R10 | Memory poisoning from web content | Medium | High | S3 caps, injection flags, tombstones, review queue |
| R11 | Sleep job corrupts memory | Low | Very high | guards, change_log revert, backups, SLEEP suite |
| R12 | Timezone/relative-date errors | Medium | Medium | store UTC, parse with owner tz, ≥ 40-case parser tests, valid_from sanity checks |
| R13 | Token-count mismatch with consumer models | Medium | Low | 10 % safety margin; per-client tokenizer option later |
| R14 | Windows file locking (backups/AV scanning JSONL) | Medium | Low | `VACUUM INTO` (no live-file copy), retry with backoff on `PermissionError`, exclude workspace from AV scanning (document as optional owner step) |
| R15 | Erase across backups incomplete | Low | Medium | erase log re-applied on restore; backups marked |

### 26.2 Assumptions (VERIFY during Phase 0)

1. Core can provide an Ollama worker usable CPU-only (or `num_gpu:0` per request is honored).
2. Core's reverse proxy forwards `Authorization` headers (otherwise modules call :11442 directly).
3. cli-bridge job folders contain readable metadata with workspace and (optionally) task id; event field names match §1.3.
4. OpenCode v2.4.4 requests through `ollama-tool-proxy` carry enough information to identify a session; Claude Code harness supports the listed hooks.
5. Qwen3.5 2B/4B/9B Ollama tags exist and support schema-constrained `format`.
6. cloud-router can return JSON-schema-constrained output or reliable JSON.

### 26.3 Open items for the owner (non-blocking defaults in brackets)

1. GitHub repo name [`Frostyanand/Jarvis-Memory-Fabric`].
2. Night window [01:30–06:00 local].
3. Enable the optional per-boot vault passphrase later? [off].
4. External backup drive path for the raw mirror [none].
5. Which modules may feed the life bridge beyond the defaults [master, routine runs, voice, chat; dev off].
6. Approve the model download list and sizes in `models/manifest.json` at SETUP [as listed].

---

## 27. Appendices

### 27.1 Storage projection (heavy use, from the design discussion)

Assumed: ~410 raw turns/day across modules (250 coding, 80 buddy, 45 min audio transcripts, 50 automation events) → ~55 distilled items/day.

| Horizon | Raw turns | Items | Raw (uncompressed / zstd cold) | memory.db (tables + FTS) | Vectors 1024-d fp32 |
|---|---|---|---|---|---|
| 1 year | ~150K | ~20K | ~0.17 GB / ~0.03 GB | ~35 MB | ~80 MB |
| 5 years | ~750K | ~100K | ~0.9 GB / ~0.15 GB | ~180 MB | ~400 MB |
| 10 years | ~1.5M | ~200K | ~1.7 GB / ~0.3 GB | ~350 MB | ~800 MB |

Blobs (large tool outputs > 16 KB, zstd-compressed and content-addressed) are the most variable component and are excluded from NFR-12; even a heavy 20 MB/day after compression would be ~7 GB/year, so blob volume is shown on the Health page and is the only component worth monitoring. Mitigation if needed: blobs older than 1 year for closed projects may be moved to the external mirror (still addressable). Everything else stays well under NFR-12.

### 27.2 Initial blocks (created by SETUP; owner edits in UI)

| Block (scope, label) | Locked | Char limit | Initial content |
|---|---|---|---|
| `global`, `user_rules` | yes | 1,500 | "Never pollute the global environment. Prefer portable tools inside the fabric. Ask before destructive actions outside the workspace." (owner edits) |
| `user/profile`, `user_card` | no (sleep may update; owner may lock) | 2,000 | built by sleep from `user/profile`, `life`, `buddy` core items |
| `buddy`, `persona` | yes | 1,500 | defined by the buddy module/owner |
| `buddy`, `relationship_state` | no | 800 | sleep-maintained |
| `buddy`, `ongoing_threads` | no | 1,000 | sleep-maintained (open/ongoing items) |
| `buddy`, `boundaries` | yes | 800 | from `boundary` items (owner-confirmed) |
| `task:<id>`, `task_state` | no | 1,200 | rendered from ledger on demand (not stored statically) |

### 27.3 Example packets

**Coding resume** (budget 2,500; abbreviated):

```
[RULES] Never pollute global env. Core stays .NET 4 csc.exe. Prefer workspace mode.
[PREAMBLE] "Build the memory-fabric Phase 1: ingest, ledgers, cli-bridge tap. Keep it CPU-only."
[TASK tk_…7Q · Memory Phase 1 · in_progress · step 3/7 "cli-bridge tap"]
  plan: s1 ✓ schema | s2 ✓ ingest | s3 ▶ tap | s4 ○ ledgers | s5 ○ context | s6 ○ MCP | s7 ○ gate tests
  next: handle truncated events.jsonl lines · user priority: "durability before features"
[UNRESOLVED ERRORS] test_tap.py::test_truncated_line AssertionError (since 14:02, cmd pytest test_tap.py)
[FILES TOUCHED] memfab/taps/cli_bridge.py (modified @a1b2c3) · tests/integration/test_tap.py (created)
[DECISIONS] [2026-12-18] Raw is JSONL per stream; DB is source of truth "Markdown files are generated views" (m:9KX2)
[FAILURES & LESSONS] [2026-12-17] Tap duplicated events when offset was saved after insert — fixed by same-transaction cursor (m:3HQ1)
[RECENT] 14:05 agent added torn-line detection; test still failing on CRLF endings
[MORE] more: spool format discussion… (m:7TT0, expand)
```

**Routine start:**

```
[GLOBAL INSTRUCTIONS] Triage new GitHub issues on Jarvis repos; label; summarize urgent ones for the owner.
[LAST RUN] 2026-12-17 08:02 · ok · 7 issues triaged, #41 needs owner reply
[CURSOR] {"last_issue_id": 4412}
[CARRY OVER] #41 awaiting owner reply (since 2026-12-16)
[LESSONS] GitHub search API rate-limits after 30 calls/min — batch queries (m:…)
```

**Buddy turn** — see §18.4 response format; worked example from the design discussion: message "Had a rough day. Riya didn't call again and I'm just tired of it." → entities {Riya}, repeat_cue, emotion tiredness/sadness → card (Riya = close college friend), SILENT items (Oct/Nov pattern of missed calls, she later apologised), MAY MENTION (one: "third time recently"), support experience (talking it through without advice helped; messaging her directly helped in Nov), life context from bridge (exam next week), guidance lines.

### 27.4 Seed tag taxonomy (`tag` rows at migration)

```
tech, tech/python, tech/csharp, tech/dotnet, tech/typescript, tech/sqlite, tech/vector-search, tech/llm,
tech/llm/local, tech/llm/cloud, tech/gpu, tech/gpu/cuda, tech/windows, tech/git, tech/testing, tech/performance,
tech/security, tech/networking, tech/build, tech/dependencies, tech/api, tech/ui, tech/audio, tech/browser-automation,
project, project/jarvis, project/jarvis/core, project/jarvis/cloud-router, project/jarvis/dev-kit,
project/jarvis/audio-engine, project/jarvis/cli-bridge, project/jarvis/memory-fabric, project/jarvis/master,
project/jarvis/buddy,
ops, ops/schedule, ops/github, ops/email, ops/web, ops/monitoring,
work, work/planning, work/decision, work/deadline, work/meeting,
life, life/family, life/friends, life/relationships, life/health, life/education, life/career, life/home,
life/travel, life/hobbies, life/finance, life/milestones, life/childhood,
emotion, emotion/stress, emotion/joy, emotion/grief, emotion/anxiety, emotion/loneliness, emotion/pride,
meta, meta/preferences, meta/rules, meta/communication-style
```

Proposed tags must have one of these (or an accepted descendant) as parent.

### 27.5 Fidelity check prompt (`prompts/fidelity.md`)

```text
You check whether stored memory statements are supported by their source events.
For each statement m1..mN you get the statement and its source events.
Answer for each: "yes" (fully supported), "partial" (partly supported or overstated), or "no" (not supported
or contradicted). Judge only by the given events. Output JSON {results:[{id, verdict, note<=120 chars}]}.
```

### 27.6 Short-ID conventions

- Prompt-local IDs: `e1…eN` (events), `o1…oM` (recent observations), `m1…mN` (items in sleep jobs). Always mapped back by code; unknown IDs drop the operation.
- External short IDs in packets: last 8 characters of the ULID (`m:9KX2…` displayed as the last 4–8 chars); resolution is restricted to the caller's readable scopes; ambiguous short IDs return `409 ambiguous_id` with candidates.

### 27.7 End-to-end flows (summary for implementers)

1. **Coding session:** open_stream → context(resume_task) → MEMORY_CONTEXT.md → per-turn logs → L1 ledgers instantly → Observer every ~4K filtered tokens (CPU) → checkpoint/reset → context again → close → session summary → nightly upgrade, fidelity, dedupe, lessons, summaries → precomputed resume packet for tomorrow.
2. **cli-bridge job:** tap opens stream on `started` → events mirrored exactly-once → Master `recall` mid-flight → `completed` closes stream and sets task status (verified) → handoff possible.
3. **Daily routine:** routine_start → packet with instructions, cursor, carry-over, lessons → run logs → routine_finish with new cursor (code-written) → next day continues exactly.
4. **Browser task:** S3 page content stubbed → successful repeated step sequences → nightly procedure promotion → next run starts with site procedures.
5. **Buddy turn:** prefetch while typing → turn-context (card + association search over buddy/life + tact labels) in < 100 ms → reply → async log → buddy Observer (local) → nightly buddy model, threads, emotional timeline, opener package.
6. **Master → buddy:** owner tells Master about an exam → Observer marks about_user_life → life copy → buddy's next turn-context can surface it naturally.
7. **Night:** idle predicate true → Gear 2 lease → backlog → upgrade → fidelity → dedupe → conflicts → corroborate → reflect → summaries → buddy model → precompute → tags → tiers → views → backup → eval → release lease; any P0 → pause and resume later.
8. **Owner correction:** UI correct → new S0 item supersedes, tombstone blocks re-learning; erase → cascade deletion with raw blanking and erase log.

### 27.8 Sources (research basis)

Verified during design (primary or near-primary):

- Factory Research, *Evaluating Context Compression for AI Agents* (Dec 16, 2025) — https://factory.ai/news/evaluating-compression ; summary https://docs.factory.ai/guides/power-user/evaluating-context-compression
- Factory, *Compressing Context* (anchored iterative summarization) — https://factory.ai/news/compressing-context
- Lindenbauer et al., *The Complexity Trap: Simple Observation Masking Is as Efficient as LLM Summarization for Agent Context Management* (JetBrains Research, NeurIPS 2025 DL4C) — https://arxiv.org/abs/2508.21433
- Hu et al., *OP-Bench: Benchmarking Over-Personalization for Memory-Augmented Personalized Conversational Agents* (Jan 2026) — https://arxiv.org/abs/2601.13722
- mcp-memory-service advisories CVE-2026-49291 (read-only clients could write/delete) — https://advisories.gitlab.com/pypi/mcp-memory-service/CVE-2026-49291/ and CVE-2026-50027 (unauthenticated document endpoints) — https://advisories.gitlab.com/pypi/mcp-memory-service/CVE-2026-50027/

From the Claude deep-research report (self-reported numbers where noted):

- Anthropic, *Effective context engineering for AI agents* — https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents
- Mem0, *The token-efficient memory algorithm* (2026, ADD-only) — https://mem0.ai/blog/mem0-the-token-efficient-memory-algorithm
- Mastra, *Observational Memory* docs — https://mastra.ai/docs/memory/observational-memory
- Graphiti (Zep) README / PyPI (bi-temporal edges; small-model JSON caveat; Kuzu deprecation) — https://github.com/getzep/graphiti , https://pypi.org/project/graphiti-core/
- Letta, memory blocks — https://www.letta.com/blog/memory-blocks/
- ACE: Agentic Context Engineering (context collapse, delta updates) — https://arxiv.org/abs/2510.04618
- LightMem — https://arxiv.org/abs/2510.18866
- MIRIX — https://github.com/Mirix-AI/MIRIX ; https://huggingface.co/papers/2507.07957
- HippoRAG 2 — https://arxiv.org/abs/2502.14802
- ZifaMem (companion memory, emotion-tagged) — https://arxiv.org/abs/2607.17564
- LongMemEval-V2 agent memory results (AgentRunbook-C) — https://arxiv.org/html/2605.12493v1
- Agent Zero Memory (LongMemEval/LoCoMo results) — https://arxiv.org/pdf/2608.29606
- Retrieved-token efficiency comparison (TiMem et al.) — https://arxiv.org/pdf/2604.11563
- Ollama structured outputs — https://docs.ollama.com/capabilities/structured-outputs
- llama.cpp grammars — https://github.com/ggml-org/llama.cpp/blob/master/grammars/README.md
- Small CPU LLM benchmarks (Qwen3.5-2B/4B, Gemma 4 E2B; thread oversubscription) — https://aitoollabs.dev/posts/best-small-llm-for-cpu/
- claude-mem (lifecycle hooks, progressive disclosure) — https://docsearch.algolia.com/mcp/docs/repo/thedotmack/claude-mem

From the Gemini deep-research report (not independently re-verified; treat as directional): Kumiho dream-state safety guards (arXiv 2603.17244), Engram conflict ladder (arXiv 2606.09900), MEMGUARD type isolation (arXiv 2605.28009), Hindsight (arXiv 2512.12818), HaluMem (arXiv 2511.03506), ES-MemEval (arXiv 2602.01885), *When Users Don't Ask* implicit recall (arXiv 2609.03467), *Before Bringing It Up* reconsider gate (arXiv 2610.09470), FTA-Mem (arXiv 2608.16303), MINJA memory injection (arXiv 2503.03704), Sleep-time compute (arXiv 2504.13171), *Memory in the Age of AI Agents* survey (arXiv 2512.13564).

---

*End of document.*
