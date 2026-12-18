"""REAL-stack tests: the owner's Jarvis Core, Core-spawned Ollama workers, the RTX GPU, the local models and the cloud
router. Nothing here is faked. Opt in with `MEMFAB_LIVE=1`; the GPU tests wait (MEMFAB_LIVE_GPU_WAIT seconds) for the
owner's own modules to let go of the GPU - they never take it from anyone (Gear 2 priority 20 < the app's 70).

Env: MEMFAB_LIVE_CORE (default http://127.0.0.1:11440), MEMFAB_LIVE_GEAR2_MODEL (default qwen3.5:9b), MEMFAB_LIVE_GPU_WAIT.
"""
import os
import time

import pytest

from memfab.sched import core_client as cc

LIVE = os.environ.get("MEMFAB_LIVE") == "1"
CORE_URL = os.environ.get("MEMFAB_LIVE_CORE", "http://127.0.0.1:11440")
GEAR2_MODEL = os.environ.get("MEMFAB_LIVE_GEAR2_MODEL", "qwen3.5:9b")
GPU_WAIT = float(os.environ.get("MEMFAB_LIVE_GPU_WAIT", "0"))
NEED_VRAM_MB = int(os.environ.get("MEMFAB_LIVE_VRAM_MB", "5400"))


def pytest_collection_modifyitems(config, items):
    if LIVE:
        return
    skip = pytest.mark.skip(reason="real-stack tests: set MEMFAB_LIVE=1")
    for it in items:
        if "/live/" in it.nodeid.replace("\\", "/"):
            it.add_marker(skip)


@pytest.fixture(scope="session")
def core():
    c = cc.CoreClient(CORE_URL, timeout=15)
    assert c.reachable(), f"Jarvis Core is not reachable at {CORE_URL}"
    yield c
    for l in c.leases():                                   # never leave a lease of ours behind
        if l.get("module") in ("memory-fabric", "memfab-live-p0"):
            c.release(l["lease_id"])


def others(core):
    return [l for l in core.leases() if l.get("module") not in ("memory-fabric", "memfab-live-p0")]


@pytest.fixture
def gpu(core):
    """Wait until no other module holds a lease and the VRAM is free; fail (never skip) when it never is."""
    t0, why = time.time(), ""
    while True:
        o = others(core)
        free = core.hardware().get("free_vram_mb", 0)
        if not o and free >= NEED_VRAM_MB:
            return core
        why = f"leases={[(l['module'], l.get('model')) for l in o]} free_vram={free} MB"
        if time.time() - t0 >= GPU_WAIT:
            pytest.fail(f"GPU is not free (waited {int(time.time() - t0)}s): {why}")
        time.sleep(10)


@pytest.fixture
def live_svc(tmp_path, core):
    from tests.conftest import Live

    lv = Live(tmp_path)
    cfg = lv.svc.cfg
    cfg.worker.spawn = False
    cfg.models.observer_gear2 = GEAR2_MODEL
    cfg.models.gear2_num_ctx = int(os.environ.get("MEMFAB_LIVE_GEAR2_CTX", "8192"))
    cfg.gear2.model_vram_mb = NEED_VRAM_MB
    cfg.gear2.idle_hold_sec = 0
    cfg.core.heartbeat_sec = 5
    lv.svc.runtime = cc.CoreClient(CORE_URL, timeout=15)
    lv.svc.scheduler.idle_probe = lambda: 9999.0           # the owner is away: tests choose when
    yield lv
    lv.stop()
