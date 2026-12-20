"""API-side scheduler tick (plan 15.7): Core observation, the Gear-2 idle predicate, allowed gears, worker supervision.

`state["gears"]` is what `next_job` may lease against. Gear 1 is always allowed (CPU-only, back-off handled by the
worker), Gear 2 only after the idle predicate has held for `gear2.idle_hold_sec`, Gear 3 when the cloud is enabled
(eligibility per job is decided in `jobs.gear3_eligible` and the EgressGuard).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from memfab import timeutil
from memfab.observer import triggers
from memfab.sched import activity, idle
from memfab.sched.core_client import CoreError
from memfab.store import jobs

log = logging.getLogger("memfab.sched")


class GearLog:
    """Append-only audit trail of Gear-2 decisions (logs/gear.log). `audit_gear2` checks it."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def write(self, event: str, **kw) -> None:
        rec = {"ts": timeutil.now_iso(), "event": event, **kw}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")


def audit_gear2(path: Path, *, hours: float | None = None, now: datetime | None = None) -> dict:
    """Plan exit gate 3: Gear 2 must never start while any non-memory lease is active. Returns the violations found."""
    p = Path(path)
    if not p.is_file():
        return {"jobs_gear2": 0, "violations": [], "window_hours": hours}
    cutoff = None
    if hours is not None:
        cutoff = timeutil.iso((now or timeutil.now()) - timedelta(hours=hours))
    n, bad = 0, []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if cutoff and r.get("ts", "") < cutoff:
            continue
        if r.get("event") == "job_start" and r.get("gear") == 2:
            n += 1
            others = [m for m in r.get("lease_modules", []) if m != idle.OWN_MODULE]
            if others or r.get("active_requests"):
                bad.append({"ts": r["ts"], "job_id": r.get("job_id"), "other_leases": others,
                            "active_requests": r.get("active_requests")})
    return {"jobs_gear2": n, "violations": bad, "window_hours": hours}


