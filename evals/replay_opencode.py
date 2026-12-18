"""Replay REAL OpenCode agent sessions (the dev-kit's `opencode.db`) into the memory fabric through its public ingest
path. Only the `session_*` tables are read (the database also holds account tables, which are never touched), and only
from a private copy of the files (WAL included) so a running OpenCode is never disturbed."""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from pathlib import Path


def load_sessions(db_path: Path) -> dict[str, list[dict]]:
    """-> {session_id: [event, ...]} in conversation order; events use the fabric's role/meta vocabulary."""
    tmp = Path(tempfile.mkdtemp(prefix="ocreplay_"))
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db_path) + suffix)
        if src.exists():
            shutil.copy2(src, tmp / ("opencode.db" + suffix))
    con = sqlite3.connect(f"file:{(tmp / 'opencode.db').as_posix()}?mode=ro", uri=True)
    try:
        msgs = con.execute("SELECT id, session_id, type, time_created, data FROM session_message ORDER BY time_created, seq").fetchall()
        parts: dict[str, list] = {}
        for mid, ordinal, typ, call_id, data in con.execute(
                "SELECT message_id, ordinal, type, call_id, data FROM session_part ORDER BY time_created, ordinal"):
            parts.setdefault(mid, []).append((ordinal, typ, call_id, json.loads(data)))
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)
    out: dict[str, list[dict]] = {}
    for mid, sid, typ, _t, data in msgs:
        d = json.loads(data)
        ev = out.setdefault(sid, [])
        if typ == "user" and d.get("text"):
            ev.append({"role": "user", "content": d["text"]})
        elif typ == "assistant":
            for _o, ptype, call_id, p in sorted(parts.get(mid, []), key=lambda x: x[0]):
                if ptype == "text" and (p.get("text") or "").strip():
                    ev.append({"role": "assistant", "kind": "message", "content": p["text"]})
                elif ptype == "tool":
                    st = p.get("state") or {}
                    name, cid = p.get("name", "tool"), p.get("id") or call_id or mid
                    ev.append({"role": "tool_call", "kind": "tool_call", "content": "",
                               "meta": {"tool_name": name, "tool_call_id": cid, "args": st.get("input") or {}}})
                    if st.get("status") == "error":
                        text = (st.get("error") or {}).get("message") or json.dumps(st.get("error"))[:2000]
                        meta = {"tool_name": name, "tool_call_id": cid, "exit_code": 1}
                    else:
                        text = "\n".join(c.get("text", "") for c in (st.get("content") or []) if isinstance(c, dict))
                        meta = {"tool_name": name, "tool_call_id": cid, "exit_code": 0}
                    ev.append({"role": "tool_result", "kind": "tool_result", "content": text, "meta": meta})
    return {k: v for k, v in out.items() if v}
