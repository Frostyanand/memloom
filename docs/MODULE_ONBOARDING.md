# Connecting a module to the Memory Fabric

Memory Fabric is a standalone service on `http://127.0.0.1:11442` (HTTP + SSE) with a stdio MCP bridge. Any module -
C#, Python, TypeScript, or an MCP-capable agent - connects with a token. **No changes to memory-fabric code are needed.**

## 1. Get a token (once)
```powershell
.\.venv\Scripts\python.exe -m memfab.cli client issue my-module --read "agent/my-module,user/prefs" --write "agent/my-module"
```
The token lands in `workspaces\memory-fabric\clients\my-module.token` (owner-only ACL). Default clients for the
existing modules (dev-kit, cli-bridge, audio-engine, master, scheduler, buddy, ui) are issued by `SETUP.bat`.
Scopes are namespace patterns (`dev/*`, `ops/morning`, `life!share`); a client can never read or write outside them.

## 2. Pick namespaces by topic, not by module
`dev/<project>` coding work, `ops/<routine>` automations, `agent/<module>` module-private state, `master`, `user/prefs`,
`life`, `buddy` (private vault, later phase). Modules working on the same project share `dev/<project>` and therefore
share its tasks, decisions and files.

## 3. The loop
1. `open_stream(namespace, kind, task_id?, external_ref?)`
2. `log` every meaningful event: `user`/`assistant` messages, `tool_call` + `tool_result` with `meta.tool_name`,
   `meta.args`, `meta.exit_code`, `meta.paths`, `meta.git_head`. Files, commands, exit codes and open errors are tracked
   **deterministically by code** from these fields - the more exact the meta, the better the resume packet.
3. `context(intent="resume_task", task_id=...)` at session start and after every context reset/compaction.
4. `checkpoint(task_id)` before long operations; `handoff(task_id, to_module)` to pass work to another module.
5. `recall(query)` for questions, `expand(id, depth="raw")` for detail. Never read memory-fabric files directly.
6. `close_stream`.

Routines: `routine_start(id)` returns instructions, last cursor, carry-over; `routine_finish(id, stream, status, cursor,
carry_over)` stores them exactly (the fabric never infers or edits a cursor).

## 4. Client libraries (same contract)
| Language | File | Notes |
|---|---|---|
| Python | `clients/python/memfab_client` | stdlib only; `log()` is non-blocking, batches 50 events / 100 ms, 3 retries, then spools |
| C# (.NET 4.x csc) | `clients/csharp/MemFabClient.cs` | single file, `System.Web.Extensions`; compiled and exercised in `tests/e2e/test_csharp_client.py` |
| MCP | `MCP_SERVER.bat --client <id>` | tools `mem_open_stream`, `mem_log_event`, `mem_get_context`, `mem_recall`, ... |

If the API is down, clients write the request to `workspaces\memory-fabric\spool\<client>-<pid>-<id>.jsonl`; the API
drains the spool on start and every 30 s. Idempotency keys (auto-generated) make re-sends safe.

## 5. Conformance
A new client library passes if it can: open a stream, log 100+ events (including tool calls), fetch a resume packet that
contains the files it touched, get `403` for a namespace outside its scope, and spool + drain while the API is down.
See `tests/e2e/test_clients.py` and `tests/e2e/test_csharp_client.py` for executable examples.
