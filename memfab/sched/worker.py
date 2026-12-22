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

from memfab.sched.cloud import CloudClient
from memfab.sched.core_client import BusyWithP0, CoreError, InsufficientRam
from memfab.sched.egress import EgressDenied
from memfab.sched.idle import OWN_MODULE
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
                 cloud_factory: Callable | None = None,
                 now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.api, self.runtime, self.cfg = api, runtime, cfg
        self.llm_factory, self.monitor, self.gears = llm_factory, monitor, list(gears)
        self.now, self.sleep = now, sleep
        self.lease: dict | None = None
        self.lease_gear: int | None = None
        self.llm: OllamaClient | None = None
        self.cloud: CloudClient | None = None
        self.cloud_factory = cloud_factory or (lambda guard: CloudClient(self._router_url(), cfg.cloud.slug,
                                                                         cfg.cloud.fallback_slug, guard))
        self._last_stop_poll = 0.0
        self._lease_backoff_until = 0.0
        self.last_hb = 0.0
        self.last_work = now()
        self.threads = auto_threads(cfg)
        self._cancel = threading.Event()
        self.stats = {"done": 0, "failed": 0, "preempted": 0, "gear2_fallbacks": 0, "egress_denied": 0,
                      "last_release_sec": None}

    def _router_url(self) -> str:
        from memfab import paths as pathsmod
        from memfab.sched.cloud import resolve_router_url

        u = self.cfg.cloud.router_url
        if u and u != "auto":
            return u
        try:
            return resolve_router_url(u, pathsmod.resolve().fabric_root)
        except Exception:  # noqa: BLE001
            return resolve_router_url(u, None)

    # ------------------------------------------------------------------ lease management
    def own_pids(self) -> list[int]:
        pid = (self.lease or {}).get("worker_pid")
        return [int(pid)] if pid else []

    def _ensure_lease(self, gear: int, model: str | None = None) -> None:
        """Gear 1: CPU lease (priority 15). Gear 2: GPU lease (priority 20), verified 100 % resident. Gear 3: none."""
        if gear >= 3:
            self.release()
            if self.cloud is None:
                self.cloud = self.cloud_factory(self._egress_guard)
            return
        want = model or (self.cfg.models.observer_gear2 if gear == 2 else self.cfg.models.observer_gear1)
        if self.lease is not None and self.lease_gear == gear and getattr(self, "lease_model", want) == want:
            return
        self.release()
        c = self.cfg
        self.lease_model = want
        if gear == 2:
            self.lease = self.runtime.acquire(want, priority=c.core.lease_priority_gear2,
                                              num_ctx=c.models.gear2_num_ctx, cpu_only=False,
                                              ram_est_mb=1000, vram_est_mb=c.gear2.model_vram_mb, preload=True,
                                              full_gpu_only=c.gear2.require_full_gpu,
                                              ttl_sec=max(60, c.core.heartbeat_sec * 6))
        else:
            self.lease = self.runtime.acquire(c.models.observer_gear1, priority=c.core.lease_priority_gear1,
                                              num_ctx=c.models.gear1_num_ctx, cpu_only=True,
                                              ttl_sec=max(60, c.core.heartbeat_sec * 6))
        self.lease_gear = gear
        self.llm = self.llm_factory(self.lease["endpoint_url"])
        self.last_hb = self.now()

    def _gpu_resident(self) -> bool:
        """Plan 15.4: DeltaNet models degrade badly when split, so Gear 2 needs the model 100 % on the GPU."""
        if not self.cfg.gear2.require_full_gpu:
            return True
        lease = self.lease or {}
        pct = lease.get("gpu_pct")
        if pct is None and isinstance(lease.get("preload"), dict):
            pre = lease["preload"]
            if pre.get("ok") is False:
                return False
            pct = pre.get("gpu_pct")
        if pct is not None:
            return float(pct) >= 100.0
        model = getattr(self, "lease_model", None) or self.cfg.models.observer_gear2
        try:
            self.llm.load(model)
            return self.llm.resident_on_gpu(model)
        except (LlmError, Exception):  # noqa: BLE001 - cannot prove residency -> treat as not resident
            return False

    def _egress_guard(self, job_id: str, kind: str, messages: list[dict]) -> None:
        r = self.api.post("/internal/v1/egress/check", {"job_id": job_id, "kind": kind, "messages": messages})
        if not r.get("ok"):
            raise EgressDenied(r.get("reason", "denied"))

    def release(self) -> None:
        if self.cloud is not None:
            self.cloud.close()
            self.cloud = None
        if self.lease is not None:
            try:
                self.runtime.release(self.lease["lease_id"])
            finally:
                self.lease, self.lease_gear = None, None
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
        if self.now() < self._lease_backoff_until:
            return Outcome("idle", "backing off after a refused lease")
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
            self._ensure_lease(gear, work.get("model") if gear == 2 else None)
            if gear == 2 and not self._gpu_resident():
                self.release()
                self._gear2_unavailable("model not 100% on GPU", 1800)
                self.stats["gear2_fallbacks"] += 1
                self.api.post(f"/internal/v1/jobs/{job['job_id']}/fail", {"kind": "preempted", "gear": gear,
                                                                           "error": "gear2: not fully on GPU"})
                return Outcome("preempted", "gear2 not fully on GPU; falling back to gear 1")
        except BusyWithP0:
            self.release()
            self.api.post(f"/internal/v1/jobs/{job['job_id']}/fail", {"kind": "preempted", "gear": gear, "error": "P0"})
            self.stats["preempted"] += 1
            return Outcome("preempted", "busy_with_p0 at acquire")
        except InsufficientRam as e:
            self.release()
            if gear == 2:
                self._gear2_unavailable(f"insufficient resources: {e}", 600)
                self.stats["gear2_fallbacks"] += 1
            else:                                   # RAM is short (real laptop: 1-3 GB free): do not hammer Core
                self._lease_backoff_until = self.now() + self.cfg.worker.lease_refused_backoff_sec
            self.api.post(f"/internal/v1/jobs/{job['job_id']}/fail", {"kind": "preempted", "gear": gear,
                                                                       "error": f"no lease: {e}"})
            return Outcome("idle", f"no lease: {e}")
        except CoreError as e:
            self.release()
            if gear == 2:
                self._gear2_unavailable(f"core error: {e}", 300)
            self.api.post(f"/internal/v1/jobs/{job['job_id']}/fail", {"kind": "preempted", "gear": gear,
                                                                       "error": f"no lease: {e}"})
            return Outcome("idle", f"no lease: {e}")
        return self._run_job(job["job_id"], gear, work)

    def _gear2_unavailable(self, reason: str, seconds: float) -> None:
        try:
            self.api.post("/internal/v1/gear2/unavailable", {"reason": reason, "seconds": seconds})
        except httpx.HTTPError:
            pass

    def _lease_gone(self, gear: int) -> str | None:
        """Our own lease vanished from Core while a job ran (evicted by a higher-priority module)."""
        if self.lease is None or not hasattr(self.runtime, "leases"):
            return None
        try:
            ids = {l.get("lease_id") for l in self.runtime.leases()}
        except CoreError:
            return None
        return "lease_evicted" if self.lease.get("lease_id") not in ids else None

    def _preempt(self, job_id: str, gear: int, reason: str, th: threading.Thread) -> "Outcome":
        t0 = time.monotonic()
        if th.is_alive():
            if gear >= 3:
                self.cloud.http.close()
            else:
                self.llm.http.close()                       # aborts the in-flight request
        if gear == 2:
            self.release()                                  # GPU first: the lease must be gone within 2 s
        self.stats["last_release_sec"] = round(time.monotonic() - t0, 3)
        if self.stats["last_release_sec"] > self.cfg.gear2.release_deadline_sec:
            log.warning("pre-emption release took %.2fs (> %.1fs deadline)", self.stats["last_release_sec"],
                        self.cfg.gear2.release_deadline_sec)
        th.join(timeout=5)
        if gear == 1 and self.lease is not None:
            self.llm = self.llm_factory(self.lease["endpoint_url"])
        elif gear >= 3:
            self.cloud = None
        self.api.post(f"/internal/v1/jobs/{job_id}/fail", {"kind": "preempted", "gear": gear, "error": f"pre-empted: {reason}"})
        self.stats["preempted"] += 1
        return Outcome("preempted", reason)

    def _should_stop(self, job_id: str, gear: int) -> str | None:
        """Everything that must interrupt a running job; polled every `gear2.stop_poll_sec` (plan 15.4 pre-emption)."""
        if not self._heartbeat(job_id):
            return "heartbeat"
        if gear <= 2 and hasattr(self.runtime, "leases"):
            try:
                leases = self.runtime.leases()
            except CoreError:
                leases = []
            if any(l.get("protected_p0") for l in leases):
                return "p0"
            if gear == 2 and any(l.get("module") != OWN_MODULE for l in leases):
                return "other_lease"
            if gear == 2 and hasattr(self.runtime, "services"):
                try:                                    # another module is serving a request through Core (e.g. speech)
                    if any(s.get("module", s.get("id")) != OWN_MODULE and (s.get("active_requests") or 0) > 0
                           for s in self.runtime.services()):
                        return "other_active"
                except CoreError:
                    pass
        if gear == 2 and self.now() - self._last_stop_poll >= 1.0:
            self._last_stop_poll = self.now()
            try:
                if self.api.get("/internal/v1/stop", gear=gear).get("stop"):
                    return "api_stop"
            except httpx.HTTPError:
                pass
        if self.monitor is not None and gear <= 1 and self.monitor.update():
            return "backoff"
        return None

    def _run_job(self, job_id: str, gear: int, work: dict) -> Outcome:
        opts = dict(work["options"])
        if gear <= 1:
            opts.update(num_gpu=0, num_thread=self.threads)
        box: dict = {}
        self._cancel.clear()
        poll = max(0.05, float(self.cfg.gear2.stop_poll_sec))

        def call():
            try:
                if gear >= 3:
                    box["res"] = self.cloud.chat_json(work["messages"], work["schema"], job_id=job_id,
                                                      kind=work.get("kind", "observe"), timeout=work["time_limit_sec"])
                else:
                    box["res"] = self.llm.chat_json(work["model"], work["messages"], work["schema"], opts,
                                                    timeout=work["time_limit_sec"])
            except Exception as e:  # noqa: BLE001 - reported below
                box["err"] = e

        th = threading.Thread(target=call, daemon=True)
        th.start()
        while th.is_alive():
            th.join(timeout=poll)
            if not th.is_alive():
                break
            try:
                reason = self._should_stop(job_id, gear)
            except Exception:  # noqa: BLE001
                reason = "check_error"
            if reason:
                return self._preempt(job_id, gear, reason, th)
        err = box.get("err")
        if (isinstance(err, LlmError) and not isinstance(err, (LlmTimeout, LlmBadOutput)) and gear <= 2
                and "unreachable" in str(err)):
            # Core evicts our model to make room for a protected lease; the in-flight call then drops before our poll sees
            # why. A dropped connection with a visible cause is a pre-emption, not a failed attempt.
            try:
                reason = self._should_stop(job_id, gear) or self._lease_gone(gear)
            except Exception:  # noqa: BLE001
                reason = None
            if reason:
                return self._preempt(job_id, gear, reason, th)
        if isinstance(err, EgressDenied):
            self.api.post(f"/internal/v1/jobs/{job_id}/fail", {"kind": "egress_denied", "gear": gear, "error": err.reason})
            self.stats["egress_denied"] += 1
            return Outcome("failed", f"egress denied: {err.reason}")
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
            hold = self.cfg.gear2.gpu_idle_release_sec if self.lease_gear == 2 else self.cfg.worker.lease_idle_release_sec
            if self.lease is not None and idle_for >= hold:
                self.release()
            if idle_for >= idle_exit and out.state == "idle":
                break
            stop.wait(self.cfg.worker.poll_sec)
        self.release()
