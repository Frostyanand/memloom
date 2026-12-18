"""Routine ledger: instructions, cursor, carry-over (plan 11.6). Cursor is written only by finish_run."""
from __future__ import annotations

import json
import re
import sqlite3

from memfab import timeutil
from memfab.errors import conflict, invalid, not_found

_SLUG = re.compile(r"^[a-z0-9][a-z0-9\-]*$")


def routine_namespace(routine_id: str) -> str:
    return f"ops/{routine_id}"


def create_routine(conn: sqlite3.Connection, routine_id: str, title: str, schedule: str | None,
                   global_instructions: str | None) -> dict:
    if not _SLUG.match(routine_id):
        raise invalid("routine_id must match [a-z0-9-]+")
    now = timeutil.now_iso()
    row = conn.execute("SELECT * FROM routine WHERE routine_id=?", (routine_id,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO routine(routine_id, namespace, title, schedule, global_instructions, created_at, "
                     "updated_at) VALUES (?,?,?,?,?,?,?)",
                     (routine_id, routine_namespace(routine_id), title or routine_id, schedule, global_instructions,
                      now, now))
    else:
        conn.execute("UPDATE routine SET title=COALESCE(?, title), schedule=COALESCE(?, schedule), "
                     "global_instructions=COALESCE(?, global_instructions), updated_at=? WHERE routine_id=?",
                     (title, schedule, global_instructions, now, routine_id))
    return get_routine(conn, routine_id)


def get_routine(conn, routine_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM routine WHERE routine_id=?", (routine_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["cursor"] = json.loads(d.pop("cursor_json") or "{}")
    d["carry_over"] = json.loads(d.pop("carry_over_json") or "[]")
    return d


def finish_run(conn: sqlite3.Connection, routine_id: str, stream_id: str, status: str, cursor: dict,
               carry_over: list) -> None:
    if status not in ("ok", "partial", "failed"):
        raise invalid("status must be ok|partial|failed")
    r = conn.execute("SELECT * FROM routine WHERE routine_id=?", (routine_id,)).fetchone()
    if r is None:
        raise not_found("routine", routine_id=routine_id)
    st = conn.execute("SELECT status, routine_id FROM stream WHERE stream_id=?", (stream_id,)).fetchone()
    if st is None or st["routine_id"] != routine_id:
        raise not_found("run stream", stream_id=stream_id)
    now = timeutil.now_iso()
    since_by_text = {c.get("text"): c.get("since") for c in json.loads(r["carry_over_json"] or "[]")}
    items = []
    for c in carry_over or []:
        text = c.get("text") if isinstance(c, dict) else str(c)
        if text:
            items.append({"text": text, "since": (c.get("since") if isinstance(c, dict) else None)
                          or since_by_text.get(text) or now[:10]})
    conn.execute("UPDATE routine SET cursor_json=?, carry_over_json=?, last_run_stream_id=?, last_run_at=?, "
                 "last_status=?, run_count=run_count+1, updated_at=? WHERE routine_id=?",
                 (json.dumps(cursor or {}, ensure_ascii=False), json.dumps(items, ensure_ascii=False), stream_id, now,
                  status, now, routine_id))