class Scheduler:
    def __init__(self, svc, *, clock: Callable[[], float] = time.monotonic,
                 idle_probe: Callable[[], float | None] = activity.user_idle_seconds):
        self.svc = svc
        self.clock, self.idle_probe = clock, idle_probe
        self.proc: subprocess.Popen | None = None
        self.tracker = idle.IdleTracker()
        self.gear_log = GearLog(svc.paths.logs_dir / "gear.log")
        self._gear2_block_until = 0.0
        self._night_enq_at = -1e9
        self._last_snap: dict = {"lease_modules": [], "active_requests": []}
        self._g2_open = False
        self._cache: dict = {}
        self.state = {"p0_active": False, "pause": False, "gears": [1], "worker": "stopped", "core": "unknown",
                      "gear2": {"idle_for": 0.0, "reasons": ["not_evaluated"], "blocked": False}}

    # ------------------------------------------------------------------ helpers
    def worker_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def block_gear2(self, seconds: float, reason: str = "") -> None:
        self._gear2_block_until = self.clock() + seconds
        self.state["gears"] = [g for g in self.state["gears"] if g != 2]
        self.gear_log.write("gear2_blocked", seconds=seconds, reason=reason)

    def gear2_recheck(self) -> bool:
        """Fresh Core look immediately before a Gear-2 job is handed out (the 5 s tick may be stale). Closes Gear 2
        on any violation and records the snapshot the start decision was based on."""
        cfg = self.svc.cfg
        try:
            snap = self.snapshot(fresh=True)
        except CoreError:
            snap = None
        if snap is None:
            verdict = idle.Verdict(False, ["no_core"])
        else:
            verdict = idle.evaluate(snap, need_vram_mb=cfg.gear2.model_vram_mb, margin_mb=cfg.gear2.vram_margin_mb,
                                    idle_minutes=cfg.sleep.idle_minutes)
            self._last_snap = {"lease_modules": sorted({str(l.get("module")) for l in snap.leases}),
                               "active_requests": [str(s.get("module", s.get("id"))) for s in snap.services
                                                   if (s.get("active_requests") or 0) > 0]}
        if not verdict.idle:
            self.tracker.update(verdict, self.clock())
            self._g2_open = False
            self.state["gears"] = [g for g in self.state["gears"] if g != 2]
            self.state["gear2"] = {**self.state["gear2"], "idle_for": 0.0, "reasons": verdict.reasons}
            self.gear_log.write("gear2_close", reasons=verdict.reasons, source="recheck", **self._last_snap)
        return verdict.idle

    def note_job_gear(self, job_id: str, kind: str, gear: int) -> None:
        self.gear_log.write("job_start", job_id=job_id, kind=kind, gear=gear, **self._last_snap)

    def _local_now(self) -> datetime:
        return timeutil.now().astimezone(timeutil.get_tz(self.svc.cfg.time.timezone))

    def snapshot(self, fresh: bool = False) -> idle.Snapshot | None:
        """Core + host signals. None when Core is unreachable (Gear 2 is then unavailable).

        Costs measured on the real Core: leases 2 ms, hardware 0.8 s, services 5.4 s. Leases are read every time; hardware
        is cached 10 s and services 20 s (and only asked when nothing cheaper already rules Gear 2 out). `fresh=True`
        (right before a Gear-2 job starts) bypasses the caches."""
        rt, cfg = self.svc.runtime, self.svc.cfg
        night = activity.in_night_window(self._local_now(), cfg.sleep.night_window)
        uidle = self.idle_probe()
        if not hasattr(rt, "hardware"):                       # standalone: no Core to ask
            if not cfg.core.standalone_gpu:
                return None
            return idle.Snapshot([], [], float("inf"), uidle, night)
        leases = rt.leases()                                   # CoreError -> caller marks Core down
        now = self.clock()
        services: list = []
        vram = None
        try:
            c = self._cache
            if fresh or now - c.get("hw_t", -1e9) > 10:
                c["hw"], c["hw_t"] = rt.hardware().get("free_vram_mb"), now
            vram = c["hw"]
            others = [l for l in leases if l.get("module") != idle.OWN_MODULE]
            user_ok = night or (uidle is not None and uidle >= cfg.sleep.idle_minutes * 60)
            if not others and user_ok and (vram is None or vram >= 0):
                if fresh or now - c.get("svc_t", -1e9) > 20:
                    c["svc"], c["svc_t"] = rt.services(), now
                services = c["svc"]
        except CoreError:                                      # cannot prove idle -> not idle (but Core is up)
            services, vram = [{"module": "?unknown", "active_requests": 1}], None
        return idle.Snapshot(leases, services, vram, uidle, night)

    # ------------------------------------------------------------------ tick
    def tick(self) -> dict:
        svc, cfg, now = self.svc, self.svc.cfg, self.clock()
        svc.db.write(jobs.expire_leases)
        svc.db.write(lambda c: triggers.idle_sweep(c, cfg))
        vs = svc.vault.stack if getattr(svc, "vault", None) is not None else None
        if vs is not None:                                     # the buddy's own queue lives inside the encrypted vault
            vs.db.write(jobs.expire_leases)
            vs.db.write(lambda c: triggers.idle_sweep(c, cfg))
        snap = None
        try:
            snap = self.snapshot()
            self.state["core"] = "up" if hasattr(svc.runtime, "hardware") else "standalone"
        except CoreError:
            self.state["core"] = "down"
        p0 = bool(snap and any(l.get("protected_p0") for l in snap.leases))
        self.state["p0_active"] = p0
        self.state["pause"] = p0

        # ---- Gear-2 idle predicate (must hold continuously for idle_hold_sec)
        blocked = now < self._gear2_block_until
        if snap is None:
            verdict = idle.Verdict(False, ["no_core"] if self.state["core"] == "down" else ["no_gpu"])
        else:
            verdict = idle.evaluate(snap, need_vram_mb=cfg.gear2.model_vram_mb, margin_mb=cfg.gear2.vram_margin_mb,
                                    idle_minutes=cfg.sleep.idle_minutes)
            self._last_snap = {"lease_modules": sorted({str(l.get("module")) for l in snap.leases}),
                               "active_requests": [str(s.get("module", s.get("id"))) for s in snap.services
                                                   if (s.get("active_requests") or 0) > 0]}
        held = self.tracker.update(verdict, now)
        gear2_ok = (not p0) and (not blocked) and verdict.idle and held >= cfg.gear2.idle_hold_sec
        gears = [1] + ([2] if gear2_ok else []) + ([3] if cfg.cloud.enabled else [])
        if gear2_ok != self._g2_open:
            self._g2_open = gear2_ok
            self.gear_log.write("gear2_open" if gear2_ok else "gear2_close",
                                reasons=verdict.reasons, idle_for=round(held, 1), **self._last_snap)
        self.state["gears"] = gears
        self.state["gear2"] = {"idle_for": round(held, 1), "reasons": verdict.reasons, "blocked": blocked}

        # ---- nightly upgrade enqueue (inside the night window, at most every 10 minutes)
        if snap is not None and snap.in_night and now - self._night_enq_at > 600:
            self._night_enq_at = now
            svc.db.write(lambda c: triggers.nightly_upgrades(c, cfg))
            if vs is not None:
                vs.db.write(lambda c: triggers.nightly_upgrades(c, cfg))

        # ---- the nightly sleep run: start inside the night window, then advance it every tick (plan 16.1)
        try:
            if snap is not None and snap.in_night:
                from memfab.sleep.engine import night_deadline

                svc.sleep.maybe_start(in_night=True, deadline=night_deadline(self._local_now(), cfg.sleep.night_window))
            svc.sleep.tick()
        except Exception:      # noqa: BLE001  a sleep failure must never stop capture, retrieval or the other gears
            log.exception("sleep tick failed")

        cloud_kinds = list(cfg.cloud.allowed_job_kinds) + (["upgrade"] if cfg.cloud.upgrade_on_cloud else [])
        runnable = any(any(row["min_gear"] <= g <= row["max_gear"] and (g != 3 or jobs.gear3_eligible(row, cloud_kinds))
                           for g in gears)
                       for row in svc.db.query("SELECT kind, privacy, min_gear, max_gear FROM job WHERE status='queued' "
                                               "ORDER BY priority DESC LIMIT 200"))
        if not runnable and vs is not None:
            runnable = any(any(row["min_gear"] <= g <= row["max_gear"] and g != 3 for g in gears)
                           for row in vs.db.query("SELECT kind, privacy, min_gear, max_gear FROM job WHERE status='queued' "
                                                  "ORDER BY priority DESC LIMIT 200"))
        if runnable and not self.state["pause"] and cfg.worker.spawn and not self.worker_running():
            self.spawn_worker()
        self.state["worker"] = "running" if self.worker_running() else "stopped"
        return dict(self.state)

    def spawn_worker(self) -> None:
        svc = self.svc
        env = dict(os.environ)
        env["MEMFAB_WORKSPACE"] = str(svc.paths.workspace)
        env["MEMFAB_API_URL"] = svc.api_url
        flags = 0
        if os.name == "nt":
            flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW
        log_path = svc.paths.logs_dir / "worker.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        out = open(log_path, "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "memfab.worker"], cwd=str(svc.paths.module_dir), env=env,
                                     stdout=out, stderr=out, creationflags=flags)
        log.info("worker spawned pid=%s", self.proc.pid)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
