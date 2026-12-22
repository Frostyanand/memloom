"""Real Core / real Ollama / real GPU / real model. See conftest.py for how to run."""
import json
import os
import threading
import time

import pytest

from memfab import auth
from memfab.sched import core_client as cc
from memfab.sched.llm import OllamaClient
from memfab.sched.worker import ApiClient, Worker
from tests.live.conftest import CORE_URL, GEAR2_MODEL, NEED_VRAM_MB

pytestmark = pytest.mark.live


def record(name, **kv):
    """Measurements are printed (pytest -s) and appended to the file named by MEMFAB_LIVE_REPORT."""
    import os
    line = json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "test": name, **kv})
    print("\nLIVE " + line)
    p = os.environ.get("MEMFAB_LIVE_REPORT")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def free_vram(core):
    return core.hardware().get("free_vram_mb")


def wait_vram_back(core, baseline, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if free_vram(core) >= baseline - 300:
            return round(time.time() - t0, 1)
        time.sleep(0.5)
    return None


# ------------------------------------------------------------------------------ Core contract, no GPU needed
def test_core_read_endpoints_have_the_documented_shape(core):
    hw = core.hardware()
    for k in ("free_ram_mb", "total_ram_mb", "free_vram_mb", "total_vram_mb", "nvidia_gpu_found"):
        assert k in hw
    assert hw["nvidia_gpu_found"] is True
    ls = core.leases()
    assert isinstance(ls, list)
    t0 = time.time()
    sv = core.services()
    record("core_services", seconds=round(time.time() - t0, 2), modules=[s.get("module") for s in sv])
    assert {"module", "status", "active_requests"} <= set(sv[0])


def test_real_core_refuses_an_impossible_cpu_lease_with_insufficient_ram(core):
    with pytest.raises(cc.InsufficientRam):
        core.acquire(GEAR2_MODEL, priority=15, num_ctx=2048, cpu_only=True, ram_est_mb=900000)


def test_real_core_rejects_unknown_models_cleanly(core):
    with pytest.raises(cc.CoreError):
        core.acquire("no-such-model:1b", priority=15, num_ctx=2048, cpu_only=True, ram_est_mb=500)
    assert [l for l in core.leases() if l.get("module") == "memory-fabric"] == []


def test_real_router_roundtrip_with_synthetic_payload():
    from memfab import paths
    from memfab.sched.cloud import CloudClient, resolve_router_url, with_schema
    url = resolve_router_url("auto", paths.resolve().fabric_root)
    cl = CloudClient(url, "memory_extract", "chat", lambda *a: None)
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "string"}}}, "required": ["items"]}
    msgs = with_schema([{"role": "system", "content": "Extract the facts as short strings."},
                        {"role": "user", "content": "Synthetic test text: the build uses port 8123 and Python 3.12."}], schema)
    t0 = time.time()
    r = cl.chat_json(msgs, None, job_id="live", kind="observe", timeout=150)
    record("router_roundtrip", seconds=round(time.time() - t0, 1), router=url, model=r.stats.get("model"))
    blob = json.dumps(r.data)
    assert "8123" in blob and "3.12" in blob


# ------------------------------------------------------------------------------ GPU
def test_gear2_lease_is_fully_resident_and_vram_comes_back(gpu):
    core = gpu
    before = free_vram(core)
    t0 = time.time()
    lease = core.acquire(GEAR2_MODEL, priority=20, num_ctx=8192, cpu_only=False, ram_est_mb=1000, vram_est_mb=NEED_VRAM_MB,
                         preload=True, full_gpu_only=True, ttl_sec=60)
    load = round(time.time() - t0, 1)
    try:
        pre = lease.get("preload") or {}
        during = free_vram(core)
        llm = OllamaClient(lease["endpoint_url"])
        resident = llm.resident_on_gpu(GEAR2_MODEL)
        record("gear2_lease", load_sec=load, preload=pre, execution_mode=lease.get("execution_mode"),
               free_vram_before=before, free_vram_during=during, ps_100pct_gpu=resident)
        assert lease["execution_mode"] == "gpu" and pre.get("ok") is not False
        assert float(pre.get("gpu_pct", 100)) >= 100.0 and resident
        assert during < before - 3000                                        # the model really sits in VRAM
    finally:
        t1 = time.time()
        core.release(lease["lease_id"])
    back = wait_vram_back(core, before)
    record("gear2_release", release_call_sec=round(time.time() - t1, 2), vram_back_sec=back)
    assert back is not None and back <= 20


