"""Job queue (plan 8.2 `job`, 12.1, 12.7, 15.7). All functions take a writer connection unless noted."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

from memfab import ids, timeutil

LEASE_SEC = 900


def enqueue(conn: sqlite3.Connection, kind: str, dedupe_key: str, payload: dict, *, privacy: str, priority: int,
            min_gear: int = 1, max_gear: int = 3) -> str | None:
    """Idempotent on dedupe_key. Returns the new job id, or None when the key already exists."""
    jid = ids.new_id("job")
    cur = conn.execute("INSERT OR IGNORE INTO job(job_id, kind, dedupe_key, payload_json, privacy, priority, min_gear, "
                       "max_gear, status, created_at) VALUES (?,?,?,?,?,?,?,?, 'queued', ?)",
                       (jid, kind, dedupe_key, json.dumps(payload), privacy, priority, min_gear, max_gear,
                        timeutil.now_iso()))
    return jid if cur.rowcount else None


def get(conn: sqlite3.Connection, job_id: str):
    return conn.execute("SELECT * FROM job WHERE job_id=?", (job_id,)).fetchone()


def payload(row) -> dict:
    return json.loads(row["payload_json"] or "{}")


def set_payload(conn, job_id: str, p: dict) -> None:
    conn.execute("UPDATE job SET payload_json=? WHERE job_id=?", (json.dumps(p), job_id))


def gear3_eligible(row, cloud_kinds: list[str]) -> bool:
    """Plan 15.5: normal privacy AND (a kind allowed on the cloud OR already failed locally and escalated to Gear 3)."""
    return row["privacy"] == "normal" and (row["kind"] in cloud_kinds or row["min_gear"] >= 3)


def lease_next(conn: sqlite3.Connection, gears: list[int], owner: str, *, kinds: list[str] | None = None,
               lease_sec: int = LEASE_SEC, cloud_kinds: list[str] | None = None):
    """Lease the best queued job runnable at one of `gears` (min_gear <= g <= max_gear)."""
    if not gears:
        return None
    top = max(gears)
    sql = ("SELECT * FROM job WHERE status='queued' AND min_gear<=? AND max_gear>=?")
    params: list = [top, min(gears)]
    if kinds:
        sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
        params += kinds
    sql += " ORDER BY priority DESC, created_at LIMIT 20"
    now = timeutil.now()
    for row in conn.execute(sql, params).fetchall():
        usable = [g for g in gears if row["min_gear"] <= g <= row["max_gear"]
                  and (g != 3 or gear3_eligible(row, cloud_kinds or []))]
        if not usable:
            continue
        conn.execute("UPDATE job SET status='leased', lease_owner=?, lease_expires_at=?, started_at=? WHERE job_id=? "
                     "AND status='queued'", (owner, timeutil.iso(now + timedelta(seconds=lease_sec)),
                                             timeutil.iso(now), row["job_id"]))
        return get(conn, row["job_id"])
    return None


def heartbeat(conn: sqlite3.Connection, job_id: str, owner: str, lease_sec: int = LEASE_SEC) -> bool:
    cur = conn.execute("UPDATE job SET lease_expires_at=? WHERE job_id=? AND status='leased' AND lease_owner=?",
                       (timeutil.iso(timeutil.now() + timedelta(seconds=lease_sec)), job_id, owner))
    return cur.rowcount > 0


def complete(conn: sqlite3.Connection, job_id: str, gear_used: int, stats: dict | None = None) -> None:
    conn.execute("UPDATE job SET status='done', gear_used=?, finished_at=?, lease_owner=NULL, lease_expires_at=NULL, "
                 "last_error=? WHERE job_id=?", (gear_used, timeutil.now_iso(),
                                                 json.dumps(stats)[:500] if stats else None, job_id))


def requeue(conn: sqlite3.Connection, job_id: str) -> None:
    """Pre-emption / back-off: back to the queue, attempt NOT counted (plan 15.4)."""
    conn.execute("UPDATE job SET status='queued', lease_owner=NULL, lease_expires_at=NULL WHERE job_id=? "
                 "AND status='leased'", (job_id,))


def expire_leases(conn: sqlite3.Connection) -> int:
    cur = conn.execute("UPDATE job SET status='queued', lease_owner=NULL, lease_expires_at=NULL WHERE status='leased' "
                       "AND lease_expires_at < ?", (timeutil.now_iso(),))
    return cur.rowcount


INCOMPLETE_MAX_EVENTS = 8


def fail(conn: sqlite3.Connection, job_id: str, error: str, *, gear: int, cfg, timeout: bool = False,
         incomplete: bool = False) -> str:
    """Count an attempt and apply the escalation ladder (plan 12.7). Returns the new status."""
    row = get(conn, job_id)
    if row is None:
        return "gone"
    p = payload(row)
    fails = p.setdefault("_fails", {})
    fails[str(gear)] = fails.get(str(gear), 0) + 1
    if timeout and not p.get("_slice_scale"):
        p["_slice_scale"] = 0.5                       # retry once with a half-size slice
    if incomplete:
        p["_max_events"] = INCOMPLETE_MAX_EVENTS      # the model listed too few decisions: show it fewer events per call
    attempts = row["attempts"] + 1
    new_min, status = row["min_gear"], "queued"
    max_local = cfg.observer.max_attempts_local
    if gear <= 1 and fails.get("1", 0) >= max_local:
        if row["max_gear"] >= 2:
            new_min = max(new_min, 2)
        else:
            status = "dead"
    elif gear == 2 and fails.get("2", 0) >= 2:
        if row["privacy"] == "normal" and row["max_gear"] >= 3:
            new_min = 3
        else:
            status = "dead"
    elif gear >= 3 and fails.get("3", 0) >= 2:
        status = "dead"
    conn.execute("UPDATE job SET status=?, attempts=?, last_error=?, min_gear=?, payload_json=?, lease_owner=NULL, "
                 "lease_expires_at=NULL, finished_at=? WHERE job_id=?",
                 (status, attempts, error[:500], new_min, json.dumps(p),
                  timeutil.now_iso() if status == "dead" else None, job_id))
    if status == "dead":
        from memfab.store import memory as M

        M.add_review(conn, "dead_letter", [job_id], f"{row['kind']} job failed permanently: {error[:200]}")
    return status


def egress_denied(conn: sqlite3.Connection, job_id: str, reason: str) -> str:
    """The guard refused the cloud: this job may never use Gear 3. Runs locally, or is dead-lettered."""
    row = get(conn, job_id)
    if row is None:
        return "gone"
    p = payload(row)
    p["_egress_denied"] = reason
    if row["min_gear"] >= 3:
        conn.execute("UPDATE job SET status='dead', payload_json=?, last_error=?, lease_owner=NULL, lease_expires_at=NULL, "
                     "finished_at=? WHERE job_id=?", (json.dumps(p), f"egress denied: {reason}", timeutil.now_iso(), job_id))
        from memfab.store import memory as M

        M.add_review(conn, "dead_letter", [job_id], f"{row['kind']} job cannot run locally and the cloud refused it: {reason}")
        return "dead"
    conn.execute("UPDATE job SET status='queued', max_gear=MIN(max_gear, 2), payload_json=?, last_error=?, "
                 "lease_owner=NULL, lease_expires_at=NULL WHERE job_id=?", (json.dumps(p), f"egress denied: {reason}", job_id))
    return "queued"


def counts(conn: sqlite3.Connection) -> dict:
    return {r["status"]: r["c"] for r in conn.execute("SELECT status, COUNT(*) c FROM job GROUP BY status")}
