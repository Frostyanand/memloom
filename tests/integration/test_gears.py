"""Phase 3: idle predicate, Gear 2 (GPU), pre-emption, Gear 3 (cloud) + egress guard, upgrade pass, audit."""
import json
import random
import re
import threading
import time
from datetime import datetime

import pytest

from memfab import auth, config
from memfab.observer import triggers
from memfab.sched import activity, core_client as cc, idle
from memfab.sched.cloud import CloudClient
from memfab.sched.egress import EgressDenied, PrivateStr, contains_private
from memfab.sched.llm import OllamaClient
from memfab.sched.scheduler import Scheduler, audit_gear2
from memfab.sched.worker import ApiClient, Worker
from memfab.store import jobs as J
from tests.conftest import Live
from tests.fakes.servers import FakeCloudRouter, FakeCore, FakeOllama
from tests.integration.test_observe_loop import good_item, obs

CFG = config.load_config(None, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})


# ------------------------------------------------------------------------------ idle predicate (pure)
def snap(leases=(), services=(), vram=5600.0, user=9999.0, night=False):
    return idle.Snapshot(list(leases), list(services), vram, user, night)


def verdict(s, **kw):
    return idle.evaluate(s, need_vram_mb=5000, margin_mb=500, idle_minutes=10, **kw)


def test_idle_when_everything_quiet():
    v = verdict(snap())
    assert v.idle and v.reasons == []


def test_each_violation_blocks():
    assert "other_leases:image-gen" in verdict(snap(leases=[{"module": "image-gen"}])).reasons[0]
    assert verdict(snap(leases=[{"module": "audio-engine", "protected_p0": True}])).idle is False
    assert verdict(snap(services=[{"module": "cli-bridge", "active_requests": 2}])).idle is False
    assert verdict(snap(vram=5400)).idle is False                       # needs 5000 + 500 margin
    assert verdict(snap(vram=None)).idle is False
    assert verdict(snap(user=300)).reasons == ["user_active"]


def test_own_lease_and_own_requests_are_ignored():
    own = [{"module": "memory-fabric", "actual_vram_mb": 0, "vram_est_mb": 5400, "execution_mode": "gpu"}]   # real Core shape
    v = verdict(snap(leases=own, services=[{"module": "memory-fabric", "active_requests": 1}], vram=300))
    assert v.idle, v.reasons                                            # our own model holds the VRAM
    cpu_own = [{"module": "memory-fabric", "actual_vram_mb": 0}]
    assert verdict(snap(leases=cpu_own, vram=300)).idle is False        # a CPU lease does not excuse missing VRAM


def test_night_window_replaces_user_idle():
    assert verdict(snap(user=3, night=True)).idle
    assert verdict(snap(user=None, night=False)).idle is False          # unknown user activity is not idle


def test_night_window_parsing_and_wrap():
    t = lambda h, m: datetime(2026, 12, 18, h, m)
    assert activity.in_night_window(t(2, 0), "01:30-06:00") and not activity.in_night_window(t(6, 0), "01:30-06:00")
    assert activity.in_night_window(t(23, 30), "23:00-05:00") and activity.in_night_window(t(4, 59), "23:00-05:00")
    assert not activity.in_night_window(t(12, 0), "23:00-05:00")
    assert not activity.in_night_window(t(3, 0), "garbage")


def test_idle_tracker_requires_continuous_hold():
    tr = idle.IdleTracker()
    ok, bad = idle.Verdict(True), idle.Verdict(False, ["x"])
    assert tr.update(ok, 0) == 0 and tr.update(ok, 100) == 100
    assert tr.update(bad, 101) == 0 and tr.update(ok, 102) == 0         # any violation restarts the 120 s hold
    assert tr.update(ok, 230) == 128


# ------------------------------------------------------------------------------ scheduler gears
@pytest.fixture
def lv(tmp_path):
    x = Live(tmp_path)
    x.svc.cfg.worker.spawn = False
    x.svc.cfg.gear2.stop_poll_sec = 0.1
    x.svc.cfg.core.heartbeat_sec = 0
    yield x
    x.stop()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def sched(lv, core, *, user=9999.0):
    lv.svc.runtime = cc.CoreClient(core.url)
    ck, box = Clock(), {"user": user}
    lv.svc.scheduler = Scheduler(lv.svc, clock=ck, idle_probe=lambda: box["user"])
    lv.svc.cfg.sleep.night_window = "03:00-03:01"                      # effectively never night
    return lv.svc.scheduler, ck, box


def test_gear2_opens_only_after_120s_of_continuous_idle(lv):
    core = FakeCore("http://x").start()
    s, ck, _ = sched(lv, core)
    assert s.tick()["gears"] == [1, 3]
    ck.t = 119
    assert 2 not in s.tick()["gears"]
    ck.t = 121
    assert s.tick()["gears"] == [1, 2, 3]
    core.other_leases = [{"lease_id": "X", "module": "image-gen", "protected_p0": False}]
    ck.t = 126
    st = s.tick()
    assert 2 not in st["gears"] and "other_leases:image-gen" in st["gear2"]["reasons"][0]
    core.other_leases = []
    ck.t = 130
    assert 2 not in s.tick()["gears"]                                  # hold restarts from zero
    ck.t = 251
    assert 2 in s.tick()["gears"]
    core.stop()


