# Jarvis Memory Fabric (`memory-fabric`)

A standalone memory service. Any module or agent connects over local HTTP (`127.0.0.1:11442`) or MCP (stdio) to log events and get back task/file/command/error state and token-budgeted context packets. It runs with or without the Jarvis Core.

Status: Phase 0 and Phase 1 of `docs/IMPLEMENTATION_PLAN.md` (lossless capture, deterministic ledgers, raw recall). Phases 2-7 are not built yet. See `docs/IMPLEMENTATION_LOG.md`.

## Run

```
SETUP.bat      # creates .venv with uv, migrates the DB, issues client tokens
START.bat      # starts the API
CHECK.bat      # doctor
STOP.bat       # graceful stop
MCP_SERVER.bat # stdio MCP server (14 mem_* tools)
RUN_TESTS.bat  # pytest
```

Inside the Jarvis fabric (a `core/` folder two levels up) it uses `core/toolchain/uv.exe` and `workspaces/memory-fabric`. Standalone it uses `./workspace` and `MEMFAB_UV`.

## Connect

* HTTP: `docs/API.md` (generated), bearer token per client from `workspace/keys/`.
* Python: `clients/python/memfab_client` (stdlib only, non-blocking `log`, spools while the API is down).
* C#: `clients/csharp/MemFabClient.cs` (single file, .NET 4 csc).
* MCP: `MCP_SERVER.bat`.
* Onboarding a module: `docs/MODULE_ONBOARDING.md`.

## Guarantees

* Append-only raw log (fsync) is the source of truth; the SQLite index can be rebuilt from it.
* Secrets are redacted before anything is written; tokens are per client with namespace scopes.
* Loopback only.

## Test

```
uv run pytest -m "not slow"
uv run pytest -m slow    # kill-durability and latency gates
```
