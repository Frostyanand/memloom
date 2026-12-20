"""A real observer / sleep model for the evals: takes a Gear-2 lease from the owner's Core (priority 20, fully on the GPU,
never from a module that already holds it) and answers prepared work packages through the Core-spawned Ollama worker."""
from __future__ import annotations

import contextlib
import time

from memfab.sched import core_client as cc
from memfab.sched.llm import OllamaClient


@contextlib.contextmanager
def core_llm(model: str, *, num_ctx: int = 16384, core_url: str = "http://127.0.0.1:11440", vram_est_mb: int = 4200):
    """Yield `llm(work) -> dict`. Raises if Core refuses the lease (another module holds the GPU)."""
    core = cc.CoreClient(core_url, timeout=15)
    lease = core.acquire(model, priority=20, num_ctx=num_ctx, cpu_only=False, ram_est_mb=1000, ttl_sec=3600,
                         vram_est_mb=vram_est_mb, preload=True, full_gpu_only=True, timeout=240)
    client = OllamaClient(lease["endpoint_url"])
    stats = {"calls": 0, "seconds": 0.0, "bad_output": 0, "errors": []}

    def hb():
        core.heartbeat(lease["lease_id"])

    def llm(work: dict) -> dict:
        hb()
        t0 = time.perf_counter()
        try:
            res = client.chat_json(model, work["messages"], work["schema"], dict(work["options"]), timeout=work.get("time_limit_sec", 300))
        except Exception as e:                                     # noqa: BLE001 - a bad answer is a data point, not a crash
            stats["bad_output"] += 1
            stats["errors"].append(f"{type(e).__name__}: {str(e)[:200]} | raw={str(getattr(e, 'raw', ''))[:400]!r}…{str(getattr(e, 'raw', ''))[-200:]!r}"
                                   f" | {round(time.perf_counter() - t0)}s")
            return {}
        stats["calls"] += 1
        stats["seconds"] += time.perf_counter() - t0
        return res.data

    llm.stats = stats
    llm.client = client
    try:
        yield llm
    finally:
        client.close()
        core.release(lease["lease_id"])