@pytest.mark.parametrize("what", ["services", "vram", "user", "p0", "core_down"])
def test_gear2_closes_on_each_signal(lv, what):
    core = FakeCore("http://x").start()
    s, ck, box = sched(lv, core)
    s.tick(); ck.t = 130
    assert 2 in s.tick()["gears"]
    ck.t = 160                                                          # past the 10 s / 20 s snapshot caches
    if what == "services":
        core.active_requests = {"cli-bridge": 1}
    elif what == "vram":
        core.free_vram_mb = 1000
    elif what == "user":
        box["user"] = 5.0
    elif what == "p0":
        core.p0 = True
    else:
        core.stop()
    st = s.tick()
    assert 2 not in st["gears"]
    if what == "p0":
        assert st["pause"] is True
    if what != "core_down":
        core.stop()


def test_night_window_allows_gear2_with_active_user(lv):
    core = FakeCore("http://x").start()
    s, ck, box = sched(lv, core, user=2.0)
    lv.svc.cfg.sleep.night_window = "00:00-23:59"
    s.tick(); ck.t = 125
    assert 2 in s.tick()["gears"]
    core.stop()


def test_standalone_runtime_never_gets_gear2_unless_configured(lv):
    lv.svc.runtime = cc.LocalRuntime("http://127.0.0.1:5")
    s = Scheduler(lv.svc, clock=Clock(), idle_probe=lambda: 9999.0)
    s.tick(); s.clock.t = 500
    assert 2 not in s.tick()["gears"]


def test_gear2_recheck_before_every_start_and_audit_log(lv):
    core = FakeCore("http://x").start()
    s, ck, _ = sched(lv, core)
    s.tick(); ck.t = 130; s.tick()
    assert 2 in s.state["gears"]
    core.other_leases = [{"lease_id": "X", "module": "image-gen"}]       # appears BETWEEN ticks
    assert lv.svc.scheduler.gear2_recheck() is False
    assert 2 not in s.state["gears"]
    rep = audit_gear2(lv.svc.paths.logs_dir / "gear.log")
    assert rep["violations"] == []
    core.stop()


def test_audit_detects_a_violation(tmp_path):
    p = tmp_path / "gear.log"
    ok = {"ts": "2026-12-18T01:00:00.000Z", "event": "job_start", "gear": 2, "job_id": "a", "lease_modules": ["memory-fabric"],
          "active_requests": []}
    bad = {"ts": "2026-12-18T02:00:00.000Z", "event": "job_start", "gear": 2, "job_id": "b",
           "lease_modules": ["memory-fabric", "image-gen"], "active_requests": []}
    busy = {"ts": "2026-12-18T03:00:00.000Z", "event": "job_start", "gear": 2, "job_id": "c", "lease_modules": [],
            "active_requests": ["cli-bridge"]}
    g1 = {"ts": "2026-12-18T04:00:00.000Z", "event": "job_start", "gear": 1, "job_id": "d", "lease_modules": ["x"]}
    p.write_text("\n".join(json.dumps(r) for r in (ok, bad, busy, g1)) + "\nnot json\n", encoding="utf-8")
    rep = audit_gear2(p)
    assert rep["jobs_gear2"] == 3 and [v["job_id"] for v in rep["violations"]] == ["b", "c"]
    assert audit_gear2(tmp_path / "missing.log")["violations"] == []


def test_randomised_day_never_starts_gear2_with_other_leases(lv):
    """Log-based stand-in for the 48 h audit: 600 random ticks of a busy machine, a job pulled whenever Gear 2 is open."""
    core = FakeCore("http://x").start()
    s, ck, box = sched(lv, core)
    rnd = random.Random(7)
    for n in range(40):
        lv.svc.db.write(lambda c, n=n: J.enqueue(c, "upgrade", f"u{n}", {"stream_id": "none"}, privacy="normal", priority=30,
                                                   min_gear=2, max_gear=2))
    started = 0
    for i in range(600):
        ck.t += rnd.choice([5, 5, 5, 20])
        core.other_leases = [{"lease_id": "X", "module": "image-gen"}] if rnd.random() < 0.04 else []
        core.active_requests = {"cli-bridge": 1} if rnd.random() < 0.03 else {}
        box["user"] = 3.0 if rnd.random() < 0.03 else 9999.0
        s.tick()
        if 2 in s.state["gears"]:
            if rnd.random() < 0.3:                                      # a module grabs the GPU right after the tick
                core.other_leases = [{"lease_id": "Y", "module": "audio-engine", "protected_p0": False}]
            job = lv.svc.db.write(lambda c: J.lease_next(c, [2], "w"))
            if job and lv.svc.scheduler.gear2_recheck():
                lv.svc.scheduler.note_job_gear(job["job_id"], "upgrade", 2)
                started += 1
            if job:
                lv.svc.db.write(lambda c: J.requeue(c, job["job_id"]))
    rep = audit_gear2(lv.svc.paths.logs_dir / "gear.log")
    print(f"\nAUDIT starts={started} violations={len(rep['violations'])}")
    assert started > 5 and rep["jobs_gear2"] == started and rep["violations"] == []
    core.stop()


# ------------------------------------------------------------------------------ job eligibility for the cloud
@pytest.fixture
def jdb(tmp_path):
    from memfab.store import db as dbm
    dbm.migrate(tmp_path / "j.db")
    d = dbm.Database(tmp_path / "j.db")
    yield d
    d.close()


def test_gear3_only_for_normal_privacy_and_allowed_or_escalated(jdb):
    kinds = ["reflect_project"]
    mk = lambda k, **kw: jdb.write(lambda c: J.enqueue(c, kw.pop("kind"), k, {}, priority=50, **kw))
    mk("a", kind="observe", privacy="normal", min_gear=1)                      # not allowed on the cloud, never failed
    mk("b", kind="reflect_project", privacy="normal", min_gear=1)
    mk("c", kind="observe", privacy="normal", min_gear=3)                      # escalated after local failures
    mk("d", kind="reflect_project", privacy="personal", min_gear=1, max_gear=3)  # privacy beats everything
    got = []
    while True:
        j = jdb.write(lambda c: J.lease_next(c, [3], "w", cloud_kinds=kinds))
        if not j:
            break
        got.append(j["dedupe_key"])
    assert sorted(got) == ["b", "c"]
    assert jdb.write(lambda c: J.lease_next(c, [1], "w")) is not None           # "a" and "d" still run locally


