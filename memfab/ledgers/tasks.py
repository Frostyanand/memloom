"""Task ledger: plan, items, ops, handoff (plan 11.1, 11.5). Pure functions over a writer connection."""
from __future__ import annotations

import json
import sqlite3

from memfab import ids, timeutil
from memfab.errors import conflict, invalid, not_found

TASK_STATUSES = ("planned", "in_progress", "blocked", "done", "abandoned")
OPS = {"set_task_status", "set_current_step", "add_plan_step", "complete_plan_step", "drop_plan_step", "add_todo",
       "complete_todo", "add_blocker", "resolve_blocker", "add_next_step", "add_user_priority", "set_intent"}
_KIND_OF_ADD = {"add_todo": "todo", "add_blocker": "blocker", "add_next_step": "next_step",
                "add_user_priority": "user_priority"}


def create_task(conn: sqlite3.Connection, *, task_id: str | None, namespace: str, title: str, intent: str | None = None,
                plan: list[str] | None = None, project_id: str | None = None, owner_module: str | None = None,
                status: str = "in_progress", parent_id: str | None = None) -> str:
    task_id = task_id or ids.new_id("tk")
    if conn.execute("SELECT 1 FROM task WHERE task_id=?", (task_id,)).fetchone():
        return task_id
    now = timeutil.now_iso()
    steps = [{"step_id": f"s{i + 1}", "title": t, "status": "todo"} for i, t in enumerate(plan or [])]
    current = steps[0]["step_id"] if steps else None
    if current:
        steps[0]["status"] = "doing"
    conn.execute("INSERT INTO task(task_id, namespace, project_id, parent_id, title, intent, status, plan_json, "
                 "current_step, owner_module, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (task_id, namespace, project_id, parent_id, title or task_id, intent, status, json.dumps(steps),
                  current, owner_module, now, now))
    return task_id


def _log(conn, task_id, op, payload, actor, trust, event_id, run_id):
    conn.execute("INSERT INTO task_op_log(op_id, task_id, op, payload_json, actor, trust, event_id, run_id, "
                 "applied_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (ids.new_id("ti"), task_id, op, json.dumps(payload, ensure_ascii=False), actor, trust, event_id,
                  run_id, timeutil.now_iso()))


def _plan(row) -> list[dict]:
    return json.loads(row["plan_json"] or "[]")


def _next_step_id(steps: list[dict]) -> str:
    n = 0
    for s in steps:
        if s["step_id"].startswith("s") and s["step_id"][1:].isdigit():
            n = max(n, int(s["step_id"][1:]))
    return f"s{n + 1}"


def _find_item(conn, task_id, kind, item_id, text):
    if item_id:
        r = conn.execute("SELECT * FROM task_item WHERE task_id=? AND item_id=?", (task_id, item_id)).fetchone()
        if r:
            return r
    if text:
        return conn.execute("SELECT * FROM task_item WHERE task_id=? AND kind=? AND status='open' AND text=? "
                            "ORDER BY created_at LIMIT 1", (task_id, kind, text.strip())).fetchone()
    return None


