"""Observer triggers (plan 12.1): when an observe job is enqueued and with which priority."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

from memfab import timeutil
from memfab.store import jobs

PRIORITY = {"checkpoint": 80, "close": 70, "buddy": 65, "threshold": 50, "task_status": 50, "idle": 40}
IDLE_MIN_TOKENS = 500
IDLE_SECONDS = 600


def _has_unobserved(conn, st) -> bool:
    return conn.execute("SELECT 1 FROM event_index WHERE stream_id=? AND seq>? AND filtered_text<>'' LIMIT 1",
                        (st["stream_id"], st["observed_seq"])).fetchone() is not None


def ensure_observe_job(conn: sqlite3.Connection, st, priority: int, trigger: str) -> str | None:
    """One queued observe job per stream: extend/raise it instead of piling up; none while one is leased
    (the apply step re-checks and enqueues the next slice)."""
    sid = st["stream_id"]
    existing = conn.execute("SELECT job_id, priority, payload_json, status FROM job WHERE kind='observe' AND "
                            "status IN ('queued','leased') AND json_extract(payload_json,'$.stream_id')=?", (sid,)).fetchall()
    for e in existing:
        if e["status"] == "leased":
            return None
    if existing:
        e = existing[0]
        p = json.loads(e["payload_json"])
        p["to_seq"] = st["last_seq"]
        p["trigger"] = trigger if priority >= e["priority"] else p.get("trigger", trigger)
        key = f"observe:{sid}:{p['from_seq']}-{p['to_seq']}"
        clash = conn.execute("SELECT job_id FROM job WHERE dedupe_key=? AND job_id<>?", (key, e["job_id"])).fetchone()
        conn.execute("UPDATE job SET priority=MAX(priority, ?), payload_json=?, dedupe_key=? WHERE job_id=?",
                     (priority, json.dumps(p), key if not clash else f"{key}#{e['job_id'][-6:]}", e["job_id"]))
        return e["job_id"]
    frm, to = st["observed_seq"] + 1, st["last_seq"]
    key = f"observe:{sid}:{frm}-{to}"
    if conn.execute("SELECT 1 FROM job WHERE dedupe_key=?", (key,)).fetchone():
        key += f"#{timeutil.now_iso()}"
    return jobs.enqueue(conn, "observe", key, {"stream_id": sid, "from_seq": frm, "to_seq": to, "trigger": trigger},
                        privacy=st["privacy"], priority=priority, min_gear=1,
                        max_gear=3 if st["privacy"] == "normal" else 2)


def check(conn: sqlite3.Connection, cfg, stream_id: str, trigger: str) -> str | None:
    """Evaluate triggers for a stream. `trigger` in event|close|checkpoint|task_status."""
    st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (stream_id,)).fetchone()
    if st is None or st["incognito"] or st["privacy"] == "private":   # private streams go through the vault (Phase 5)
        return None
    if trigger == "event":
        if st["unobserved_tokens"] >= cfg.observer.trigger_tokens:
            return ensure_observe_job(conn, st, PRIORITY["threshold"], "threshold")
        return None
    if trigger in ("close", "checkpoint", "task_status") and _has_unobserved(conn, st):
        return ensure_observe_job(conn, st, PRIORITY[trigger], trigger)
    return None


def idle_sweep(conn: sqlite3.Connection, cfg) -> int:
    """Streams idle >= 10 min with >= 500 unobserved tokens (plan 12.1 trigger 6)."""
    cutoff = timeutil.iso(timeutil.now() - timedelta(seconds=IDLE_SECONDS))
    n = 0
    for st in conn.execute("SELECT * FROM stream WHERE status='open' AND privacy<>'private' AND incognito=0 AND "
                           "unobserved_tokens>=?", (IDLE_MIN_TOKENS,)).fetchall():
        last = conn.execute("SELECT MAX(ts) t FROM event_index WHERE stream_id=?", (st["stream_id"],)).fetchone()["t"]
        if last and last < cutoff and ensure_observe_job(conn, st, PRIORITY["idle"], "idle"):
            n += 1
    return n


def next_slice_if_needed(conn: sqlite3.Connection, cfg, stream_id: str) -> str | None:
    """After a slice was applied: continue immediately when the stream is closed or still over threshold."""
    st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (stream_id,)).fetchone()
    if st is None or not _has_unobserved(conn, st):
        return None
    if st["status"] != "open":
        return ensure_observe_job(conn, st, PRIORITY["close"], "close")
    if st["unobserved_tokens"] >= cfg.observer.trigger_tokens:
        return ensure_observe_job(conn, st, PRIORITY["threshold"], "threshold")
    return None