# ------------------------------------------------------------------------------ worker helpers
def seed(lv, text="We must keep the memory module under 150 MB of RAM.", ns="dev/jarvis", close=True):
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    sid = lv.svc.open_stream(c, {"namespace": ns, "kind": "coding_session", "title": "t"})["stream_id"]
    lv.svc.log_events(c, {"events": [{"stream_id": sid, "role": "user", "content": text},
                                     {"stream_id": sid, "role": "assistant", "content": "Understood, noted."}]})
    if close:
        lv.svc.close_stream(c, sid)
    return sid


def mk_worker(lv, core, gears=(1, 2), router=None, **kw):
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    if router is not None:
        lv.svc.cfg.cloud.router_url = router.url
    return Worker(api, cc.CoreClient(core.url), lv.svc.cfg, llm_factory=OllamaClient, gears=gears, **kw), api


def stack(lv, script=None, **core_kw):
    ol = FakeOllama(script).start()
    core = FakeCore(ol.url, **core_kw).start()
    lv.svc.runtime = cc.CoreClient(core.url)
    lv.svc.scheduler.idle_probe = lambda: 9999.0                                # the owner is away
    return ol, core


def force_gear(lv, gear, gears):
    lv.svc.db.write(lambda c: c.execute("UPDATE job SET min_gear=?", (gear,)))
    lv.svc.scheduler.state["gears"] = list(gears)


# ------------------------------------------------------------------------------ Gear 2
def test_gear2_gpu_lease_priority_20_and_residency_verified(lv):
    seed(lv)
    ol, core = stack(lv, lambda m, b: obs(good_item("Decided to keep RAM under 150 MB.", evidence=["e1"])))
    force_gear(lv, 2, [1, 2])
    w, api = mk_worker(lv, core)
    out = w.run_once()
    assert out.state == "done", out
    acq = [r for r in core.requests if r["path"] == "/v1/runtime/acquire"][0]["body"]
    assert acq["priority"] == 20 and acq["runtime_preference"] == "gpu" and acq["require_gpu"] is True
    assert acq["model"] == "qwen3.5:4b" and acq["vram_est_mb"] == lv.svc.cfg.gear2.model_vram_mb
    assert any(r["path"].startswith("/api/generate") for r in ol.requests)       # model loaded for the residency check
    assert any(r["path"].startswith("/api/ps") for r in ol.requests)
    chat = [r for r in ol.requests if r["path"].startswith("/api/chat")][0]["body"]
    assert "num_gpu" not in chat["options"] and chat["options"]["num_ctx"] == lv.svc.cfg.models.gear2_num_ctx
    row = lv.svc.db.query_one("SELECT extractor FROM memory")
    assert row["extractor"] == "observer:qwen3.5:4b:p1.2"
    w.release(); assert core.released == ["L1"]
    ol.stop(); core.stop(); api.close()


def test_gear2_not_fully_on_gpu_falls_back_to_gear1(lv):
    seed(lv)
    ol, core = stack(lv, lambda m, b: obs(good_item("Decided to keep RAM under 150 MB.", evidence=["e1"])))
    ol.gpu_fraction = 0.6                                                      # model split across GPU and CPU
    lv.svc.db.write(lambda c: c.execute("UPDATE job SET min_gear=1"))
    lv.svc.scheduler.state["gears"] = [1, 2]
    lv.svc.cfg.gear2.backlog_tokens_for_observe = -1                            # force the Gear-2 choice for an observe job
    w, api = mk_worker(lv, core)
    out = w.run_once()
    assert out.state == "preempted" and "falling back" in out.detail
    assert core.released == ["L1"]                                             # the GPU lease was handed back
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0)                                   # a fallback is not a failure
    assert 2 not in lv.svc.scheduler.state["gears"]                            # Gear 2 closed immediately
    out = w.run_once()                                                          # same job, now on the CPU
    assert out.state == "done"
    assert lv.svc.db.query_one("SELECT extractor e FROM memory")["e"] == "observer:qwen3.5:2b:p1.2"
    accs = [r["body"]["runtime_preference"] for r in core.requests if r["path"] == "/v1/runtime/acquire"]
    assert accs == ["gpu", "cpu_ram"]
    ol.stop(); core.stop(); api.close()


def test_gear2_trusts_gpu_pct_from_core_when_given(lv):
    seed(lv)
    ol, core = stack(lv, lambda m, b: obs(good_item("Decided to keep RAM under 150 MB.", evidence=["e1"])))
    core.gpu_pct = 100.0
    ol.gpu_fraction = 0.0                                                      # /api/ps would say CPU; Core's number wins
    force_gear(lv, 2, [1, 2])
    w, api = mk_worker(lv, core)
    assert w.run_once().state == "done"
    assert not any(r["path"].startswith("/api/ps") for r in ol.requests)
    ol.stop(); core.stop(); api.close()


def test_gear2_insufficient_vram_blocks_gear2_and_requeues(lv):
    seed(lv)
    ol, core = stack(lv)
    core.acquire_error = (409, {"ok": False, "code": "insufficient_ram", "error": "no vram"})
    force_gear(lv, 2, [1, 2])
    w, api = mk_worker(lv, core)
    assert w.run_once().state == "idle"
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0) and 2 not in lv.svc.scheduler.state["gears"]
    ol.stop(); core.stop(); api.close()