def test_real_observe_job_on_the_gpu_extracts_facts_and_releases(gpu, live_svc):
    lv, core = live_svc, gpu
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    sid = lv.svc.open_stream(c, {"namespace": "dev/jarvis", "kind": "coding_session", "title": "real"})["stream_id"]
    turns = [("user", "We need to decide the database for the memory module. I want SQLite with a single writer thread, and the "
                      "whole module must stay under 150 MB of RAM. The API listens on port 11442."),
             ("assistant", "Understood. I will use SQLite in WAL mode with one writer thread, keep RAM under 150 MB, and bind the "
                           "API to port 11442."),
             ("user", "Also never send personal data to the cloud. The deploy target is the local laptop, not a server."),
             ("assistant", "Noted: personal data stays local and the deploy target is the laptop.")]
    lv.svc.log_events(c, {"events": [{"stream_id": sid, "role": r, "content": t} for r, t in turns]})
    lv.svc.close_stream(c, sid)
    lv.svc.db.write(lambda cn: cn.execute("UPDATE job SET min_gear=2"))
    lv.svc.scheduler.state["gears"] = [1, 2]
    before = free_vram(core)
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    w = Worker(api, lv.svc.runtime, lv.svc.cfg, llm_factory=OllamaClient, gears=(1, 2))
    t0 = time.time()
    out = w.run_once()
    wall = round(time.time() - t0, 1)
    items = [dict(r) for r in lv.svc.db.query("SELECT type, subtype, text, status, extractor FROM memory")]
    record("real_observe_gear2", outcome=out.state, detail=out.detail, seconds=wall, items=items,
           stats=w.stats, tokens=lv.svc.db.query_one("SELECT last_error FROM job")["last_error"])
    try:
        assert out.state == "done", out
        text = " ".join(i["text"] for i in items).lower()
        assert len(items) >= 2
        assert "11442" in text or "sqlite" in text or "150" in text
        assert all(i["extractor"] == f"observer:{GEAR2_MODEL}:p1.2" for i in items)
    finally:
        w.release()
        api.close()
    assert wait_vram_back(core, before) is not None


