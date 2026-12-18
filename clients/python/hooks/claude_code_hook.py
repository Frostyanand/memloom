#!/usr/bin/env python3
"""Claude Code hook -> memory-fabric bridge (plan 20.2 step 4). Stdlib only. Never blocks, never fails the session.

Register for SessionStart, UserPromptSubmit, PostToolUse, Stop, PreCompact, SessionEnd (see settings.example.json):
    python claude_code_hook.py            # reads the hook JSON from stdin

Environment: MEMFAB_CLIENT (default Portable_Agentic-dev-kit), MEMFAB_URL, MEMFAB_TOKEN or workspace token file,
MEMFAB_TASK_ID (resume a specific task), MEMFAB_NAMESPACE (default dev/<project slug from cwd>).
Writes <cwd>/MEMORY_CONTEXT.md on SessionStart and prints it as additional context.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from memfab_client import MemFabClient, MemFabError, find_workspace  # noqa: E402

CANON = {"bash": "shell", "powershell": "shell", "edit": "edit", "multiedit": "edit", "write": "write",
         "read": "read", "notebookedit": "edit", "glob": "glob", "grep": "grep", "webfetch": "web_fetch",
         "websearch": "web_search"}
MAX_CONTENT = 60_000


def slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:40] or "project"


def state_file(ws: Path | None, session_id: str) -> Path | None:
    if ws is None:
        return None
    d = ws / "hooks_state"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{re.sub(r'[^A-Za-z0-9_-]', '_', session_id)[:80]}.json"


def load_state(p: Path | None) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p and p.is_file() else {}
    except (OSError, ValueError):
        return {}


def save_state(p: Path | None, st: dict) -> None:
    if p:
        try:
            p.write_text(json.dumps(st), encoding="utf-8")
        except OSError:
            pass


def last_assistant_text(transcript_path: str | None) -> str:
    """Best effort: the last assistant text block in the Claude Code transcript (JSONL)."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return ""
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 200_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        msg = obj.get("message") if isinstance(obj, dict) else None
        if obj.get("type") == "assistant" and isinstance(msg, dict):
            parts = msg.get("content")
            if isinstance(parts, list):
                txt = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text").strip()
                if txt:
                    return txt
            elif isinstance(parts, str) and parts.strip():
                return parts.strip()
    return ""


def tool_text(resp) -> tuple[str, int | None]:
    if isinstance(resp, str):
        return resp, None
    if isinstance(resp, dict):
        out = "\n".join(str(resp.get(k)) for k in ("stdout", "stderr", "output", "content", "text") if resp.get(k))
        code = resp.get("exit_code", resp.get("exitCode"))
        if code is None and resp.get("interrupted"):
            code = 130
        return out or json.dumps(resp)[:MAX_CONTENT], code if isinstance(code, int) else None
    return (json.dumps(resp) if resp is not None else ""), None


def paths_of(tool_input) -> list[str]:
    if not isinstance(tool_input, dict):
        return []
    out = []
    for k in ("file_path", "path", "notebook_path"):
        v = tool_input.get(k)
        if isinstance(v, str) and v:
            out.append(v)
    return out