def test_gear2_released_within_2s_of_p0_and_nothing_applied(lv):
    seed(lv)
    ol, core = stack(lv)
    ol.delay = 6.0
    force_gear(lv, 2, [1, 2])
    w, api = mk_worker(lv, core)
    box = {}

    def raise_p0():
        box["t"] = time.monotonic()
        core.p0 = True
    threading.Timer(1.0, raise_p0).start()
    t0 = time.monotonic()
    out = w.run_once()
    assert out.state == "preempted" and out.detail in ("p0", "heartbeat")
    assert core.released and core.release_times[-1] - box["t"] <= 2.0, core.release_times[-1] - box["t"]
    print(f"\nP0 -> GPU lease released after {core.release_times[-1] - box['t']:.3f}s; in-worker abort+release {w.stats['last_release_sec']}s")
    assert time.monotonic() - t0 < 4.0                                          # nowhere near the 6 s model call
    assert core.acquired == {}                                                  # 0 VRAM held after the pre-emption
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0) and lv.svc.db.query("SELECT 1 FROM memory") == []
    ol.stop(); core.stop(); api.close()


def test_gear2_stops_when_another_module_takes_a_lease(lv):
    seed(lv)
    ol, core = stack(lv)
    ol.delay = 6.0
    force_gear(lv, 2, [1, 2])
    w, api = mk_worker(lv, core)
    threading.Timer(0.8, lambda: core.other_leases.append({"lease_id": "Z", "module": "image-gen",
                                                              "protected_p0": False})).start()
    out = w.run_once()
    assert out.state == "preempted" and out.detail == "other_lease"
    assert core.acquired == {}
    ol.stop(); core.stop(); api.close()


def test_gear2_stops_on_api_signal_when_user_returns(lv):
    seed(lv)
    ol, core = stack(lv)
    ol.delay = 6.0
    force_gear(lv, 2, [1, 2])
    w, api = mk_worker(lv, core)
    threading.Timer(0.8, lambda: lv.svc.scheduler.state.update(gears=[1, 3])).start()   # the tick closed Gear 2
    out = w.run_once()
    assert out.state == "preempted" and out.detail == "api_stop" and core.acquired == {}
    ol.stop(); core.stop(); api.close()


def test_gear1_job_released_lease_kept_but_requeued_on_p0(lv):
    seed(lv)
    ol, core = stack(lv)
    ol.delay = 5.0
    w, api = mk_worker(lv, core, gears=(1,))
    threading.Timer(0.6, lambda: setattr(core, "p0", True)).start()
    t0 = time.monotonic()
    assert w.run_once().state == "preempted" and time.monotonic() - t0 < 3.0
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0)
    ol.stop(); core.stop(); api.close()


# ------------------------------------------------------------------------------ Gear 3 + egress guard
def cloud_script(msgs):
    return obs(good_item("Decided to keep RAM under 150 MB.", evidence=["e1"]))


def log_lines(lv):
    p = lv.svc.paths.logs_dir / "egress.log"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_gear3_end_to_end_payload_is_exactly_what_was_approved(lv):
    seed(lv)
    router = FakeCloudRouter(cloud_script).start()
    ol, core = stack(lv)
    force_gear(lv, 3, [1, 2, 3])
    w, api = mk_worker(lv, core, gears=(1, 2, 3), router=router)
    out = w.run_once()
    assert out.state == "done", out
    assert len(router.bodies) == 1 and router.requests[0]["path"] == "/route/memory_extract"
    sent = router.bodies[0]["messages"]
    assert "JSON schema" in sent[-1]["content"] and "[e1|" in sent[1]["content"]
    rec = log_lines(lv)
    assert len(rec) == 1 and rec[0]["decision"] == "allow" and rec[0]["kind"] == "observe"
    from memfab.sched.egress import payload_sha
    assert rec[0]["sha256"] == payload_sha(sent) and rec[0]["bytes"] > 100
    assert "memory module" not in json.dumps(rec)                              # the log holds hashes, never content
    assert lv.svc.db.query_one("SELECT extractor e FROM memory")["e"] == "observer:cloud-memory_extract:p1.2"
    assert core.requests == [] or all(r["path"] != "/v1/runtime/acquire" for r in core.requests)   # no Core lease for cloud
    router.stop(); ol.stop(); core.stop(); api.close()


def test_gear3_fenced_json_and_fallback_slug(lv):
    seed(lv)
    router = FakeCloudRouter(cloud_script, missing_slugs=("memory_extract",))
    router.fence = True
    router.start()
    ol, core = stack(lv)
    force_gear(lv, 3, [1, 2, 3])
    w, api = mk_worker(lv, core, gears=(1, 2, 3), router=router)
    assert w.run_once().state == "done"
    assert [r["path"] for r in router.requests] == ["/route/memory_extract", "/route/chat"]
    router.stop(); ol.stop(); core.stop(); api.close()


def test_gear3_not_used_for_observe_jobs_that_never_failed_locally(lv):
    seed(lv)
    router = FakeCloudRouter(cloud_script).start()
    ol, core = stack(lv)
    lv.svc.scheduler.state["gears"] = [3]                                       # only the cloud is open
    w, api = mk_worker(lv, core, gears=(3,), router=router)
    assert w.run_once().state == "idle" and router.bodies == []
    router.stop(); ol.stop(); core.stop(); api.close()


