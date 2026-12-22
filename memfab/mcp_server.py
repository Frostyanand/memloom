"""Stdio MCP server: typed tools mapped 1:1 to HTTP calls with the client's token (plan 19.3).

Run: MCP_SERVER.bat --client <client_id>   (or MEMFAB_CLIENT env). No free SQL, no file paths.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP


def _workspace() -> Path | None:
    from memfab import paths as pathsmod

    ws = os.environ.get("MEMFAB_WORKSPACE")
    return Path(ws) if ws else pathsmod.resolve().workspace


class Backend:
    def __init__(self, client_id: str):
        self.client_id = client_id
        self.base = (os.environ.get("MEMFAB_URL") or "http://127.0.0.1:11442").rstrip("/")
        token = os.environ.get("MEMFAB_TOKEN")
        if not token:
            f = _workspace() / "clients" / f"{client_id}.token"
            token = f.read_text(encoding="utf-8").strip() if f.is_file() else ""
        self.http = httpx.Client(base_url=self.base, headers={"Authorization": f"Bearer {token}"}, timeout=8.0)

    def call(self, method: str, path: str, json=None, params=None) -> dict:
        try:
            r = self.http.request(method, path, json=json, params={k: v for k, v in (params or {}).items() if v is not None})
        except httpx.HTTPError as e:
            return {"error": {"code": "unreachable", "message": f"memory-fabric not reachable at {self.base}: {e}"}}
        try:
            return r.json()
        except ValueError:
            return {"error": {"code": "bad_response", "message": r.text[:300]}}


def build_server(client_id: str) -> FastMCP:
    be = Backend(client_id)
    mcp = FastMCP(f"memory-fabric ({client_id})")

    @mcp.tool()
    def mem_open_stream(namespace: str, kind: str, task_id: str | None = None, title: str | None = None,
                        external_ref: str | None = None) -> dict:
        """Open a memory stream for a session/job/run. Call once at the start of work. namespace is topic-based
        (dev/<project>, ops/<routine>, agent/<module>); kind is coding_session|cli_job|routine_run|browser_task|
        chat|voice|master|meeting|generic. Returns {stream_id}. Idempotent on external_ref."""
        return be.call("POST", "/v1/streams", {k: v for k, v in dict(namespace=namespace, kind=kind, task_id=task_id,
                                                                      title=title, external_ref=external_ref).items() if v is not None})

    @mcp.tool()
    def mem_log_event(stream_id: str, role: str, content: str, kind: str = "message", meta: dict | None = None,
                      idem_key: str | None = None) -> dict:
        """Log one event (user/assistant message, tool_call, tool_result, status) to a stream. For tool events set
        meta.tool_name, meta.args, meta.exit_code, meta.paths so files/commands/errors are tracked exactly."""
        ev = {"stream_id": stream_id, "role": role, "kind": kind, "content": content}
        if meta:
            ev["meta"] = meta
        if idem_key:
            ev["idem_key"] = idem_key
        return be.call("POST", "/v1/events", ev)

    @mcp.tool()
    def mem_close_stream(stream_id: str, status: str = "closed") -> dict:
        """Close a stream (closed|abandoned) when the session/job ends."""
        return be.call("POST", f"/v1/streams/{stream_id}/close", {"status": status})

    @mcp.tool()
    def mem_get_context(intent: str, task_id: str | None = None, routine_id: str | None = None,
                        budget: int | None = None) -> dict:
        """Call at session start and after any context reset/compaction to recover task state, plan, open errors and
        files touched. intent: resume_task (needs task_id) | routine_start (needs routine_id) | master_brief."""
        return be.call("POST", "/v1/context", {k: v for k, v in dict(intent=intent, task_id=task_id, routine_id=routine_id,
                                                                      budget=budget).items() if v is not None})

    @mcp.tool()
    def mem_recall(query: str, budget: int | None = None, include_cold: bool = False,
                   types: list[str] | None = None, historical: bool | None = None) -> dict:
        """Ask memory a question ("what did we decide about X?", "why did we pick Y?", "what failed last time?").
        Returns a compact packet of relevant memories (decisions, failures, procedures, facts) with ids you can pass
        to mem_expand. An empty packet means nothing relevant is stored: do not guess. Set historical=true to also
        see superseded values ("what did we use before?")."""
        return be.call("POST", "/v1/recall", {k: v for k, v in dict(query=query, budget=budget, include_cold=include_cold,
                                                                     types=types, historical=historical).items() if v is not None})

    @mcp.tool()
    def mem_remember(namespace: str, subtype: str, text: str, verbatim: str | None = None, importance: float = 0.8,
                     tags: list[str] | None = None, origin: str | None = None) -> dict:
        """Store a fact/decision/preference explicitly. Valid namespaces: life (user facts, location, bio),
        user/prefs (preferences), master (assistant/session facts), dev/<project>, ops/<routine>, agent/<module>,
        buddy (vault-only). Valid subtypes: decision|constraint|preference|user_priority|system_fact|world_fact|
        user_fact|lesson|procedure|goal|commitment. text must stand alone (8-400 chars). Set origin="user" ONLY
        when the user themselves asked you to remember it (stored as S0)."""
        body = dict(namespace=namespace, subtype=subtype, text=text, verbatim=verbatim, importance=importance,
                    tags=tags, origin=origin)
        return be.call("POST", "/v1/memories", {k: v for k, v in body.items() if v is not None})

    @mcp.tool()
    def mem_correct(id: str, new_text: str, reason: str | None = None) -> dict:
        """Correct a stored memory: the old statement is superseded and its wrong value can never be re-learned."""
        return be.call("POST", f"/v1/memories/{id}/correct", {k: v for k, v in dict(new_text=new_text, reason=reason).items() if v is not None})

    @mcp.tool()
    def mem_feedback(used: list[str] | None = None, mentioned: list[str] | None = None, intent: str = "recall",
                     session_id: str | None = None) -> dict:
        """Report which recalled memory ids you actually used (improves ranking over time). Companion chats pass session_id."""
        body = {"used": used or [], "mentioned": mentioned or [], "intent": intent}
        if session_id:
            body["session_id"] = session_id
        return be.call("POST", "/v1/feedback", body)

    @mcp.tool()
    def mem_buddy_turn_context(text: str, session_id: str | None = None, budget: int | None = None) -> dict:
        """Companion only. Memory for the next buddy reply: the user card, at most ONE memory the buddy may bring up, memories to use
        silently (tone only), open threads and guidance. Honour the usage labels: never recite SILENT items."""
        return be.call("POST", "/v1/buddy/turn-context", {k: v for k, v in dict(text=text, session_id=session_id, budget=budget).items() if v is not None})

    @mcp.tool()
    def mem_buddy_prefetch(partial_text: str, session_id: str | None = None) -> dict:
        """Companion only. Warm the memory lookup while the user is still talking (speech or typing); the final turn-context call reuses it."""
        return be.call("POST", "/v1/buddy/prefetch", {k: v for k, v in dict(partial_text=partial_text, session_id=session_id).items() if v is not None})

    @mcp.tool()
    def mem_expand(id: str, depth: str = "item") -> dict:
        """Expand an id from a packet (m:XXXXXXXX memory item or ev:XXXXXXXX raw event). depth=item (default) |
        versions (what it replaced / was replaced by) | raw (the original evidence content)."""
        return be.call("GET", f"/v1/memories/{id}", params={"depth": depth})

    @mcp.tool()
    def mem_task_get(task_id: str) -> dict:
        """Get a task's ledger: plan, current step, todos, blockers, open errors, files touched."""
        return be.call("GET", f"/v1/tasks/{task_id}")

    @mcp.tool()
    def mem_task_list(namespace: str | None = None, status: str | None = None) -> dict:
        """List tasks you can read, optionally by namespace/status."""
        return be.call("GET", "/v1/tasks", params={"namespace": namespace, "status": status})

    @mcp.tool()
    def mem_task_update(task_id: str, ops: list[dict]) -> dict:
        """Apply task ops: set_task_status, set_current_step, add_plan_step, complete_plan_step, drop_plan_step,
        add_todo, complete_todo, add_blocker, resolve_blocker, add_next_step, add_user_priority, set_intent."""
        return be.call("PATCH", f"/v1/tasks/{task_id}", {"ops": ops})

    @mcp.tool()
    def mem_checkpoint(task_id: str, stream_id: str | None = None, note: str | None = None,
                       next_step: str | None = None) -> dict:
        """Call before long operations or at milestones: snapshots the ledger and returns the resume packet."""
        return be.call("POST", f"/v1/tasks/{task_id}/checkpoint", {k: v for k, v in dict(stream_id=stream_id, note=note,
                                                                                           next_step=next_step).items() if v is not None})

    @mcp.tool()
    def mem_handoff(task_id: str, to_module: str, note: str | None = None) -> dict:
        """Hand a task to another module: builds a resume packet it can fetch with GET /v1/handoffs/{id}."""
        return be.call("POST", f"/v1/tasks/{task_id}/handoff", {"to_module": to_module, "from_module": client_id,
                                                                **({"note": note} if note else {})})

    @mcp.tool()
    def mem_routine_create(routine_id: str, title: str | None = None, schedule: str | None = None,
                           global_instructions: str | None = None) -> dict:
        """Register a routine once (routine_id is a lowercase slug). Idempotent: calling again updates the given fields."""
        body = dict(routine_id=routine_id, title=title, schedule=schedule, global_instructions=global_instructions)
        return be.call("POST", "/v1/routines", {k: v for k, v in body.items() if v is not None})

    @mcp.tool()
    def mem_routine_start(routine_id: str) -> dict:
        """Start a routine run: returns {stream_id, packet} with instructions, cursor, carry-over and last run."""
        return be.call("POST", f"/v1/routines/{routine_id}/runs", {})

    @mcp.tool()
    def mem_routine_finish(routine_id: str, stream_id: str, status: str = "ok", cursor: dict | None = None,
                           carry_over: list | None = None, summary: str | None = None) -> dict:
        """Finish a routine run. cursor (opaque JSON) and carry_over are stored exactly and returned next run."""
        return be.call("POST", f"/v1/routines/{routine_id}/runs/{stream_id}/finish",
                       {"status": status, "cursor": cursor or {}, "carry_over": carry_over or [],
                        **({"summary": summary} if summary else {})})

    @mcp.tool()
    def mem_status() -> dict:
        """Memory-fabric health: ok, version, backlog, worker and gear availability."""
        return be.call("GET", "/health")

    return mcp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="memfab-mcp")
    ap.add_argument("--client", default=os.environ.get("MEMFAB_CLIENT"))
    args = ap.parse_args(argv)
    if not args.client:
        print("error: --client <client_id> or MEMFAB_CLIENT is required", file=sys.stderr)
        return 2
    build_server(args.client).run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
