"""`python -m memfab.worker` entry: reads its environment, builds the adapters, runs until idle for 300 s."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from memfab import config as cfgmod, paths as pathsmod
from memfab.sched.core_client import CoreClient, LocalRuntime
from memfab.sched.worker import ApiClient, BackoffMonitor, Worker, lower_priority, other_cpu_sampler


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    p = pathsmod.resolve()
    cfg = cfgmod.load_config(p.workspace)
    token = (p.keys_dir / "worker.token").read_text(encoding="utf-8").strip()
    api = ApiClient(os.environ.get("MEMFAB_API_URL") or f"http://127.0.0.1:{cfg.server.port}", token)
    runtime = CoreClient(cfg.core.url) if (cfg.core.enabled and not cfg.core.ollama_url) else LocalRuntime(cfg.core.ollama_url)
    lower_priority()
    w = Worker(api, runtime, cfg, gears=(1, 2, 3))
    w.monitor = BackoffMonitor(other_cpu_sampler(w.own_pids), busy_pct=cfg.worker.cpu_busy_pct,
                               busy_sec=cfg.worker.cpu_busy_sec, resume_pct=cfg.worker.cpu_resume_pct,
                               resume_sec=cfg.worker.cpu_resume_sec)
    try:
        w.run_forever()
    finally:
        w.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