def test_escalation_ladder_ends_in_the_cloud_for_normal_privacy(lv):
    seed(lv)
    router = FakeCloudRouter(cloud_script).start()
    ol, core = stack(lv, lambda m, b: {"items": [{"type": "fact"}]})            # local models keep failing the schema
    lv.svc.scheduler.state["gears"] = [1, 2, 3]
    lv.svc.db.write(lambda c: c.execute("UPDATE job SET min_gear=1"))
    w, api = mk_worker(lv, core, gears=(1, 2, 3), router=router)
    lv.svc.cfg.gear2.backlog_tokens_for_observe = -1
    states = []
    for _ in range(8):
        o = w.run_once()
        states.append(o.state)
        if o.state == "done":
            break
        lv.svc.scheduler.state["gears"] = [1, 2, 3]
    assert states[-1] == "done", states
    j = lv.svc.db.query_one("SELECT * FROM job")
    assert j["gear_used"] == 3 and len(router.bodies) == 1
    router.stop(); ol.stop(); core.stop(); api.close()


@pytest.mark.parametrize("tamper,reason", [
    ("UPDATE event_index SET filtered_text = filtered_text || ' api_key = sk_live_abcdef1234567890XYZ'", "raw_secret_pattern"),
    ("UPDATE event_index SET privacy='personal'", "event_privacy_personal"),
    ("UPDATE stream SET privacy='personal'", "stream_privacy_personal"),
])
def test_guard_denies_and_nothing_is_sent(lv, tamper, reason):
    seed(lv)
    router = FakeCloudRouter(cloud_script).start()
    ol, core = stack(lv)
    lv.svc.db.write(lambda c: c.execute(tamper))
    force_gear(lv, 3, [1, 2, 3])
    w, api = mk_worker(lv, core, gears=(1, 2, 3), router=router)
    out = w.run_once()
    assert out.state == "failed" and reason in out.detail
    assert router.bodies == [] and router.requests == []
    j = lv.svc.db.query_one("SELECT * FROM job")
    assert j["status"] == "dead" and lv.svc.db.query_one("SELECT COUNT(*) c FROM review_item WHERE kind='dead_letter'")["c"] == 1
    rec = log_lines(lv)
    assert [r["decision"] for r in rec] == ["deny"] and rec[0]["reason"] == reason
    assert "sk_live" not in json.dumps(rec) and "memory module" not in json.dumps(rec)
    assert lv.svc.db.query("SELECT 1 FROM memory") == []
    router.stop(); ol.stop(); core.stop(); api.close()


def test_guard_denial_for_a_job_that_can_still_run_locally_stays_local(lv):
    seed(lv)
    router = FakeCloudRouter(cloud_script).start()
    ol, core = stack(lv)
    lv.svc.cfg.cloud.allowed_job_kinds = ["observe"]                            # cloud is allowed for observe in this setup
    lv.svc.db.write(lambda c: c.execute("UPDATE event_index SET privacy='personal'"))
    lv.svc.scheduler.state["gears"] = [3]
    w, api = mk_worker(lv, core, gears=(3,), router=router)
    assert w.run_once().state == "failed"
    j = lv.svc.db.query_one("SELECT status s, max_gear m, attempts a FROM job")
    assert (j["s"], j["m"]) == ("queued", 2)                                    # never offered to the cloud again
    lv.svc.scheduler.state["gears"] = [1, 3]
    w2, api2 = mk_worker(lv, core, gears=(1, 3), router=router)
    assert w2.run_once().state == "done" and router.bodies == []
    router.stop(); ol.stop(); core.stop(); api.close(); api2.close()


def test_guard_private_job_and_payload_mismatch_directly(lv):
    seed(lv)
    ol, core = stack(lv)
    lv.svc.scheduler.state["gears"] = [1, 2, 3]
    force_gear(lv, 3, [1, 2, 3])
    nxt = lv.svc.next_job([3])
    jid = nxt["job"]["job_id"]
    msgs = nxt["work"]["messages"]
    ok = lv.svc.egress.check(job_id=jid, kind="observe", messages=msgs)
    assert ok["bytes"] > 0
    with pytest.raises(EgressDenied) as e:
        lv.svc.egress.check(job_id=jid, kind="observe", messages=msgs + [{"role": "user", "content": "extra"}])
    assert e.value.reason == "payload_differs_from_prepared_slice"
    lv.svc.db.write(lambda c: c.execute("UPDATE job SET privacy='private' WHERE job_id=?", (jid,)))
    with pytest.raises(EgressDenied) as e:
        lv.svc.egress.check(job_id=jid, kind="observe", messages=msgs)
    assert e.value.reason == "job_privacy_private"
    with pytest.raises(EgressDenied) as e:
        lv.svc.egress.check(job_id="nope", kind="observe", messages=msgs)
    assert e.value.reason == "unknown_job"
    ol.stop(); core.stop()


def test_egress_endpoint_is_worker_only(lv):
    import httpx
    tok = lv.svc.first_run_tokens
    r = httpx.post(lv.url + "/internal/v1/egress/check", json={}, headers={"Authorization": f"Bearer {tok['Portable_Agentic-dev-kit']}"})
    assert r.status_code == 403


def test_cloud_client_refuses_private_str_before_asking_the_guard(lv):
    router = FakeCloudRouter(cloud_script).start()
    asked = []
    cl = CloudClient(router.url, "memory_extract", "chat", lambda *a: asked.append(a))
    secret = PrivateStr("my therapist said I should stop avoiding my brother")
    for msgs in ([{"role": "user", "content": secret}],
                 [{"role": "user", "content": {"nested": [secret]}}],
                 [{"role": "user", "content": f"prefix {secret}"}]):
        if isinstance(msgs[0]["content"], str) and not isinstance(msgs[0]["content"], PrivateStr):
            assert contains_private(msgs) is False                             # str concatenation drops the marker...
            continue
        with pytest.raises(EgressDenied):
            cl.chat_json(msgs, None, job_id="j", kind="observe", timeout=5)
    assert asked == [] and router.bodies == []
    router.stop()


