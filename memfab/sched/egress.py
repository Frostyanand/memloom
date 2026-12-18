"""Egress guard (plan 15.6): the hard rule for anything that may leave the device.

* `PrivateStr` marks vault-derived text. Anything containing one is never serialised for the cloud.
* `EgressGuard.check` runs in the API process (it needs the DB) and is the only way a Gear-3 request gets approved.
  Approval is bound to the exact payload (sha256 of the prepared messages), so the worker cannot send anything else.
* Every decision, allow or deny, is appended to `logs/egress.log` (job id, kind, bytes, sha256, reason).
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from memfab import timeutil
from memfab.ingest import secrets


_TRACK = False
_REGISTRY: set[str] = set()


def track_private(on: bool = True) -> None:
    """Test hook (plan 25.2): remember every PrivateStr value so a fake cloud can prove none of them left the device.
    Off in production so vault text is never kept in a second place."""
    global _TRACK
    _TRACK = on
    if not on:
        _REGISTRY.clear()


def registry() -> set[str]:
    return set(_REGISTRY)


class PrivateStr(str):
    """Text that came from the vault (personal/private). It must never reach a cloud endpoint."""

    __slots__ = ()

    def __new__(cls, value=""):
        obj = super().__new__(cls, value)
        if _TRACK and len(obj) >= 4:
            _REGISTRY.add(str(obj))
        return obj


class EgressDenied(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def contains_private(obj: Any) -> bool:
    if isinstance(obj, PrivateStr):
        return True
    if isinstance(obj, dict):
        return any(contains_private(k) or contains_private(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple, set)):
        return any(contains_private(x) for x in obj)
    return False


def payload_sha(messages: list[dict]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class EgressGuard:
    def __init__(self, db, log_path: Path):
        self.db, self.log_path = db, Path(log_path)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ log
    def _log(self, rec: dict) -> None:
        rec = {"ts": timeutil.now_iso(), **rec}
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ check
    def check(self, *, job_id: str, kind: str, messages: list[dict], expected_sha: str | None = None) -> dict:
        """Return {"sha256","bytes"} when the payload may leave the device, else raise EgressDenied."""
        sha = payload_sha(messages)
        size = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        try:
            self._rules(job_id, messages, sha, expected_sha)
        except EgressDenied as e:
            self._log({"job_id": job_id, "kind": kind, "bytes": size, "sha256": sha, "decision": "deny", "reason": e.reason})
            raise
        self._log({"job_id": job_id, "kind": kind, "bytes": size, "sha256": sha, "decision": "allow", "reason": ""})
        return {"sha256": sha, "bytes": size}

    def _rules(self, job_id: str, messages: list[dict], sha: str, expected_sha: str | None) -> None:
        job = self.db.query_one("SELECT * FROM job WHERE job_id=?", (job_id,))
        if job is None:
            raise EgressDenied("unknown_job")
        if job["privacy"] != "normal":
            raise EgressDenied(f"job_privacy_{job['privacy']}")
        if contains_private(messages):
            raise EgressDenied("private_string_in_payload")
        if expected_sha is not None and sha != expected_sha:
            raise EgressDenied("payload_differs_from_prepared_slice")
        meta = self.db.query_one("SELECT v FROM kv WHERE k=?", (f"jobslice:{job_id}",))
        if meta is None:
            raise EgressDenied("no_prepared_slice")
        info = json.loads(meta["v"])
        if info.get("msg_sha") not in (None, sha):
            raise EgressDenied("payload_differs_from_prepared_slice")
        ev_ids = list((info.get("ids") or {}).values())
        if ev_ids:
            q = ",".join("?" * len(ev_ids))
            bad = self.db.query(f"SELECT DISTINCT privacy FROM event_index WHERE event_id IN ({q}) AND privacy<>'normal'", tuple(ev_ids))
            if bad:
                raise EgressDenied("event_privacy_" + bad[0]["privacy"])
        st = self.db.query_one("SELECT privacy FROM stream WHERE stream_id=?", (info.get("stream_id"),))
        if st is None or st["privacy"] != "normal":
            raise EgressDenied("stream_privacy_" + (st["privacy"] if st else "unknown"))
        mem_ids = list((info.get("obs_map") or {}).values())
        if mem_ids:
            q = ",".join("?" * len(mem_ids))
            if self.db.query(f"SELECT 1 FROM memory WHERE mem_id IN ({q}) AND privacy<>'normal' LIMIT 1", tuple(mem_ids)):
                raise EgressDenied("memory_privacy_not_normal")
        text = "\n".join(str(m.get("content", "")) for m in messages)
        if secrets.has_secret(text):
            raise EgressDenied("raw_secret_pattern")
