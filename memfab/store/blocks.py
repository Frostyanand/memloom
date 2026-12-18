"""Pinned blocks with version history (plan 8.2 `block`, 27.2)."""
from __future__ import annotations

import sqlite3

from memfab import ids, timeutil

INITIAL_BLOCKS = [
    ("global", "user_rules", True, 1500,
     "Never pollute the global environment. Prefer portable tools inside the fabric. "
     "Ask before destructive actions outside the workspace."),
    ("user/profile", "user_card", False, 2000, ""),
    ("buddy", "persona", True, 1500, ""),
    ("buddy", "relationship_state", False, 800, ""),
    ("buddy", "ongoing_threads", False, 1000, ""),
    ("buddy", "boundaries", True, 800, ""),
]


def get(conn: sqlite3.Connection, scope: str, label: str):
    return conn.execute("SELECT * FROM block WHERE scope=? AND label=?", (scope, label)).fetchone()


def upsert(conn: sqlite3.Connection, scope: str, label: str, text: str, *, char_limit: int = 2000,
           locked: bool = False, updated_by: str = "system", run_id: str | None = None) -> dict:
    """Create or update a block, keeping history. Text is truncated to char_limit."""
    text = text[:char_limit]
    now = timeutil.now_iso()
    row = get(conn, scope, label)
    if row is None:
        bid = ids.new_id("blk")
        conn.execute("INSERT INTO block(block_id, scope, label, text, char_limit, locked, version, updated_by, "
                     "updated_at) VALUES (?,?,?,?,?,?,1,?,?)",
                     (bid, scope, label, text, char_limit, int(locked), updated_by, now))
        conn.execute("INSERT INTO block_history(block_id, version, text, updated_by, updated_at, run_id) "
                     "VALUES (?,?,?,?,?,?)", (bid, 1, text, updated_by, now, run_id))
        return {"block_id": bid, "version": 1, "text": text}
    ver = row["version"] + 1
    conn.execute("UPDATE block SET text=?, char_limit=?, locked=?, version=?, updated_by=?, updated_at=? "
                 "WHERE block_id=?", (text, char_limit, int(locked), ver, updated_by, now, row["block_id"]))
    conn.execute("INSERT INTO block_history(block_id, version, text, updated_by, updated_at, run_id) "
                 "VALUES (?,?,?,?,?,?)", (row["block_id"], ver, text, updated_by, now, run_id))
    return {"block_id": row["block_id"], "version": ver, "text": text}


def append_text(conn: sqlite3.Connection, scope: str, label: str, extra: str, **kw) -> dict:
    row = get(conn, scope, label)
    cur = row["text"] if row else ""
    return upsert(conn, scope, label, (cur + "\n" + extra).strip(), **kw)


def seed_initial(conn: sqlite3.Connection) -> None:
    for scope, label, locked, limit, text in INITIAL_BLOCKS:
        if get(conn, scope, label) is None:
            upsert(conn, scope, label, text, char_limit=limit, locked=locked, updated_by="setup")
