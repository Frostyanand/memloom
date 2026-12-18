"""Artifact / command / open-error ledgers driven by tool events (plan 11.2-11.4). Runs in the writer txn."""
from __future__ import annotations

import sqlite3

from memfab import ids
from memfab.ingest import secrets
from memfab.ingest.filters import parse_exit_code
from memfab.ledgers import extractors as ex


def _scope_where(task_id, stream_id):
    return ("task_id=?", task_id) if task_id else ("stream_id=?", stream_id)


def record_tool_call(conn: sqlite3.Connection, *, stream_id: str, task_id: str | None, event_id: str, ts: str,
                     meta: dict, content: str) -> None:
    tool = meta.get("tool_name")
    args = meta.get("args") if isinstance(meta.get("args"), dict) else None
    record_artifacts(conn, stream_id=stream_id, task_id=task_id, event_id=event_id, ts=ts, tool=tool, args=args,
                     meta=meta, content=content)
    if tool and tool.lower() in ex.SHELL_TOOLS:
        cmd = ex.command_of(tool, args, content, meta)
        if cmd:
            insert_command(conn, stream_id=stream_id, task_id=task_id, event_id=event_id, ts=ts, command=cmd,
                           exit_code=None, duration_ms=meta.get("duration_ms"))


def record_artifacts(conn, *, stream_id, task_id, event_id, ts, tool, args, meta, content) -> None:
    for path, action, rename_to in ex.extract_artifacts(tool, args, meta, content):
        if action == "created?":
            col, val = _scope_where(task_id, stream_id)
            # existence = latest event touching this path: deleted / renamed-away => gone; renamed-to => exists
            last = conn.execute(f"SELECT path, action FROM artifact WHERE {col} AND (path=? OR rename_to=?) "
                                "ORDER BY ts DESC, rowid DESC LIMIT 1", (val, path, path)).fetchone()
            exists = last is not None and not (last["path"] == path and last["action"] in ("deleted", "renamed"))
            action = "modified" if exists else "created"
        conn.execute("INSERT INTO artifact(artifact_id, task_id, stream_id, path, action, rename_to, git_head, "
                     "event_id, ts) VALUES (?,?,?,?,?,?,?,?,?)",
                     (ids.new_id("ar"), task_id, stream_id, path, action, rename_to, meta.get("git_head"), event_id, ts))


def insert_command(conn, *, stream_id, task_id, event_id, ts, command, exit_code, duration_ms=None) -> str:
    command, _ = secrets.redact(command)
    sig = ex.cmd_sig(command)
    cid = ids.new_id("cmd")
    conn.execute("INSERT INTO command_run(cmd_id, task_id, stream_id, command, cmd_sig, exit_code, is_test, "
                 "duration_ms, event_id, ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (cid, task_id, stream_id, command, sig, exit_code, int(ex.is_test_cmd(command)),
                  duration_ms if isinstance(duration_ms, int) else None, event_id, ts))
    return cid


def record_tool_result(conn: sqlite3.Connection, *, stream_id: str, task_id: str | None, event_id: str, ts: str,
                       meta: dict, content: str) -> None:
    tool = meta.get("tool_name")
    if not tool and meta.get("tool_call_id"):
        r = conn.execute("SELECT tool_name FROM event_index WHERE stream_id=? AND tool_call_id=? AND role='tool_call'",
                         (stream_id, meta["tool_call_id"])).fetchone()
        tool = r["tool_name"] if r else None
    exit_code = parse_exit_code(content or "", meta)
    cmd = ex.command_of(tool, meta.get("args") if isinstance(meta.get("args"), dict) else None, None, meta)
    is_shell = bool(tool) and tool.lower() in ex.SHELL_TOOLS
    if not (is_shell or cmd):
        return
    pending = conn.execute("SELECT * FROM command_run WHERE stream_id=? AND exit_code IS NULL ORDER BY rowid DESC "
                           "LIMIT 1", (stream_id,)).fetchone()
    if pending is not None and exit_code is not None:
        conn.execute("UPDATE command_run SET exit_code=?, duration_ms=COALESCE(?, duration_ms) WHERE cmd_id=?",
                     (exit_code, meta.get("duration_ms") if isinstance(meta.get("duration_ms"), int) else None,
                      pending["cmd_id"]))
        command, sig, is_test = pending["command"], pending["cmd_sig"], bool(pending["is_test"])
    elif pending is None and cmd:
        insert_command(conn, stream_id=stream_id, task_id=task_id, event_id=event_id, ts=ts, command=cmd,
                       exit_code=exit_code, duration_ms=meta.get("duration_ms"))
        command, _ = secrets.redact(cmd)
        sig, is_test = ex.cmd_sig(command), ex.is_test_cmd(command)
    else:
        return
    if exit_code is None:
        # no exit code: only a strong error pattern opens an error
        if ex.has_strong_error(content or ""):
            open_error(conn, stream_id, task_id, content, sig, event_id, ts, exit_code=None)
        return
    if exit_code != 0:
        open_error(conn, stream_id, task_id, content, sig, event_id, ts, exit_code=exit_code)
    else:
        resolve_errors(conn, stream_id, task_id, sig, is_test, event_id, ts)


def open_error(conn, stream_id, task_id, content, cmd_sig, event_id, ts, *, exit_code) -> None:
    line = ex.first_error_line(content or "") or f"exit {exit_code}: {cmd_sig}"
    signature = ex.error_signature(line)
    col, val = _scope_where(task_id, stream_id)
    dup = conn.execute(f"SELECT 1 FROM open_error WHERE {col} AND signature=? AND status IN ('open','resolved_claimed')",
                       (val, signature)).fetchone()
    if dup:
        return
    conn.execute("INSERT INTO open_error(error_id, task_id, stream_id, signature, first_line, cmd_sig, status, "
                 "opened_event_id, opened_at) VALUES (?,?,?,?,?,?, 'open', ?, ?)",
                 (ids.new_id("err"), task_id, stream_id, signature, secrets.redact(line)[0][:300], cmd_sig, event_id, ts))


def resolve_errors(conn, stream_id, task_id, sig: str, is_test: bool, event_id: str, ts: str) -> None:
    col, val = _scope_where(task_id, stream_id)
    rows = conn.execute(f"SELECT error_id, cmd_sig FROM open_error WHERE {col} AND status IN ('open','resolved_claimed')",
                        (val,)).fetchall()
    sig_tokens = set(sig.split())
    for r in rows:
        es = r["cmd_sig"] or ""
        match = es == sig
        if not match and is_test and es:
            et = set(es.split())
            match = ex.is_test_cmd(es) and et <= sig_tokens
        if match:
            conn.execute("UPDATE open_error SET status='resolved', resolved_event_id=?, resolved_at=? WHERE error_id=?",
                         (event_id, ts, r["error_id"]))


def claim_resolved(conn, task_id: str | None, stream_id: str, signature_hint: str) -> int:
    """Observer says an error is fixed but nothing verified it: mark resolved_claimed (plan 11.4)."""
    col, val = _scope_where(task_id, stream_id)
    cur = conn.execute(f"UPDATE open_error SET status='resolved_claimed' WHERE {col} AND status='open' "
                       "AND (signature LIKE ? OR first_line LIKE ?)", (val, f"%{signature_hint}%", f"%{signature_hint}%"))
    return cur.rowcount
