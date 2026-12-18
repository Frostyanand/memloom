"""Observer worker process (plan 15.3, 15.7): polls the API for jobs, runs the model, posts results.

The worker never touches the databases; it talks to `/internal/v1/*` with the worker token only.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable

import httpx

from memfab.sched.core_client import BusyWithP0, CoreError, CoreUnavailable
from memfab.sched.llm import LlmBadOutput, LlmError, LlmTimeout, OllamaClient

log = logging.getLogger("memfab.worker")


class ApiClient:
    def __init__(self, base: str, token: str, *, transport=None, timeout: float = 30.0):
        self.base = base.rstrip("/")
        self.http = httpx.Client(headers={"Authorization": f"Bearer {token}"}, transport=transport, timeout=timeout)

    def get(self, path: str, **params) -> dict:
        r = self.http.get(self.base + path, params=params)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: dict | None = None) -> dict:
        r = self.http.post(self.base + path, json=body or {})
        if r.status_code >= 500:
            r.raise_for_status()
        return r.json()

    def close(self):
        self.http.close()


class BackoffMonitor:
    """Owner-activity back-off with hysteresis (plan 15.3 step 4): pause when the CPU used by OTHER processes stays
    above `busy_pct` for `busy_sec`; resume when it stays below `resume_pct` for `resume_sec`."""

    def __init__(self, sample: Callable[[], float], now: Callable[[], float] = time.monotonic, *, busy_pct=85.0,
                 busy_sec=30.0, resume_pct=60.0, resume_sec=60.0):
        self.sample, self.now = sample, now
        self.busy_pct, self.busy_sec, self.resume_pct, self.resume_sec = busy_pct, busy_sec, resume_pct, resume_sec
        self.paused = False
        self._hot_since: float | None = None
        self._cool_since: float | None = None

    def update(self) -> bool:
        pct, t = self.sample(), self.now()
        if not self.paused:
            if pct > self.busy_pct:
                self._hot_since = self._hot_since if self._hot_since is not None else t
                if t - self._hot_since >= self.busy_sec:
                    self.paused, self._hot_since, self._cool_since = True, None, None
            else:
                self._hot_since = None
        else:
            if pct < self.resume_pct:
                self._cool_since = self._cool_since if self._cool_since is not None else t
                if t - self._cool_since >= self.resume_sec:
                    self.paused, self._cool_since = False, None
            else:
                self._cool_since = None
        return self.paused


def other_cpu_sampler(own_pids: Callable[[], list[int]]) -> Callable[[], float]:
    """System CPU % minus our own model process, so we never throttle ourselves."""
    import psutil

    ncpu = psutil.cpu_count() or 1

    def sample() -> float:
        total = psutil.cpu_percent(interval=None)
        mine = 0.0
        for pid in own_pids():
            try:
                mine += psutil.Process(pid).cpu_percent(interval=None) / ncpu
            except Exception:
                pass
        return max(0.0, total - mine)

    return sample


def auto_threads(cfg) -> int:
    v = cfg.models.gear1_threads
    if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
        return max(1, int(v))
    try:
        import psutil

        phys = psutil.cpu_count(logical=False) or 4
    except Exception:  # pragma: no cover
        phys = 4
    return max(2, phys - 2)


def lower_priority() -> None:
    try:
        import psutil

        p = psutil.Process()
        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    except Exception as e:  # pragma: no cover
        log.warning("could not lower priority: %s", e)


@dataclass
class Outcome:
    state: str            # idle | paused | backoff | done | failed | preempted | empty
    detail: str = ""


class Worker:
    def __init__(self, api: ApiClient, runtime, cfg, *, llm_factory: Callable[[str], OllamaClient] = OllamaClient,
                 monitor: BackoffMonitor | None = None, gears: tuple[int, ...] = (1,),
                 now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.api, self.runtime, self.cfg = api, runtime, cfg
        self.llm_factory, self.monitor, self.gears = llm_factory, monitor, list(gears)
        self.now, self.sleep = now, sleep
        self.lease: dict | None = None
        self.llm: OllamaClient | None = None
        self.last_hb = 0.0
        self.last_work = now()
        self.threads = auto_threads(cfg)
        self._cancel = threading.Event()
        self.stats = {"done": 0, "failed": 0, "preempted": 0}

    # ------------------------------------------------------------------ lease management
    def own_pids(self) -> list[int]:
        pid = (self.lease or {}).get("worker_pid")
        return [int(pid)] if pid else []

    def _ensure_lease(self, gear: int) -> None:
        if self.lease is not None:
            return
        c = self.cfg
        self.lease = self.runtime.acquire(c.models.observer_gear1, priority=c.core.lease_priority_gear1,
                                          num_ctx=c.models.gear1_num_ctx, cpu_only=True,
                                          ttl_sec=max(60, c.core.heartbeat_sec * 6))
        self.llm = self.llm_factory(self.lease["endpoint_url"])
        self.last_hb = self.now()

    def release(self) -> None:
        if self.lease is not None:
            try:
                self.runtime.release(self.lease["lease_id"])
            finally:
                self.lease = None
                if self.llm is not None:
                    self.llm.close()
                    self.llm = None

    def _heartbeat(self, job_id: str | None) -> bool:
        """Returns False when we must stop (P0 appeared / lease lost)."""
        if self.lease is None or self.now() - self.last_hb < self.cfg.core.heartbeat_sec:
            return True
        self.last_hb = self.now()
        try:
            ok = self.runtime.heartbeat(self.lease["lease_id"])
        except BusyWithP0:
            return False
        if job_id:
            try:
                self.api.post(f"/internal/v1/jobs/{job_id}/heartbeat")
            except httpx.HTTPError:
                pass
        return ok

    # ------------------------------------------------------------------ one iteration
    def run_once(self) -> Outcome:
        if self.monitor is not None and self.monitor.update():
            return Outcome("backoff")
        try:
            r = self.api.get("/internal/v1/jobs/next", gears=",".join(map(str, self.gears)))
        except httpx.HTTPError as e:
            return Outcome("idle", f"api unreachable: {type(e).__name__}")
        if r.get("pause"):
            self.release()
            return Outcome("paused")
        job = r.get("job")
        if not job:
            return Outcome("idle")
        work = r["work"]
        if work.get("empty"):
            return Outcome("empty", job["job_id"])
        self.last_work = self.now()
        gear = work["gear"]
        try:
            self._ensure_lease(gear)
        except BusyWithP0:
            self.api.post(f"/internal/v1/jobs/{job['job_id']}/fail", {"kind": "preempted", "gear": gear, "error": "P0"})
            self.stats["preempted"] += 1
            return Outcome("preempted", "busy_with_p0 at acquire")
        except CoreError as e:
            self.api.post(f"/internal/v1/jobs/{job['job_id']}/fail", {"kind": "preempted", "gear": gear,
                                                                       "error": f"no lease: {e}"})
            return Outcome("idle", f"no lease: {e}")
        return self._run_job(job["job_id"], gear, work)

    def _run_job(self, job_id: str, gear: int, work: dict) -> Outcome:
        opts = dict(work["options"])
        if gear <= 1:
            opts.update(num_gpu=0, num_thread=self.threads)
        box: dict = {}
        self._cancel.clear()

        def call():
            try:
                box["res"] = self.llm.chat_json(work["model"], work["messages"], work["schema"], opts,
                                                timeout=work["time_limit_sec"])
            except Exception as e:  # noqa: BLE001 - reported below
                box["err"] = e

        th = threading.Thread(target=call, daemon=True)
        th.start()
        while th.is_alive():
            th.join(timeout=0.5)
            if not th.is_alive():
                break
            stop = False
            try:
                stop = not self._heartbeat(job_id)
            except Exception:  # noqa: BLE001
                stop = True
            if not stop and self.monitor is not None and self.monitor.update():
                stop = True
            if stop:
                self.llm.http.close()                       # aborts the in-flight request
                th.join(timeout=5)
                self.llm = self.llm_factory(self.lease["endpoint_url"])
                self.api.post(f"/internal/v1/jobs/{job_id}/fail", {"kind": "preempted", "gear": gear, "error": "pre-empted"})
                self.stats["preempted"] += 1
                return Outcome("preempted")
        err = box.get("err")
        if err is not None:
            kind = "timeout" if isinstance(err, LlmTimeout) else "error"
            self.api.post(f"/internal/v1/jobs/{job_id}/fail", {"kind": kind, "gear": gear, "error": str(err)[:400]})
            self.stats["failed"] += 1
            return Outcome("failed", f"{type(err).__name__}: {err}")
        res = box["res"]
        ack = self.api.post("/internal/v1/apply/observation",
                            {"job_id": job_id, "gear": gear, "output": res.data, "extractor": work["extractor"],
                             "llm_stats": res.stats})
        if ack.get("ok"):
            self.stats["done"] += 1
            return Outcome("done", str(ack.get("summary")))
        self.stats["failed"] += 1
        return Outcome("failed", str(ack.get("error")))

    # ------------------------------------------------------------------ loop
    def run_forever(self, *, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        idle_exit = self.cfg.worker.idle_exit_sec
        while not stop.is_set():
            out = self.run_once()
            if out.state in ("done", "failed", "empty", "preempted"):
                continue
            idle_for = self.now() - self.last_work
            if self.lease is not None and idle_for >= self.cfg.worker.lease_idle_release_sec:
                self.release()
            if idle_for >= idle_exit and out.state == "idle":
                break
            stop.wait(self.cfg.worker.poll_sec)
        self.release()