def apply_op(conn: sqlite3.Connection, task_id: str, op: dict, *, actor: str, trust: str,
             event_id: str | None = None, run_id: str | None = None) -> dict:
    name = op.get("op")
    if name not in OPS:
        raise invalid(f"unknown task op {name!r}")
    row = conn.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise not_found("task", task_id=task_id)
    now = timeutil.now_iso()
    text = (op.get("text") or "").strip()
    result: dict = {"op": name}
    if name == "set_task_status":
        st = op.get("status")
        if st not in TASK_STATUSES:
            raise invalid(f"invalid task status {st!r}")
        closed = now if st in ("done", "abandoned") else None
        conn.execute("UPDATE task SET status=?, closed_at=?, updated_at=? WHERE task_id=?", (st, closed, now, task_id))
    elif name == "set_intent":
        conn.execute("UPDATE task SET intent=?, updated_at=? WHERE task_id=?", (text, now, task_id))
    elif name in ("set_current_step", "add_plan_step", "complete_plan_step", "drop_plan_step"):
        steps = _plan(row)
        current = row["current_step"]
        if name == "add_plan_step":
            if not text:
                raise invalid("add_plan_step needs text")
            sid = op.get("step_id") or _next_step_id(steps)
            if any(s["step_id"] == sid for s in steps):
                raise conflict(f"step {sid} exists")
            steps.append({"step_id": sid, "title": text, "status": "todo"})
            if current is None:
                current = sid
                steps[-1]["status"] = "doing"
            result["step_id"] = sid
        else:
            sid = op.get("step_id")
            step = next((s for s in steps if s["step_id"] == sid), None)
            if step is None:
                raise not_found("plan step", step_id=sid)
            if name == "set_current_step":
                for s in steps:
                    if s["status"] == "doing":
                        s["status"] = "todo"
                step["status"] = "doing"
                current = sid
            elif name == "complete_plan_step":
                step["status"] = "done"
                if current == sid:
                    nxt = next((s for s in steps if s["status"] == "todo"), None)
                    current = nxt["step_id"] if nxt else None
                    if nxt:
                        nxt["status"] = "doing"
            else:
                step["status"] = "dropped"
                if current == sid:
                    nxt = next((s for s in steps if s["status"] == "todo"), None)
                    current = nxt["step_id"] if nxt else None
                    if nxt:
                        nxt["status"] = "doing"
        conn.execute("UPDATE task SET plan_json=?, current_step=?, updated_at=? WHERE task_id=?",
                     (json.dumps(steps), current, now, task_id))
    elif name in _KIND_OF_ADD:
        if not text:
            raise invalid(f"{name} needs text")
        kind = _KIND_OF_ADD[name]
        dup = conn.execute("SELECT item_id FROM task_item WHERE task_id=? AND kind=? AND status='open' AND text=?",
                           (task_id, kind, text)).fetchone()
        if dup:
            result["item_id"] = dup["item_id"]
            result["duplicate"] = True
        else:
            iid = ids.new_id("ti")
            conn.execute("INSERT INTO task_item(item_id, task_id, kind, text, status, source_event_id, trust, "
                         "created_at, updated_at) VALUES (?,?,?,?, 'open', ?,?,?,?)",
                         (iid, task_id, kind, text, event_id, trust, now, now))
            result["item_id"] = iid
        conn.execute("UPDATE task SET updated_at=? WHERE task_id=?", (now, task_id))
    elif name in ("complete_todo", "resolve_blocker"):
        kind = "todo" if name == "complete_todo" else "blocker"
        it = _find_item(conn, task_id, kind, op.get("item_id") or op.get("step_id"), text)
        if it is None:
            raise not_found(kind, text=text)
        conn.execute("UPDATE task_item SET status='done', updated_at=? WHERE item_id=?", (now, it["item_id"]))
        result["item_id"] = it["item_id"]
        conn.execute("UPDATE task SET updated_at=? WHERE task_id=?", (now, task_id))
    _log(conn, task_id, name, {k: v for k, v in op.items() if k != "op"} | result, actor, trust, event_id, run_id)
    return result


def apply_ops(conn, task_id, ops, **kw) -> list[dict]:
    return [apply_op(conn, task_id, o, **kw) for o in ops]


def get_task(conn: sqlite3.Connection, task_id: str, *, artifacts: int = 15) -> dict | None:
    row = conn.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        return None
    t = {k: row[k] for k in row.keys() if k != "plan_json"}
    t["plan"] = _plan(row)
    t["items"] = [dict(r) for r in conn.execute(
        "SELECT item_id, kind, text, status, trust, created_at FROM task_item WHERE task_id=? ORDER BY created_at",
        (task_id,))]
    t["open_errors"] = [dict(r) for r in conn.execute(
        "SELECT error_id, signature, first_line, cmd_sig, status, opened_at, resolved_at FROM open_error "
        "WHERE task_id=? AND status IN ('open','resolved_claimed') ORDER BY opened_at", (task_id,))]
    t["files"] = last_artifacts(conn, task_id, artifacts)
    return t


def last_artifacts(conn, task_id: str, n: int = 15) -> list[dict]:
    """Last n distinct paths with their latest action."""
    rows = conn.execute("SELECT path, action, rename_to, git_head, ts FROM artifact WHERE task_id=? "
                        "ORDER BY ts DESC, rowid DESC", (task_id,)).fetchall()
    seen, out = set(), []
    for r in rows:
        if r["path"] in seen:
            continue
        seen.add(r["path"])
        out.append(dict(r))
        if len(out) >= n:
            break
    return out


def list_tasks(conn, namespaces: list[str] | None = None, status: str | None = None, limit: int = 200) -> list[dict]:
    q, p = "SELECT task_id, namespace, title, status, current_step, updated_at, owner_module FROM task", []
    cond = []
    if status:
        cond.append("status=?")
        p.append(status)
    if cond:
        q += " WHERE " + " AND ".join(cond)
    q += " ORDER BY updated_at DESC LIMIT ?"
    p.append(limit)
    rows = [dict(r) for r in conn.execute(q, p)]
    return rows


def create_handoff(conn, task_id: str, from_module: str, to_module: str, note: str | None, packet_text: str) -> str:
    hid = ids.new_id("ho")
    conn.execute("INSERT INTO handoff(handoff_id, task_id, from_module, to_module, note, packet_text, created_at) "
                 "VALUES (?,?,?,?,?,?,?)", (hid, task_id, from_module, to_module, note, packet_text, timeutil.now_iso()))
    return hid
