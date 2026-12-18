"""memfab_client: stdlib-only client for the Jarvis Memory Fabric (plan 20.1).

    from memfab_client import MemFabClient
    mf = MemFabClient("Portable_Agentic-dev-kit")
    st = mf.open_stream("dev/jarvis", "coding_session", task_id="tk_1", title="Phase 1")
    mf.log(st, "user", "build the ingest path")                 # never raises, non-blocking
    packet = mf.context("resume_task", task_id="tk_1")["packet_text"]
    mf.close_stream(st)
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

__all__ = ["MemFabClient", "MemFabError"]
DEFAULT_URL = "http://127.0.0.1:11442"


class MemFabError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message, self.details = status, code, message, details or {}


def find_workspace(start: Path | None = None) -> Path | None:
    env = os.environ.get("MEMFAB_WORKSPACE")
    if env:
        return Path(env)
    root = os.environ.get("MEMFAB_FABRIC_ROOT")
    if root:
        return Path(root) / "workspaces" / "memory-fabric"
    p = (start or Path.cwd()).resolve()
    for cand in [p, *p.parents]:
        if (cand / "core").is_dir() and (cand / "modules").is_dir():
            return cand / "workspaces" / "memory-fabric"
        if (cand / "workspaces" / "memory-fabric").is_dir():
            return cand / "workspaces" / "memory-fabric"
    return None


class MemFabClient:
    def __init__(self, client_id: str, base_url: str | None = None, token: str | None = None,
                 workspace: str | Path | None = None, timeout: float = 2.0, context_timeout: float = 5.0,
                 batch_size: int = 50, batch_ms: int = 100):
        self.client_id = client_id
        self.base_url = (base_url or os.environ.get("MEMFAB_URL") or DEFAULT_URL).rstrip("/")
        self.workspace = Path(workspace) if workspace else find_workspace()
        self.token = token or os.environ.get("MEMFAB_TOKEN") or self._read_token()
        self.timeout, self.context_timeout = timeout, context_timeout
        self.batch_size, self.batch_ms = batch_size, batch_ms
        self._q: queue.Queue = queue.Queue()
        self._counters: dict[str, int] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="memfab-log", daemon=True)
        self._thread.start()
        self._pending = 0
        self._idle = threading.Condition()
        self.warnings: list[str] = []

    # ------------------------------------------------------------------ http
    def _read_token(self) -> str | None:
        if self.workspace:
            f = self.workspace / "clients" / f"{self.client_id}.token"
            if f.is_file():
                return f.read_text(encoding="utf-8").strip()
        return None

    def _request(self, method: str, path: str, body=None, timeout: float | None = None, params: dict | None = None):
        url = self.base_url + path
        if params:
            from urllib.parse import urlencode
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {self.token or ''}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read()).get("error", {})
            except Exception:
                err = {}
            raise MemFabError(e.code, err.get("code", "http_error"), err.get("message", str(e)), err.get("details")) from None

    # ------------------------------------------------------------------ streams
    def open_stream(self, namespace: str, kind: str, **kw) -> str:
        r = self._request("POST", "/v1/streams", {"namespace": namespace, "kind": kind, **kw})
        return r["stream_id"]

    def close_stream(self, stream_id: str, status: str = "closed") -> dict:
        self.flush()
        return self._request("POST", f"/v1/streams/{stream_id}/close", {"status": status})

    # ------------------------------------------------------------------ logging (never raises)
    def log(self, stream_id: str, role: str, content: str = "", kind: str | None = None, meta: dict | None = None,
            idem_key: str | None = None, ts: str | None = None) -> None:
        try:
            if kind is None:
                kind = {"tool_call": "tool_call", "tool_result": "tool_result"}.get(role, "message")
            if idem_key is None:
                with self._lock:
                    n = self._counters[stream_id] = self._counters.get(stream_id, 0) + 1
                idem_key = f"{self.client_id}:{stream_id}:{os.getpid()}:{n}"
            ev = {"stream_id": stream_id, "role": role, "kind": kind, "content": content, "idem_key": idem_key}
            if meta:
                ev["meta"] = meta
            if ts:
                ev["ts"] = ts
            with self._idle:
                self._pending += 1
            self._q.put(ev)
        except Exception as e:  # pragma: no cover
            self.warnings.append(f"log failed: {e}")

    def flush(self, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        with self._idle:
            while self._pending > 0:
                left = deadline - time.time()
                if left <= 0:
                    return False
                self._idle.wait(left)
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                first = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            batch = [first]
            end = time.time() + self.batch_ms / 1000
            while len(batch) < self.batch_size and time.time() < end:
                try:
                    batch.append(self._q.get(timeout=max(0.001, end - time.time())))
                except queue.Empty:
                    break
            try:
                self._send_batch(batch)
            finally:
                with self._idle:
                    self._pending -= len(batch)
                    self._idle.notify_all()

    def _send_batch(self, batch: list[dict]) -> None:
        body = {"events": batch}
        for delay in (0.0, 0.1, 0.3, 0.9):
            if delay:
                time.sleep(delay)
            try:
                r = self._request("POST", "/v1/events", body)
                bad = [x for x in r.get("results", []) if x.get("status") == "error"]
                if bad:
                    self.warnings.append(f"{len(bad)} event(s) rejected: {bad[0].get('error')}")
                return
            except MemFabError as e:
                if e.status in (400, 401, 403, 404, 409, 413, 423):
                    self.warnings.append(f"log dropped: {e}")
                    return
            except Exception:
                continue
        self._spool(body)

    def _spool(self, body: dict) -> None:
        try:
            if not self.workspace:
                self.warnings.append("no workspace to spool into; events dropped")
                return
            d = self.workspace / "spool"
            d.mkdir(parents=True, exist_ok=True)
            name = f"{self.client_id}-{os.getpid()}-{int(time.time() * 1000):013d}{os.urandom(4).hex()}.jsonl"
            (d / name).write_text(json.dumps(body, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as e:  # pragma: no cover
            self.warnings.append(f"spool failed: {e}")

    # ------------------------------------------------------------------ retrieval
    def context(self, intent: str, *, task_id=None, routine_id=None, stream_id=None, budget=None, scopes=None) -> dict:
        body = {"intent": intent, "task_id": task_id, "routine_id": routine_id, "stream_id": stream_id,
                "budget": budget, "scopes": scopes}
        return self._request("POST", "/v1/context", {k: v for k, v in body.items() if v is not None},
                             timeout=self.context_timeout)

    def recall(self, query: str, *, scopes=None, budget=None, **kw) -> dict:
        body = {"query": query, "scopes": scopes, "budget": budget, **kw}
        return self._request("POST", "/v1/recall", {k: v for k, v in body.items() if v is not None},
                             timeout=self.context_timeout)

    def expand(self, ident: str, depth: str = "item") -> dict:
        return self._request("GET", f"/v1/memories/{ident}", params={"depth": depth})

    def remember(self, namespace: str, subtype: str, text: str, *, origin: str | None = None, **kw) -> dict:
        """Store an explicit memory. origin="user" only when the user asked for it (S0 on user-facing clients)."""
        body = {"namespace": namespace, "subtype": subtype, "text": text, "origin": origin, **kw}
        return self._request("POST", "/v1/memories", {k: v for k, v in body.items() if v is not None})

    def correct(self, ident: str, new_text: str, reason: str | None = None) -> dict:
        return self._request("POST", f"/v1/memories/{ident}/correct",
                             {k: v for k, v in {"new_text": new_text, "reason": reason}.items() if v is not None})

    def feedback(self, used: list[str] | None = None, mentioned: list[str] | None = None, intent: str = "recall") -> dict:
        return self._request("POST", "/v1/feedback", {"used": used or [], "mentioned": mentioned or [], "intent": intent})

    # ------------------------------------------------------------------ tasks
    def create_task(self, namespace: str, title: str, **kw) -> dict:
        return self._request("POST", "/v1/tasks", {"namespace": namespace, "title": title, **kw})

    def get_task(self, task_id: str) -> dict:
        return self._request("GET", f"/v1/tasks/{task_id}")

    def list_tasks(self, namespace: str | None = None, status: str | None = None) -> list[dict]:
        return self._request("GET", "/v1/tasks", params={"namespace": namespace, "status": status})["tasks"]

    def task_ops(self, task_id: str, ops: list[dict], origin: str | None = None) -> dict:
        return self._request("PATCH", f"/v1/tasks/{task_id}", {"ops": ops, **({"origin": origin} if origin else {})})

    def checkpoint(self, task_id: str, stream_id: str | None = None, note: str | None = None,
                   next_step: str | None = None) -> dict:
        b = {"stream_id": stream_id, "note": note, "next_step": next_step}
        return self._request("POST", f"/v1/tasks/{task_id}/checkpoint", {k: v for k, v in b.items() if v is not None},
                             timeout=self.context_timeout)

    def handoff(self, task_id: str, to_module: str, note: str | None = None) -> dict:
        return self._request("POST", f"/v1/tasks/{task_id}/handoff",
                             {"to_module": to_module, "from_module": self.client_id, **({"note": note} if note else {})},
                             timeout=self.context_timeout)

    def get_handoff(self, handoff_id: str) -> dict:
        return self._request("GET", f"/v1/handoffs/{handoff_id}")

    # ------------------------------------------------------------------ routines
    def routine_start(self, routine_id: str, budget: int | None = None) -> dict:
        return self._request("POST", f"/v1/routines/{routine_id}/runs", {"budget": budget} if budget else {},
                             timeout=self.context_timeout)

    def routine_finish(self, routine_id: str, stream_id: str, status: str = "ok", cursor: dict | None = None,
                       carry_over: list | None = None, summary: str | None = None) -> dict:
        self.flush()
        return self._request("POST", f"/v1/routines/{routine_id}/runs/{stream_id}/finish",
                             {"status": status, "cursor": cursor or {}, "carry_over": carry_over or [],
                              **({"summary": summary} if summary else {})})

    def health(self) -> dict:
        return self._request("GET", "/health")

    def close(self) -> None:
        self.flush(5)
        self._stop.set()