def handle(ev: dict, mf: MemFabClient, ws: Path | None, env=os.environ) -> str | None:
    """Process one hook event. Returns text for stdout (additional context) or None."""
    name = ev.get("hook_event_name") or ""
    sid = ev.get("session_id") or "unknown"
    cwd = ev.get("cwd") or os.getcwd()
    sf = state_file(ws, sid)
    st = load_state(sf)
    project = slug(Path(cwd).name)
    ns = env.get("MEMFAB_NAMESPACE") or f"dev/{project}"
    task_id = env.get("MEMFAB_TASK_ID") or st.get("task_id")

    def ensure_stream(title: str | None = None) -> str:
        if st.get("stream_id"):
            return st["stream_id"]
        kw = {"external_ref": sid, "title": title or f"Claude Code session {sid[:8]}"}
        if task_id:
            kw["task_id"] = task_id
        stream = mf.open_stream(ns, "coding_session", **kw)
        st["stream_id"] = stream
        st["namespace"] = ns
        save_state(sf, st)
        return stream

    if name == "SessionStart":
        resume = task_id
        if not resume:                                  # resume the project's most recent in-progress task
            try:
                tasks = [t for t in mf.list_tasks(ns, "in_progress")]
                tasks.sort(key=lambda t: t.get("updated_at", ""), reverse=True)
                resume = tasks[0]["task_id"] if tasks else None
            except MemFabError:
                resume = None
        if resume:
            st["task_id"] = task_id = resume
        stream = ensure_stream()
        text = None
        if resume:
            try:
                text = mf.context("resume_task", task_id=resume, stream_id=stream)["packet_text"]
            except MemFabError:
                text = None
        save_state(sf, st)
        if text:
            header = ("# MEMORY_CONTEXT (auto-generated by memory-fabric; read first)\n"
                      "Use mem_recall / mem_expand for past details. Call mem_checkpoint before long operations.\n\n")
            try:
                Path(cwd, "MEMORY_CONTEXT.md").write_text(header + text + "\n", encoding="utf-8")
            except OSError:
                pass
            return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": header + text}})
        return None

    if name == "UserPromptSubmit":
        prompt = ev.get("prompt") or ""
        if not task_id and prompt.strip():
            title = prompt.strip().splitlines()[0][:80]
            task_id = "tk_" + hashlib.sha1(sid.encode()).hexdigest()[:12].upper()
            try:
                mf.create_task(ns, title, task_id=task_id, intent=title[:200])
                st["task_id"] = task_id
            except MemFabError:
                task_id = None
        if st.get("stream_id") and task_id and not st.get("stream_task"):
            try:                                          # bind the stream to the task created after SessionStart
                mf.open_stream(ns, "coding_session", external_ref=sid, task_id=task_id)
            except MemFabError:
                pass
            st["stream_task"] = task_id
        stream = ensure_stream()
        save_state(sf, st)
        if prompt.strip():
            mf.log(stream, "user", prompt, kind="message")
            mf.flush(2.0)
        return None

    if name == "PostToolUse":
        stream = ensure_stream()
        tool = ev.get("tool_name") or "tool"
        tin = ev.get("tool_input") or {}
        text, code = tool_text(ev.get("tool_response"))
        canon = CANON.get(tool.lower(), tool)
        cid = f"{sid[:8]}-{abs(hash(json.dumps(tin, sort_keys=True, default=str))) % 10**8}"
        meta = {"tool_name": canon, "args": tin if isinstance(tin, dict) else {"input": str(tin)},
                "tool_call_id": cid, "paths": paths_of(tin)}
        mf.log(stream, "tool_call", "", kind="tool_call", meta=meta)
        rmeta = {"tool_name": canon, "tool_call_id": cid}
        if code is not None:
            rmeta["exit_code"] = code
        mf.log(stream, "tool_result", text[:MAX_CONTENT], kind="tool_result", meta=rmeta)
        mf.flush(2.0)
        return None

    if name == "Stop":
        stream = st.get("stream_id")
        if stream and not ev.get("stop_hook_active"):
            txt = last_assistant_text(ev.get("transcript_path"))
            if txt:
                mf.log(stream, "assistant", txt[:MAX_CONTENT], kind="message")
                mf.flush(2.0)
        return None

    if name == "PreCompact":
        if task_id and st.get("stream_id"):
            try:
                mf.checkpoint(task_id, stream_id=st["stream_id"], note=f"pre-compact ({ev.get('trigger', '?')})")
            except MemFabError:
                pass
        return None

    if name == "SessionEnd":
        if st.get("stream_id"):
            try:
                mf.close_stream(st["stream_id"])
            except MemFabError:
                pass
        if sf and sf.exists():
            try:
                sf.unlink()
            except OSError:
                pass
        return None
    return None


def main() -> int:
    try:
        raw = sys.stdin.read()
        ev = json.loads(raw) if raw.strip() else {}
        client = os.environ.get("MEMFAB_CLIENT", "Portable_Agentic-dev-kit")
        ws = find_workspace(Path(ev.get("cwd") or os.getcwd()))
        mf = MemFabClient(client, workspace=ws)
        out = handle(ev, mf, ws)
        mf.flush(2.0)
        if out:
            sys.stdout.write(out)
    except Exception as e:  # noqa: BLE001 - a hook must never break the agent session
        sys.stderr.write(f"memfab hook: {type(e).__name__}: {e}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
