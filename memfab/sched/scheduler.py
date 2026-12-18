"""API-side scheduler tick (plan 15.7). Phase 2 scope: Gear 1 only; pause on Core P0; worker process supervision."""
from __future__ import annotations

import logging
import os
import subprocess
import sys

from memfab.observer import triggers
from memfab.sched.core_client import CoreError
from memfab.store import jobs

log = logging.getLogger("memfab.sched")


class Scheduler:
    def __init__(self, svc):
        self.svc = svc
        self.proc: subprocess.Popen | None = None
        self.state = {"p0_active": False, "pause": False, "gears": [1], "worker": "stopped", "core": "unknown"}

    def worker_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def observe_core(self) -> None:
        rt = self.svc.runtime
        try:
            self.state["p0_active"] = bool(rt.p0_active())
            self.state["core"] = "up"
        except CoreError:
            self.state["p0_active"] = False
            self.state["core"] = "down"

    def tick(self) -> dict:
        svc = self.svc
        svc.db.write(jobs.expire_leases)
        svc.db.write(lambda c: triggers.idle_sweep(c, svc.cfg))
        self.observe_core()
        self.state["pause"] = self.state["p0_active"]
        queued = svc.db.query_one("SELECT COUNT(*) c FROM job WHERE status='queued' AND min_gear<=1")["c"]
        if queued and not self.state["pause"] and svc.cfg.worker.spawn and not self.worker_running():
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