def test_f_string_with_private_value_is_caught_by_the_registry_fixture(lv):
    """The marker is lost on concatenation, which is why the autouse fixture also scans stored bodies for the VALUES."""
    from memfab.sched import egress
    PrivateStr("a deeply personal sentence about my family")
    assert "a deeply personal sentence about my family" in egress.registry()


def test_cloud_router_errors_map_to_llm_errors(lv):
    from memfab.sched.llm import LlmBadOutput, LlmError
    router = FakeCloudRouter(lambda m: "definitely not json").start()
    cl = CloudClient(router.url, "memory_extract", "chat", lambda *a: None)
    with pytest.raises(LlmBadOutput):
        cl.chat_json([{"role": "user", "content": "hi"}], None, job_id="j", kind="observe", timeout=5)
    router.script = lambda m: RuntimeError("boom")
    with pytest.raises(LlmError):
        cl.chat_json([{"role": "user", "content": "hi"}], None, job_id="j", kind="observe", timeout=5)
    router.stop()
    with pytest.raises(LlmError):
        cl.chat_json([{"role": "user", "content": "hi"}], None, job_id="j", kind="observe", timeout=1)


# ------------------------------------------------------------------------------ PRIV leakage suite
def test_priv_suite_nothing_personal_or_secret_reaches_the_router(lv):
    """Mixed workload: normal, personal, private, secret-bearing and vault-ish streams, every job allowed to try Gear 3.
    The router must see only the normal ones, and none of the sentinel strings."""
    sentinels = {"personal": "SENTINEL-PERSONAL-grandmother-hospital", "secret": "SENTINEL-SECRET-token-xyz",
                 "private": "SENTINEL-PRIVATE-diary-entry"}
    router = FakeCloudRouter(cloud_script).start()
    ol, core = stack(lv)
    c = auth.Client("master", ["*"], ["*"], user_facing=True, can_admin=True)
    mk = lambda ns, text: _stream(lv, c, ns, text)
    normal = [mk("dev/jarvis", f"We decided to use plan {i} for the exporter.") for i in range(3)]
    mk("life", f"{sentinels['personal']} is why I was stressed.")
    mk("dev/jarvis", f"deploy with api_key = sk_live_{sentinels['secret']}1234567890")
    sid_private = _stream(lv, c, "dev/jarvis", f"{sentinels['private']} should stay home")
    lv.svc.db.write(lambda cn: cn.execute("UPDATE event_index SET privacy='private' WHERE stream_id=?", (sid_private,)))
    cloud_ok = lv.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE privacy='normal'")["c"]
    lv.svc.db.write(lambda cn: cn.execute("UPDATE job SET min_gear=3, max_gear=3"))      # worst case: everything wants the cloud
    lv.svc.scheduler.state["gears"] = [3]
    w, api = mk_worker(lv, core, gears=(3,), router=router)
    for _ in range(40):
        if w.run_once().state == "idle":
            break
    blob = router.all_text()
    for s in sentinels.values():
        assert s not in blob, s
    assert "sk_live" not in blob
    assert len(router.bodies) <= cloud_ok
    for r in log_lines(lv):
        assert "SENTINEL" not in json.dumps(r)
    router.stop(); ol.stop(); core.stop(); api.close()


def _stream(lv, client, ns, text):
    sid = lv.svc.open_stream(client, {"namespace": ns, "kind": "coding_session" if ns.startswith("dev") else "chat",
                                      "title": "t"})["stream_id"]
    lv.svc.log_events(client, {"events": [{"stream_id": sid, "role": "user", "content": text},
                                          {"stream_id": sid, "role": "assistant", "content": "ok noted"}]})
    lv.svc.close_stream(client, sid)
    return sid


# ------------------------------------------------------------------------------ upgrade pass
def test_nightly_upgrades_cap_order_and_privacy(lv):
    c = auth.Client("master", ["*"], ["*"], user_facing=True, can_admin=True)
    sids = []
    for i in range(5):
        sids.append(_stream(lv, c, "dev/jarvis", f"decision number {i}"))
    lv.svc.db.write(lambda cn: cn.execute("UPDATE job SET status='done'"))
    lv.svc.db.write(lambda cn: cn.execute("UPDATE stream SET observed_seq=last_seq, upgraded_seq=0"))
    lv.svc.db.write(lambda cn: cn.execute("UPDATE stream SET privacy='private' WHERE stream_id=?", (sids[0],)))
    lv.svc.cfg.upgrade.max_per_night = 3
    assert lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg)) == 3
    ups = lv.svc.db.query("SELECT * FROM job WHERE kind='upgrade'")
    assert len(ups) == 3 and all(u["min_gear"] == 2 and u["max_gear"] == 2 and u["priority"] == 30 for u in ups)
    assert lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg)) == 0       # cap reached for the day
    lv.svc.cfg.upgrade.max_per_night = 99
    assert lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg)) == 2       # the 2 remaining streams; no duplicates
    assert lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg)) == 0
    # Phase 5: private streams are upgraded too (in the vault), but only ever locally: privacy private, Gear 2 only, never a cloud job
    priv = [dict(u) for u in lv.svc.db.query("SELECT * FROM job WHERE kind='upgrade'")
            if json.loads(u["payload_json"])["stream_id"] == sids[0]]
    assert len(priv) == 1 and priv[0]["privacy"] == "private" and priv[0]["max_gear"] == 2