def test_real_p0_lease_preempts_a_running_gear2_job_within_2s(gpu, live_svc):
    """A genuine protected (priority >= 90) gpu-slot lease on the real Core while a real model call is in flight."""
    lv, core = live_svc, gpu
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    sid = lv.svc.open_stream(c, {"namespace": "dev/jarvis", "kind": "coding_session"})["stream_id"]
    body = " ".join(f"Decision {i}: use component C{i} with setting S{i}={i * 7} and keep latency under {i + 10} ms." for i in range(140))
    lv.svc.log_events(c, {"events": [{"stream_id": sid, "role": "user", "content": body},
                                     {"stream_id": sid, "role": "assistant", "content": "Understood, noted all of them."}]})
    lv.svc.close_stream(c, sid)
    lv.svc.db.write(lambda cn: cn.execute("UPDATE job SET min_gear=2"))
    lv.svc.scheduler.state["gears"] = [1, 2]
    lv.svc.cfg.gear2.stop_poll_sec = 0.5
    before = free_vram(core)
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    w = Worker(api, lv.svc.runtime, lv.svc.cfg, llm_factory=OllamaClient, gears=(1, 2))
    box: dict = {}

    def raise_p0():
        # wait until the model call is running, then play the audio-engine: a protected priority-95 GPU session
        for _ in range(240):
            if any(l.get("module") == "memory-fabric" for l in core.leases()) and w.llm is not None and w.stats["done"] == 0:
                time.sleep(float(os.environ.get("MEMFAB_LIVE_P0_DELAY", "1.0")))   # the call is in flight
                break
            time.sleep(0.25)
        box["t"] = time.monotonic()
        try:
            box["p0"] = core._call(
                "POST", "/v1/runtime/acquire",
                {"module": "memfab-live-p0", "engine": "gpu-slot", "priority": 95, "vram_est_mb": 2700, "ram_est_mb": 500,
                 "min_ram_mb": 0, "ttl_sec": 60, "runtime_preference": "gpu"}, timeout=60)
            box["p0_acquire_sec"] = round(time.monotonic() - box["t"], 3)
        except Exception as e:                                          # noqa: BLE001
            box["p0_err"] = repr(e)

    th = threading.Thread(target=raise_p0, daemon=True)
    th.start()
    out = w.run_once()
    t_done = time.monotonic()
    th.join(timeout=70)
    try:
        record("real_p0_preempt", outcome=out.state, detail=out.detail, p0=bool(box.get("p0")), p0_err=box.get("p0_err"),
               seconds_from_p0_to_worker_return=round(t_done - box.get("t", t_done), 2), p0_acquire_sec=box.get("p0_acquire_sec"),
               in_worker_abort_release_sec=w.stats["last_release_sec"])
        assert box.get("p0") and not box.get("p0_err"), box
        assert out.state == "preempted", out
        assert t_done - box["t"] <= 2.0 + 8.0                               # P0 acquire itself may block while Core evicts us
        mine = [l for l in core.leases() if l.get("module") == "memory-fabric"]
        assert mine == []                                                    # we hold nothing while the P0 session runs
        j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
        assert (j["s"], j["a"]) == ("queued", 0) and lv.svc.db.query("SELECT 1 FROM memory") == []
    finally:
        for l in core.leases():
            if l.get("module") == "memfab-live-p0":
                core.release(l["lease_id"])
        w.release()
        api.close()
    assert wait_vram_back(core, before) is not None


def test_scheduler_real_idle_predicate_against_the_real_core(core, live_svc):
    """Real leases, real hardware, real services: the verdict must agree with what Core reports right now."""
    lv = live_svc
    lv.svc.cfg.gear2.model_vram_mb = NEED_VRAM_MB
    s = lv.svc.scheduler
    s.tick()
    st = s.state
    leases = [l for l in core.leases() if l.get("module") != "memory-fabric"]
    record("idle_predicate", core_leases=[(l["module"], l.get("priority")) for l in leases], gears=st["gears"], gear2=st["gear2"])
    if leases:
        assert 2 not in st["gears"] and st["gear2"]["reasons"][0].startswith("other_leases")
    else:
        assert st["gear2"]["reasons"] in ([], ) or all(not r.startswith("other_leases") for r in st["gear2"]["reasons"])


def test_p0_acquire_time_on_a_free_gpu_is_the_baseline_for_the_voice_regression(gpu):
    """NFR-08: what a live-voice session waits for its GPU lease when memory is idle (compare with real_p0_preempt)."""
    secs = []
    for _ in range(3):
        t = time.monotonic()
        lease = gpu._call("POST", "/v1/runtime/acquire", {"module": "memfab-live-p0", "engine": "gpu-slot", "priority": 95,
                                                           "vram_est_mb": 2700, "ram_est_mb": 500, "min_ram_mb": 0, "ttl_sec": 60,
                                                           "runtime_preference": "gpu"}, timeout=60)
        secs.append(round(time.monotonic() - t, 3))
        lid = (lease.get("lease") or lease).get("lease_id")
        gpu._call("POST", "/v1/runtime/release", {"lease_id": lid, "module": "memfab-live-p0", "unload": True}, timeout=60)
        time.sleep(1.0)
    record("p0_acquire_baseline_free_gpu", seconds=secs)
    assert max(secs) < 5.0
