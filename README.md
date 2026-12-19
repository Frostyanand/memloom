# Jarvis Memory Fabric (`memory-fabric`)

A standalone memory service. Any module or agent connects over local HTTP (`127.0.0.1:11442`) or MCP (stdio) to log events and get back task/file/command/error state and token-budgeted context packets. It runs with or without the Jarvis Core.

Status: Phases 0-4 of `docs/IMPLEMENTATION_PLAN.md` (lossless capture, deterministic ledgers, Observer pipeline with a validation gate, memory items, hybrid recall, explicit memory operations, read-only UI, evaluation harness, GPU/cloud gears with pre-emption, egress guard, the nightly upgrade pass, and sleep consolidation with guarded, revertible runs, tiering, raw compression, views, backups and rebuild-from-raw). Phases 5-7 are not built yet. Everything above was also run against the real Core, Ollama, GPU and cloud-router (`tests/live/`, opt-in with `MEMFAB_LIVE=1`); the real-model extraction numbers are still missing because the app holds the 6 GB GPU and no small observer model is installed. See `docs/IMPLEMENTATION_LOG.md` and `docs/VERIFICATION_LOG.md` (what was measured and what could not be).

## Run

```
SETUP.bat      # creates .venv with uv, migrates the DB, issues client tokens
START.bat      # starts the API
CHECK.bat      # doctor
STOP.bat       # graceful stop
MCP_SERVER.bat # stdio MCP server (17 mem_* tools)
MEMORY_UI.bat  # one-time login code -> owner UI at http://127.0.0.1:11442/ui/
RUN_TESTS.bat  # pytest
```

Inside the Jarvis fabric (a `core/` folder two levels up) it uses `core/toolchain/uv.exe` and `workspaces/memory-fabric`. Standalone it uses `./workspace` and `MEMFAB_UV`.

## Connect

* HTTP: `docs/API.md` (generated), bearer token per client from `workspace/keys/`.
* Python: `clients/python/memfab_client` (stdlib only, non-blocking `log`, spools while the API is down).
* C#: `clients/csharp/MemFabClient.cs` (single file, .NET 4 csc).
* TypeScript: `clients/typescript/memfab-client.ts` (Node 18+, `fetch` only; runs on Node 22 with `--experimental-strip-types`).
* MCP: `MCP_SERVER.bat`.
* Claude Code: `clients/python/hooks/claude_code_hook.py` (+ `settings.example.json`) logs a session and writes `MEMORY_CONTEXT.md` on start.
* Onboarding a module: `docs/MODULE_ONBOARDING.md`.

## Guarantees

* Append-only raw log (fsync) is the source of truth; the SQLite index can be rebuilt from it.
* Secrets are redacted before anything is written; tokens are per client with namespace scopes.
* Loopback only.

## Evaluate

```
uv run memfab eval run            # all suites, report in <workspace>/eval/results/<stamp>/report.md
uv run memfab eval run QA ABS     # selected suites; LAT takes --scale 100000 for the gate
uv run memfab eval bakeoff hash <model-folder-name>   # embedder comparison
uv run memfab sleep status|run|runs|revert <run_id>      # nightly consolidation (runs by itself in the night window)
uv run memfab sim advance --days 30 --jobs tiers          # fast-forward the clock to test decay / tiering
uv run memfab rebuild --from-raw --dest <new-workspace>   # rebuild every derived table from the raw JSONL
```

The suites run the real write and read paths against generated gold. EXT (Observer quality) and the judged half of CR
need a model and are skipped until one is installed.

## Test

```
uv run pytest -m "not slow"
uv run pytest -m slow    # kill-durability and latency gates
```