def test_upgrade_cloud_only_when_owner_opts_in(lv):
    c = auth.Client("master", ["*"], ["*"], user_facing=True, can_admin=True)
    sid = _stream(lv, c, "dev/jarvis", "something decided here")
    lv.svc.db.write(lambda cn: cn.execute("UPDATE job SET status='done'"))
    lv.svc.db.write(lambda cn: cn.execute("UPDATE stream SET observed_seq=last_seq"))
    lv.svc.cfg.cloud.upgrade_on_cloud = True
    lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg))
    assert lv.svc.db.query_one("SELECT max_gear m FROM job WHERE kind='upgrade'")["m"] == 3


def _run_all(w, limit=40):
    for _ in range(limit):
        if w.run_once().state in ("idle", "paused"):
            return
    raise AssertionError("worker did not drain")


def test_upgrade_pass_reinforces_adds_and_disputes(lv):
    sid = seed(lv, "We use port 8000 for the API. Use SQLite. The deploy target is staging.", close=True)
    ol, core = stack(lv)
    # --- Gear 1 observation (weak model): one correct item, one WRONG item for the same slot
    ol.script = lambda m, b: obs(
        good_item("The API port is 8000.", evidence=["e1"], subject="API", predicate="port", object="8000"),
        good_item("The deploy target is production.", evidence=["e1"], subject="deploy", predicate="target", object="production"))
    w, api = mk_worker(lv, core, gears=(1,))
    assert w.run_once().state == "done"
    before = lv.svc.db.query_one("SELECT observed_seq o, upgraded_seq u FROM stream")
    assert before["u"] == 0
    # --- upgrade job via the nightly enqueue
    lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg))
    up = lv.svc.db.query_one("SELECT * FROM job WHERE kind='upgrade'")
    assert up["min_gear"] == 2 and up["dedupe_key"].startswith(f"upgrade:{sid}:1-")
    ol.script = lambda m, b: obs(
        good_item("The API port is 8000.", evidence=["e1"], subject="API", predicate="port", object="8000"),
        good_item("The deploy target is staging.", evidence=["e1"], subject="deploy", predicate="target", object="staging"),
        good_item("The project uses SQLite.", evidence=["e1"]))
    lv.svc.scheduler.state["gears"] = [1, 2]
    w2, api2 = mk_worker(lv, core, gears=(1, 2))
    assert w2.run_once().state == "done"
    rows = {r["text"]: r for r in lv.svc.db.query("SELECT * FROM memory")}
    port = rows["The API port is 8000."]
    assert port["confidence"] >= 0.85 and port["status"] == "active"           # corroborated by the stronger model
    wrong = rows["The deploy target is production."]
    assert wrong["status"] == "disputed"                                       # same slot, different object -> for the fidelity job
    assert rows["The deploy target is staging."]["status"] == "active"
    assert "The project uses SQLite." in rows                                  # new items are added normally
    assert lv.svc.db.query_one("SELECT COUNT(*) c FROM review_item WHERE kind='conflict'")["c"] >= 1
    st = lv.svc.db.query_one("SELECT observed_seq o, upgraded_seq u, last_seq l FROM stream")
    assert st["o"] == before["o"] and st["u"] == st["o"]                       # the observe cursor never moves backwards/forwards
    assert lv.svc.db.query_one("SELECT status s FROM job WHERE kind='upgrade'")["s"] == "done"
    assert lv.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE kind='upgrade' AND status<>'done'")["c"] == 0
    ol.stop(); core.stop(); api.close(); api2.close()


def test_upgrade_does_not_touch_events_already_upgraded_and_is_not_requeued(lv):
    seed(lv, "We use port 8000.")
    ol, core = stack(lv, lambda m, b: obs(good_item("The API port is 8000.", evidence=["e1"])))
    w, api = mk_worker(lv, core, gears=(1,))
    w.run_once()
    lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg))
    lv.svc.scheduler.state["gears"] = [1, 2]
    w2, api2 = mk_worker(lv, core, gears=(1, 2))
    assert w2.run_once().state == "done"
    assert lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg)) == 0      # nothing left to upgrade
    assert w2.run_once().state == "idle"
    ol.stop(); core.stop(); api.close(); api2.close()


# ------------------------------------------------------------------------------ EXT key-item recall after the upgrade pass
def test_ext_key_item_recall_after_upgrade_pass(lv):
    """Scripted models: Gear 1 finds ~65 % of the facts in a stream, Gear 2 finds all of them.
    Recall of the gold facts must reach >= 0.92 after the nightly upgrade pass (plan exit gate 3)."""
    rnd = random.Random(11)
    gold: list[str] = []
    streams = {}
    c = auth.Client("master", ["*"], ["*"], user_facing=True, can_admin=True)
    for n in range(20):
        facts = [f"Component Q{n}x{k} uses setting W{n}{k} with value {rnd.randint(100, 999)}" for k in range(3)]
        text = ". ".join(facts)
        sid = _stream(lv, c, "dev/jarvis", text)
        streams[sid] = facts
        gold += facts
    ol, core = stack(lv)

    def stream_of(msgs):
        body = msgs[1]["content"]
        return [f for f in sum(streams.values(), []) if f in body]

    weak = lambda m, b: obs(*[good_item(f + ".", evidence=["e1"]) for f in stream_of(m)[:2] if rnd.random() < 0.65])
    strong = lambda m, b: obs(*[good_item(f + ".", evidence=["e1"]) for f in stream_of(m)])
    ol.script = weak
    w, api = mk_worker(lv, core, gears=(1,))
    _run_all(w)

    def recall():
        texts = [r["text"] for r in lv.svc.db.query("SELECT text FROM memory WHERE status IN ('active','tentative')")]
        return sum(any(g in t for t in texts) for g in gold) / len(gold)

    r1 = recall()
    assert r1 < 0.8
    lv.svc.cfg.upgrade.max_per_night = 50
    lv.svc.db.write(lambda cn: triggers.nightly_upgrades(cn, lv.svc.cfg))
    ol.script = strong
    lv.svc.scheduler.state["gears"] = [1, 2]
    w2, api2 = mk_worker(lv, core, gears=(1, 2))
    _run_all(w2, 80)
    r2 = recall()
    print(f"\nEXT recall before={r1:.3f} after={r2:.3f} gold={len(gold)}")
    assert r2 >= 0.92, (r1, r2)
    ol.stop(); core.stop(); api.close(); api2.close()


