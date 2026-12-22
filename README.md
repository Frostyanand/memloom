<div align="center">

# MemLoom

**Local-first, sleep-consolidated long-term memory engine for AI agents, coding assistants, and companions.**

Lossless capture · Hybrid FTS + vector + entity recall · Deterministic task ledgers · 14-job nightly consolidation · Encrypted SQLCipher vault · True cascade erase · 20 MCP tools · 9-tab Owner UI

[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP Tools](https://img.shields.io/badge/MCP-19%20tools-6E56CF)](docs/API.md)
[![HTTP API](https://img.shields.io/badge/HTTP%20API-98%20routes-009688)](docs/API.md)
[![Tests](https://img.shields.io/badge/tests-569%20passing-2EA043)](#benchmarks--verification)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

</div>

---

Most "agent memory" tools are thin wrappers around a vector database: they embed raw chat snippets, dump duplicate or stale facts into your prompt, leak secrets, lose track of multi-step tasks, and can't truly delete what you tell them to forget.

**MemLoom** (package name `memfab`) is a standalone, loopback-only memory service built to act like an actual long-term memory architecture — plug it into **any** chatbot, coding agent, MCP client, or multi-agent orchestrator over HTTP (`127.0.0.1:11442`) or stdio MCP.

> Runs 100% standalone with zero external orchestrator required. *(Originally built alongside [Jarvis-Automation-Fabric](https://github.com/Frostyanand/Jarvis-Automation-Fabric), with optional Core GPU-lease integration when present.)*

---

## Why MemLoom vs. Typical RAG Memory

| Capability | Naive Vector RAG | MemLoom |
|---|---|---|
| **Source of truth** | Mutable embeddings | Append-only `fsync` JSONL raw log + zstd blobs (full DB rebuild anytime) |
| **Secret safety** | Stores API keys verbatim | 11-pattern secret redaction *before* anything hits disk or SQLite |
| **Prompt-injection & trust** | Web text can overwrite rules | Strict `S0`–`S3` trust floor; web/external (`S3`) text can never create rules/prefs |
| **Task continuity** | Fuzzy snippet guesses | Deterministic ledgers for plans, todos, blockers, files, commands, errors & routines |
| **Retrieval** | Cosine top-k only | Hybrid **7-channel** search (FTS5 + BLAS vector + 1-hop entity graph + time + raw + emotion + support), RRF, decay, diversity & hard token budget |
| **Stale / conflicting facts** | Keeps both forever | 21-step validated Observer, slot-conflict ladder, hash-only tombstones, and **14-job nightly Sleep** with full diff & revert |
| **Private companion memory** | Mixed in one DB | Separate **SQLCipher-encrypted vault** (`vault.db`) + Windows DPAPI + offline recovery kit + deterministic **tact gate** |
| **Deletion / privacy** | Deletes one vector row | **True cascade erase** across DB, FTS, vectors, raw JSONL, `.zst` blobs, summaries, blocks & backups (via `erase.log.jsonl`) |
| **Cloud safety** | Sends everything upstream | Double-walled egress guard (`PrivateStr` + API verification) — vault data **never** leaves the machine |

---

## Architecture

```mermaid
flowchart LR
    Agents["Any Agent / Chatbot / IDE\n(MCP · HTTP · Python · TS · C# · Claude Hook)"] --> Ingest["Ingest Pipeline\nSecrets Redact · S0-S3 Trust\nInjection Flag · >64KB Delta · Blobs"]
    Ingest --> Raw["Append-Only Raw Log\n(JSONL + zstd blobs)"]
    Ingest --> Ledgers["Deterministic Ledgers\nTasks · Files · Commands\nOpen Errors · Routines"]
    Ingest --> Obs["3-Gear Observer & 21-Step Gate\nGrounding · Verbatim · Conflicts\nTombstones · Life Bridge"]
    Obs --> Store["memory.db (SQLite)\nWAL · FTS5 · sqlite-vec + BLAS Cache"]
    Obs --> Vault["vault.db (SQLCipher)\nEncrypted Companion Memory\nDPAPI + Offline Recovery Kit"]
    Store --> Sleep["14-Job Nightly Sleep Engine\nDedup · Reflect · Summaries · Tiers\nDiff & Full Revert (Main + Vault)"]
    Vault --> Sleep
    Store --> Recall["Hybrid Retrieval & Tact Gate\nC1-C7 · RRF · Decay · Diversity\nToken-Budgeted Packets"]
    Vault --> Recall
    Recall --> Agents
    UI["9-Tab Owner UI\n127.0.0.1:11442/ui/"] <--> Store
    UI <--> Vault
```

---

## Benchmarks & Verification

Measured locally on consumer hardware (Intel i7-13700HX, 16 GB RAM, RTX 4050 6 GB VRAM, `embeddinggemma-300m-q4`, `qwen3.5:4b`):

| Benchmark / Gate | Result |
|---|---|
| Automated test suite (`pytest`, non-live) | **`569 passed, 0 failed`** (`7m 14s`) |
| `SCALE` — **200,000 items / 10-year span** | `recall` p95 **`100.8 ms`** · `context` p95 **`77.7 ms`** · projected 10-yr disk **`0.87 GB`** |
| Real-model **Gear-2 Observer (`qwen3.5:4b`)** | Recall `0.89–0.94`, hallucination `0.0` across seeds 1–3 |
| Real-model **Sleep consolidation (`qwen3.5:4b`)** | All 6 model-driven jobs ran live — **`16/16` valid JSON** (`bad_output: 0`) |
| Secret redaction & erase cascade | Byte-scanned across main DB, vault DB, raw JSONL, `.zst` blobs, and restored backups — zero leaks |

---

## 3-Minute Standalone Quickstart (Windows)

```powershell
git clone https://github.com/Frostyanand/memloom.git
cd memloom

.\SETUP.bat      # Creates Python 3.12 .venv via uv (--extra onnx), migrates DB, issues scoped client tokens
.\START.bat      # Starts local HTTP API on http://127.0.0.1:11442
.\CHECK.bat      # Runs memfab doctor health check
.\MEMORY_UI.bat  # Opens the 9-tab Owner UI with a single-use 60s login code
```

Stop cleanly anytime with `.\STOP.bat`.

### Optional: Models for Semantic Search & Local Consolidation
MemLoom works immediately with FTS + hash fallback, and reaches full quality with:
- **Embeddings (recommended):** `embeddinggemma-300m-q4` (ONNX, CPU-friendly; falls back gracefully to `bge-m3-int8` -> `bge-small-en-v1.5-int8` -> `HashEmbedder`).
- **Observer & nightly Sleep (recommended):** Ollama running `qwen3.5:4b` (Gear 2 GPU). *(Avoid relying on `qwen3.5:2b` for extraction — recall is weak; see [`docs/OPEN_ITEMS.md`](docs/OPEN_ITEMS.md).)*

### Optional: Initialize the Encrypted Companion Vault
For personal / companion bots whose memories must be encrypted at rest and isolated from coding/work namespaces:

```powershell
.\.venv\Scripts\python.exe -m memfab.cli vault init
```
This prompts for a recovery passphrase (hidden input, min 8 chars), creates a DPAPI-protected `workspace\keys\vault.key.dpapi`, and writes an offline **`workspace\keys\recovery-kit.txt`** — **move a copy off your PC**.

---

## Connect Any Agent in Seconds

### 1. MCP Server (Claude Desktop, Cursor, Antigravity, Any Stdio Client)
Exposes **19 `mem_*` tools** (`mem_get_context`, `mem_recall`, `mem_remember`, `mem_correct`, `mem_feedback`, `mem_expand`, `mem_open_stream`, `mem_log_event`, `mem_close_stream`, `mem_task_get`, `mem_task_list`, `mem_task_update`, `mem_checkpoint`, `mem_handoff`, `mem_routine_start`, `mem_routine_finish`, `mem_buddy_turn_context`, `mem_buddy_prefetch`, `mem_status`):

```json
{
  "mcpServers": {
    "memloom": {
      "command": "C:\\path\\to\\memloom\\MCP_SERVER.bat",
      "args": ["--client", "master"]
    }
  }
}
```

### 2. Python SDK (`clients/python/memfab_client`, stdlib-only, non-blocking + offline spool)
```python
from memfab_client import MemFabClient

mem = MemFabClient("http://127.0.0.1:11442", token_file="workspace/clients/master.token")

# Recover task state, constraints & relevant memories at session start
ctx = mem.get_context(intent="master_brief", budget=1500)

# Ask memory anything (hybrid FTS + vector + entity + time + decay)
hits = mem.recall("what did we decide about the database schema?", budget=900)

# Explicitly store a durable preference or decision
mem.remember(namespace="dev/my-app", subtype="decision", text="Use SQLite WAL with a single writer thread.")
```

### 3. TypeScript, C# & Claude Code Hook
- **TypeScript (Node 18+, `fetch` only):** [`clients/typescript/memfab-client.ts`](clients/typescript/memfab-client.ts)
- **C# (single file, .NET 4 `csc`):** [`clients/csharp/MemFabClient.cs`](clients/csharp/MemFabClient.cs)
- **Claude Code Hooks (auto-logs sessions, writes `MEMORY_CONTEXT.md` on start, checkpoints on compact):** [`clients/python/hooks/claude_code_hook.py`](clients/python/hooks/claude_code_hook.py)

### 4. Client Token Management
```powershell
.\.venv\Scripts\python.exe -m memfab.cli client list
.\.venv\Scripts\python.exe -m memfab.cli client issue my-agent --read "agent/my-agent,user/prefs" --write "agent/my-agent"
.\.venv\Scripts\python.exe -m memfab.cli client revoke my-agent
```

---

## Core Guarantees & Companion Vault Policy

- **Loopback only:** Strictly enforces `Host` matching `127.0.0.1` / `localhost` / `[::1]` (`403 forbidden_host` otherwise).
- **Namespace ACLs:** Clients only read/write their granted scopes (`dev/*`, `ops/*`, `agent/<id>`, `user/prefs`, `life`, `buddy`), including `/v1/blocks`.
- **Cross-store `buddy ↔ life` sharing & erase:** Sharing a private memory to `life` is atomic (checks `life!share` *before* writing to vault) and links via `bridged_from`.
  - Erasing the **private original** in `vault.db` cascades **forward** to erase the shared `life` copy in `memory.db` too.
  - Erasing the **shared `life` copy** removes it from the wider store while **leaving the private original intact** in `vault.db`.
- **Disaster recovery:** Restore old backups without resurrecting erased text:
  ```powershell
  .\.venv\Scripts\python.exe -m memfab.cli erase restore-backup --backup <file> --dest <file> [--vault] [--force]
  ```
  Or rebuild the entire main SQLite index from the raw JSONL log:
  ```powershell
  .\.venv\Scripts\python.exe -m memfab.cli rebuild --from-raw --dest <new-workspace>
  ```

---

## Owner UI (`http://127.0.0.1:11442/ui/`)

Nine loopback-only pages protected by single-use 60 s login codes, `HttpOnly` + `SameSite=Strict` cookies, and `X-CSRF-Token`:
- **Search** · **Timeline** · **Tasks** (plan, todos, blockers, open errors, handoffs) · **Routines** · **Review** (queue + sleep run diff & revert) · **Pins & rules** · **Tags & entities** · **Privacy** (vault lock/unlock, bridge toggles, client revoke, egress log) · **Health** (metrics, safe eval suites, reindex)

---

## Evaluation & Tests

```powershell
# Full non-live test suite (569 tests)
.\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider --ignore=tests/live --ignore=tests/e2e/test_durability_latency.py

# Built-in eval suites (QA, KU, ABS, DEDUP, VERB, ACL, LAT, SCALE, ERASE, BUD, OP, BRIDGE, PRIV, DRILL, ...)
.\.venv\Scripts\python.exe -m memfab.cli eval run QA KU ABS DEDUP VERB ACL ERASE

# Public benchmark harness (place LongMemEval-S / LoCoMo JSON in evals/public/data/)
.\.venv\Scripts\python.exe -m memfab.cli eval run PUB --public-data evals/public/data --model qwen3.5:4b
```

---

## Honest Limitations & Platform Notes

- **Windows-first today:** Batch/PowerShell launchers and DPAPI vault key sealing (`vault.key.dpapi`) are Windows-native. Linux/macOS users can run the main memory store directly with Python 3.12 (`uvicorn` / `memfab`), and would need a keyring adapter for the encrypted Buddy Vault.
- **Models are external:** Install Ollama / ONNX weights separately if you want semantic embeddings and local LLM consolidation.
- **Public benchmarks & soak:** The `PUB` harness for LongMemEval-S and LoCoMo is built and tested; datasets are not bundled. See [`docs/OPEN_ITEMS.md`](docs/OPEN_ITEMS.md) for every known open item and measurement.

---

## Documentation

| Doc | Contents |
|---|---|
| [`docs/API.md`](docs/API.md) | Complete HTTP API reference (98 routes) & 20 MCP tools |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Operations, backups, restore, sleep & troubleshooting |
| [`docs/UI_GUIDE.md`](docs/UI_GUIDE.md) | Guide to all 9 Owner UI tabs & controls |
| [`docs/MODULE_ONBOARDING.md`](docs/MODULE_ONBOARDING.md) | Plugging a new module or agent into MemLoom |
| [`docs/OPEN_ITEMS.md`](docs/OPEN_ITEMS.md) | Honest list of open items & tuning notes |
| [`docs/VERIFICATION_LOG.md`](docs/VERIFICATION_LOG.md) | Measured benchmark & real-model verification logs |

---

## License

[MIT](LICENSE) © 2026 [Frostyanand](https://github.com/Frostyanand)