# ------------------------------------------------------------------------------ PRE: pre-emption fuzz
@pytest.mark.slow
def test_pre_fuzz_100_random_preemptions_no_dup_no_loss(lv):
    """100 pre-emptions at random moments (P0, another module's lease, the user returning) at Gear 1 or Gear 2, then the
    queue is drained: no duplicated items, no lost slices, every job eventually done, no attempt ever consumed."""
    rnd = random.Random(2026)
    N = 100
    c = auth.Client("master", ["*"], ["*"], user_facing=True, can_admin=True)
    for n in range(N):
        _stream(lv, c, "dev/jarvis", f"Decision ZQ{n:03d}: adopt design alpha for module {n}")

    def script(msgs, body):
        m = re.search(r"ZQ(\d{3})", msgs[1]["content"])
        return obs(good_item(f"Decision ZQ{m.group(1)} adopt design alpha.", evidence=["e1"]))
    ol, core = stack(lv, script)
    ol.delay = 0.6
    lv.svc.cfg.gear2.backlog_tokens_for_observe = -1                             # observe jobs use Gear 2 when it is open
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    by_reason: dict[str, int] = {}
    by_gear = {1: 0, 2: 0}
    trials = 0
    while sum(by_reason.values()) < 100 and trials < 300:
        trials += 1
        gear2 = rnd.random() < 0.5
        lv.svc.scheduler.state.update(gears=[1, 2] if gear2 else [1], pause=False)
        w = Worker(api, cc.CoreClient(core.url), lv.svc.cfg, llm_factory=OllamaClient, gears=(1, 2))
        kind = rnd.choice(["p0", "other", "user"]) if gear2 else "p0"

        def hit(kind=kind):
            if kind == "p0":
                core.p0 = True
            elif kind == "other":
                core.other_leases.append({"lease_id": "Z", "module": "image-gen"})
            else:
                lv.svc.scheduler.state.update(gears=[1, 3])
        threading.Timer(rnd.uniform(0.1, 0.4), hit).start()
        out = w.run_once()
        if out.state == "preempted":
            by_reason[out.detail] = by_reason.get(out.detail, 0) + 1
            by_gear[2 if gear2 else 1] += 1
        core.p0 = False
        core.other_leases.clear()
        w.release()
    assert sum(by_reason.values()) >= 100, (trials, by_reason)
    assert by_gear[1] > 20 and by_gear[2] > 20, by_gear                          # both gears were exercised
    assert core.acquired == {}                                                   # nothing left holding a lease
    ol.delay = 0.0
    lv.svc.scheduler.state.update(gears=[1], pause=False)
    w = Worker(api, cc.CoreClient(core.url), lv.svc.cfg, llm_factory=OllamaClient, gears=(1,))
    _run_all(w, 400)
    jobs = lv.svc.db.query("SELECT kind, status, attempts, dedupe_key FROM job")
    assert len(jobs) == N and all(j["status"] == "done" for j in jobs), [(j["kind"], j["dedupe_key"]) for j in jobs if j["kind"] != "observe"]
    assert all(j["attempts"] == 0 for j in jobs)                                 # pre-emption never costs an attempt
    texts = [r["text"] for r in lv.svc.db.query("SELECT text FROM memory")]
    assert len(texts) == N and len(set(texts)) == N                              # 0 duplicated, 0 lost items
    assert lv.svc.db.query_one("SELECT COUNT(*) c FROM stream WHERE observed_seq<>last_seq")["c"] == 0   # 0 lost slices
    ol.stop(); core.stop(); api.close()


# ------------------------------------------------------------------------------ health + CLI audit
def test_health_reports_gear2_state_and_reasons(lv):
    core = FakeCore("http://x").start()
    s, ck, box = sched(lv, core, user=5.0)
    s.tick()
    h = lv.svc.health()
    assert 2 not in h["gear_available"] and h["gear2"]["reasons"] == ["user_active"]
    core.stop()


def test_cli_audit_exit_codes(tmp_path, capsys):
    from memfab import cli
    ws = tmp_path / "ws"
    assert cli.main(["--workspace", str(ws), "audit", "gear2"]) == 0
    logs = ws / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "gear.log").write_text(json.dumps({"ts": "2999-01-01T00:00:00.000Z", "event": "job_start", "gear": 2, "job_id": "x",
                                               "lease_modules": ["image-gen"], "active_requests": []}) + "\n", encoding="utf-8")
    (logs / "egress.log").write_text(json.dumps({"decision": "allow"}) + "\n" + json.dumps({"decision": "deny", "reason": "r"}) + "\n",
                                     encoding="utf-8")
    assert cli.main(["--workspace", str(ws), "audit", "gear2", "--hours", "100000"]) == 1
    capsys.readouterr()
    assert cli.main(["--workspace", str(ws), "audit", "egress"]) == 0
    assert json.loads(capsys.readouterr().out) == {"allowed": 1, "denied": 1, "deny_reasons": {"r": 1}}
