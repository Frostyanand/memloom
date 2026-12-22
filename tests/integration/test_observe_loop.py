"""Jobs, triggers, observer service, worker (fake Ollama + fake Core) end to end."""
import json
import threading
import time

import pytest

from memfab import auth, config, timeutil
from memfab.observer import slicer, triggers, schema as sch
from memfab.sched import core_client as cc
from memfab.sched.llm import OllamaClient
from memfab.sched.worker import ApiClient, BackoffMonitor, Worker
from memfab.store import jobs as J
from tests.conftest import Http, Live
from tests.fakes.servers import FakeCore, FakeOllama

CFG = config.load_config(None, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})


def good_item(text, evidence=("e1",), **kw):
    d = dict(type="fact", subtype="decision", text=text, verbatim=None, subject=None, predicate=None, object=None,
             entities=[], importance=0.8, criticality=0.0, emotion_label=None, valence=None, arousal=None,
             sensitivity="normal", closure_status=None, valid_from=None, referenced_date=None, about_user_life=False,
             tentative=False, supersedes=[], tags=[], cues=[], evidence=list(evidence))
    d.update(kw)
    return d


def obs(*items, gist="s"):
    return {"noop": not items, "stream_gist": gist, "items": list(items), "ledger_ops": [], "tag_proposals": []}


# ------------------------------------------------------------------------------ job queue (unit-ish)
@pytest.fixture
def jdb(tmp_path):
    from memfab.store import db as dbm
    dbm.migrate(tmp_path / "j.db")
    d = dbm.Database(tmp_path / "j.db")
    yield d
    d.close()


def test_enqueue_dedupe_and_priority_order(jdb):
    a = jdb.write(lambda c: J.enqueue(c, "observe", "k1", {"x": 1}, privacy="normal", priority=40))
    assert jdb.write(lambda c: J.enqueue(c, "observe", "k1", {"x": 1}, privacy="normal", priority=40)) is None
    b = jdb.write(lambda c: J.enqueue(c, "observe", "k2", {"x": 2}, privacy="normal", priority=80))
    got = jdb.write(lambda c: J.lease_next(c, [1], "w"))
    assert got["job_id"] == b and got["status"] == "leased"
    assert jdb.write(lambda c: J.lease_next(c, [1], "w"))["job_id"] == a
    assert jdb.write(lambda c: J.lease_next(c, [1], "w")) is None


def test_gear_eligibility(jdb):
    jdb.write(lambda c: J.enqueue(c, "observe", "g2", {}, privacy="normal", priority=50, min_gear=2, max_gear=3))
    assert jdb.write(lambda c: J.lease_next(c, [1], "w")) is None
    assert jdb.write(lambda c: J.lease_next(c, [1, 2], "w")) is not None


def test_lease_expiry_requeues_without_counting_attempt(jdb):
    jid = jdb.write(lambda c: J.enqueue(c, "observe", "k", {}, privacy="normal", priority=50))
    jdb.write(lambda c: J.lease_next(c, [1], "w", lease_sec=-5))
    assert jdb.write(J.expire_leases) == 1
    row = jdb.query_one("SELECT status, attempts FROM job WHERE job_id=?", (jid,))
    assert (row["status"], row["attempts"]) == ("queued", 0)


def test_escalation_ladder_normal_privacy(jdb):
    jid = jdb.write(lambda c: J.enqueue(c, "observe", "k", {}, privacy="normal", priority=50))
    def f(g, **kw):
        jdb.write(lambda c: J.lease_next(c, [g], "w"))
        return jdb.write(lambda c: J.fail(c, jid, "boom", gear=g, cfg=CFG, **kw))
    assert f(1) == "queued" and jdb.query_one("SELECT min_gear m FROM job")["m"] == 1
    assert f(1) == "queued" and jdb.query_one("SELECT min_gear m FROM job")["m"] == 2     # max_attempts_local = 2
    assert f(2) == "queued" and jdb.query_one("SELECT min_gear m FROM job")["m"] == 2
    assert f(2) == "queued" and jdb.query_one("SELECT min_gear m FROM job")["m"] == 3     # normal -> cloud
    assert f(3) == "queued"
    assert f(3) == "dead"
    assert jdb.query_one("SELECT COUNT(*) c FROM review_item WHERE kind='dead_letter'")["c"] == 1


def test_escalation_private_goes_dead_after_gear2(jdb):
    jid = jdb.write(lambda c: J.enqueue(c, "observe", "k", {}, privacy="personal", priority=50, max_gear=2))
    for g in (1, 1, 2, 2):
        jdb.write(lambda c: J.lease_next(c, [g], "w"))
        st = jdb.write(lambda c: J.fail(c, jid, "x", gear=g, cfg=CFG))
    assert st == "dead"


def test_timeout_halves_slice_once_and_requeue_is_free(jdb):
    jid = jdb.write(lambda c: J.enqueue(c, "observe", "k", {"stream_id": "s"}, privacy="normal", priority=50))
    jdb.write(lambda c: J.lease_next(c, [1], "w"))
    jdb.write(lambda c: J.fail(c, jid, "t", gear=1, cfg=CFG, timeout=True))
    assert J.payload(jdb.query_one("SELECT * FROM job"))["_slice_scale"] == 0.5
    jdb.write(lambda c: J.lease_next(c, [1], "w"))
    jdb.write(lambda c: J.requeue(c, jid))
    assert jdb.query_one("SELECT attempts a, status s FROM job")["a"] == 1


# ------------------------------------------------------------------------------ triggers + slicer
@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path)
    yield x
    x.close()


def open_stream(h, ns="dev/jarvis", kind="coding_session", **kw):
    return h.req("POST", "/v1/streams", json={"namespace": ns, "kind": kind, **kw}).json()["stream_id"]


def log(h, sid, role, content, **kw):
    r = h.req("POST", "/v1/events", json={"stream_id": sid, "role": role, "content": content, **kw})
    assert r.status_code == 202, r.text
    return r.json()["results"][0]


def queued(h):
    return h.svc.db.query("SELECT * FROM job WHERE kind='observe' ORDER BY created_at")


def test_threshold_trigger_enqueues_one_growing_job(h):
    sid = open_stream(h)
    h.svc.cfg.observer.trigger_tokens = 60
    log(h, sid, "user", "short message")
    assert queued(h) == []
    for i in range(6):
        log(h, sid, "assistant", f"This is a longer assistant message number {i} with enough words to count. " * 2)
    jobs = queued(h)
    assert len(jobs) == 1
    p = json.loads(jobs[0]["payload_json"])
    assert p["stream_id"] == sid and p["from_seq"] == 1 and p["to_seq"] == 7 and jobs[0]["priority"] == 50
    assert jobs[0]["max_gear"] == 3


def test_close_and_checkpoint_priorities_and_private_gear_cap(h):
    sid = open_stream(h)
    log(h, sid, "user", "Please build the thing.")
    assert queued(h) == []                               # below threshold
    h.req("POST", f"/v1/streams/{sid}/close", json={"status": "closed"})
    j = queued(h)
    assert len(j) == 1 and j[0]["priority"] == 70
    life = open_stream(h, ns="life", kind="chat") if False else None
    # personal namespace -> max_gear 2
    r = h.req("POST", "/v1/streams", who="master", json={"namespace": "life", "kind": "chat"})
    lsid = r.json()["stream_id"]
    h.req("POST", "/v1/events", who="master", json={"stream_id": lsid, "role": "user", "content": "I have an exam on Tuesday"})
    h.req("POST", f"/v1/streams/{lsid}/close", who="master", json={"status": "closed"})
    pj = h.svc.db.query_one("SELECT * FROM job WHERE json_extract(payload_json,'$.stream_id')=?", (lsid,))
    assert pj["privacy"] == "personal" and pj["max_gear"] == 2


def test_checkpoint_triggers_priority_80(h):
    h.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "T", "task_id": "tk_a"})
    sid = open_stream(h, task_id="tk_a")
    log(h, sid, "user", "start work")
    r = h.req("POST", "/v1/tasks/tk_a/checkpoint", json={"stream_id": sid, "note": "pause"})
    assert r.status_code == 200
    assert [j["priority"] for j in queued(h)] == [80]


def test_idle_sweep(h):
    sid = open_stream(h)
    log(h, sid, "user", "word " * 800)
    assert queued(h) == []
    h.svc.db.write(lambda c: c.execute("UPDATE event_index SET ts='2026-12-18T00:00:00.000Z'"))
    assert h.svc.db.write(lambda c: triggers.idle_sweep(c, h.svc.cfg)) == 1
    assert queued(h)[0]["priority"] == 40


def test_incognito_streams_never_observed(h):
    sid = open_stream(h, incognito=True)
    log(h, sid, "user", "secret plans " * 400)
    h.req("POST", f"/v1/streams/{sid}/close", json={"status": "closed"})
    assert queued(h) == []


def test_slicer_boundaries_and_ids(h):
    sid = open_stream(h)
    log(h, sid, "user", "Goal: build the exporter.")
    for i in range(6):
        log(h, sid, "tool_call", "", meta={"tool_name": "shell", "tool_call_id": f"c{i}", "args": {"command": f"echo {i}"}})
        log(h, sid, "tool_result", "out " * 60, meta={"tool_name": "shell", "tool_call_id": f"c{i}", "exit_code": 0})
    log(h, sid, "assistant", "All six steps done.")
    conn = h.svc.db.read()
    full = slicer.build_slice(conn, sid, max_tokens=10_000, cfg=h.svc.cfg)
    assert not full.remaining and full.to_seq == 14 and list(full.ids)[:2] == ["e1", "e2"]
    small = slicer.build_slice(conn, sid, max_tokens=150, cfg=h.svc.cfg)
    assert small.remaining
    last = small.event_rows[-1]
    nxt = conn.execute("SELECT role FROM event_index WHERE stream_id=? AND seq=?", (sid, last["seq"] + 1)).fetchone()
    assert last["role"] == "tool_result" and nxt["role"] == "tool_call"        # cut after a completed tool chain
    msgs = slicer.build_messages(full)
    assert msgs[0]["role"] == "system" and "Memory Observer" in msgs[0]["content"] and "CODING SESSIONS" in msgs[0]["content"]
    assert "[e1|" in msgs[1]["content"] and "<stream_info>" in msgs[1]["content"] and "<allowed_tags>" in msgs[1]["content"]
    assert "tech/python" in msgs[1]["content"]


def test_slicer_header_has_task_ledger_and_recent_observations(h):
    h.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Export", "task_id": "tk_b", "intent": "ship exporter",
                                    "plan": ["Design", "Build"]})
    sid = open_stream(h, task_id="tk_b")
    log(h, sid, "user", "first")
    h.svc.db.write(lambda c: __import__("memfab.store.memory", fromlist=["x"]).insert_item(
        c, namespace="dev/jarvis", type="fact", subtype="decision", text="Decided to export CSV only.", importance=0.8,
        trust="S0", privacy="normal", source_module="t", extractor="t", stream_id=sid, task_id="tk_b"))
    log(h, sid, "assistant", "second")
    sl = slicer.build_slice(h.svc.db.read(), sid, max_tokens=5000, cfg=h.svc.cfg)
    assert "[TASK tk_b · Export" in sl.header and "ship exporter" in sl.header
    assert "o1: Decided to export CSV only." in sl.header and sl.obs_map == {"o1": sl.obs_map["o1"]}


# ------------------------------------------------------------------------------ worker end to end
@pytest.fixture
def lv(tmp_path):
    x = Live(tmp_path)
    x.svc.cfg.worker.spawn = False
    yield x
    x.stop()


def seed_session(lv):
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    sid = lv.svc.open_stream(c, {"namespace": "dev/jarvis", "kind": "coding_session", "title": "t"})["stream_id"]
    lv.svc.log_events(c, {"events": [
        {"stream_id": sid, "role": "user", "content": "We must keep the memory module under 150 MB of RAM."},
        {"stream_id": sid, "role": "assistant", "content": "Understood. I will use SQLite with a single writer."},
    ]})
    lv.svc.close_stream(c, sid)
    return sid


def mk_worker(lv, ollama, core, **kw):
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    return Worker(api, cc.CoreClient(core.url), lv.svc.cfg, llm_factory=OllamaClient, **kw), api


def test_worker_processes_job_and_stores_items(lv):
    sid = seed_session(lv)
    seen = {}

    def script(messages, body):
        seen["body"] = body
        return obs(good_item("The memory module must stay under 150 MB of RAM.", subtype="constraint", evidence=["e1"],
                             verbatim="keep the memory module under 150 MB of RAM"),
                   good_item("Decided to use SQLite with a single writer thread.", evidence=["e2"]))
    ol = FakeOllama(script).start()
    core = FakeCore(ol.url).start()
    lv.svc.scheduler.state["gears"] = [1]
    w, api = mk_worker(lv, ol, core)
    out = w.run_once()
    assert out.state == "done", out
    rows = {r["subtype"]: r for r in lv.svc.db.query("SELECT * FROM memory")}
    assert rows["constraint"]["trust"] == "S0" and rows["constraint"]["status"] == "active"
    assert rows["constraint"]["verbatim"] == "keep the memory module under 150 MB of RAM"
    assert rows["decision"]["trust"] == "S2" and rows["decision"]["extractor"] == "observer:qwen3.5:2b:p1.3"
    assert lv.svc.db.query_one("SELECT status FROM job")["status"] == "done"
    assert lv.svc.db.query_one("SELECT observed_seq o FROM stream")["o"] == 2
    # request details: JSON schema + CPU only options
    b = seen["body"]
    assert b["options"]["num_gpu"] == 0 and b["options"]["num_thread"] >= 1 and b["think"] is False
    assert b["format"]["required"][0] == "noop" and b["messages"][0]["role"] == "system"
    # lease: acquired once as CPU-only, priority 15
    acq = [r for r in core.requests if r["path"] == "/v1/runtime/acquire"][0]["body"]
    assert acq["runtime_preference"] == "cpu_ram" and acq["priority"] == 15 and acq["module"] == "memory-fabric"
    assert w.run_once().state == "idle"
    w.release()
    assert core.released == ["L1"]
    ol.stop(); core.stop(); api.close()


def test_schema_failure_counts_attempt_and_escalates(lv):
    seed_session(lv)
    ol = FakeOllama(lambda m, b: {"items": [{"type": "fact"}]}).start()
    core = FakeCore(ol.url).start()
    w, api = mk_worker(lv, ol, core)
    assert w.run_once().state == "failed"
    j = lv.svc.db.query_one("SELECT * FROM job")
    assert j["status"] == "queued" and j["attempts"] == 1 and "schema" in j["last_error"]
    assert w.run_once().state == "failed"
    j = lv.svc.db.query_one("SELECT * FROM job")
    assert j["min_gear"] == 2                          # Gear 1 exhausted -> waits for a stronger gear
    assert w.run_once().state == "idle"                 # worker only has Gear 1
    assert lv.svc.db.query("SELECT 1 FROM memory") == []
    ol.stop(); core.stop(); api.close()


def test_non_json_output_and_http_error_fail_job(lv):
    seed_session(lv)
    ol = FakeOllama(lambda m, b: "sorry, I cannot do that").start()
    core = FakeCore(ol.url).start()
    w, api = mk_worker(lv, ol, core)
    assert w.run_once().state == "failed"
    ol.script = lambda m, b: RuntimeError("model crashed")
    assert w.run_once().state == "failed"
    assert lv.svc.db.query_one("SELECT attempts a FROM job")["a"] == 2
    ol.stop(); core.stop(); api.close()


def test_p0_at_acquire_requeues_without_attempt(lv):
    seed_session(lv)
    ol = FakeOllama().start()
    core = FakeCore(ol.url).start()
    core.busy_on_acquire = True
    w, api = mk_worker(lv, ol, core)
    assert w.run_once().state == "preempted"
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0)
    core.busy_on_acquire = False
    assert w.run_once().state == "done"
    ol.stop(); core.stop(); api.close()


def test_p0_during_call_aborts_and_requeues(lv):
    seed_session(lv)
    ol = FakeOllama(delay=3.0).start()
    core = FakeCore(ol.url).start()
    lv.svc.cfg.core.heartbeat_sec = 0                  # heartbeat on every poll of the monitor loop
    w, api = mk_worker(lv, ol, core)
    t0 = time.time()
    threading.Timer(0.8, lambda: setattr(core, "p0", True)).start()
    out = w.run_once()
    assert out.state == "preempted" and time.time() - t0 < 2.9       # aborted well before the call finished
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0)
    assert lv.svc.db.query("SELECT 1 FROM memory") == []              # nothing half-applied
    ol.stop(); core.stop(); api.close()


class _DroppedByEviction(OllamaClient):
    """Core evicted our model for a protected lease: the in-flight call dies with a connection error."""
    core = None
    evict = None

    def chat_json(self, *a, **k):
        from memfab.sched.llm import LlmError
        time.sleep(0.3)
        self.evict(self.core)
        raise LlmError("ollama unreachable: ReadError")


@pytest.mark.parametrize("cause", ["p0_lease", "lease_gone"])
def test_a_connection_dropped_by_eviction_is_a_preemption_not_a_failed_attempt(lv, cause):
    seed_session(lv)
    ol = FakeOllama().start()
    core = FakeCore(ol.url).start()
    lv.svc.cfg.core.heartbeat_sec = 3600                # the monitor poll must not be what notices
    _DroppedByEviction.core = core
    _DroppedByEviction.evict = staticmethod(lambda c: setattr(c, "p0", True) if cause == "p0_lease" else c.acquired.clear())
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    w = Worker(api, cc.CoreClient(core.url), lv.svc.cfg, llm_factory=_DroppedByEviction)
    out = w.run_once()
    assert out.state == "preempted", out
    j = lv.svc.db.query_one("SELECT status s, attempts a FROM job")
    assert (j["s"], j["a"]) == ("queued", 0)                         # no attempt consumed
    assert w.stats["preempted"] == 1 and w.stats["failed"] == 0
    ol.stop(); core.stop(); api.close()


def test_a_connection_error_with_no_visible_cause_still_fails_the_attempt(lv):
    seed_session(lv)
    ol = FakeOllama().start()
    core = FakeCore(ol.url).start()
    lv.svc.cfg.core.heartbeat_sec = 3600
    _DroppedByEviction.core = core
    _DroppedByEviction.evict = staticmethod(lambda c: None)          # nothing changed on Core's side
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    w = Worker(api, cc.CoreClient(core.url), lv.svc.cfg, llm_factory=_DroppedByEviction)
    out = w.run_once()
    assert out.state == "failed"
    assert lv.svc.db.query_one("SELECT attempts a FROM job")["a"] == 1
    ol.stop(); core.stop(); api.close()


def test_scheduler_pause_on_p0_and_api_blocks_jobs(lv):
    seed_session(lv)
    ol = FakeOllama().start()
    core = FakeCore(ol.url, p0=True).start()
    lv.svc.runtime = cc.CoreClient(core.url)
    st = lv.svc.scheduler.tick()
    assert st["p0_active"] and st["pause"] and st["worker"] == "stopped"
    w, api = mk_worker(lv, ol, core)
    assert w.run_once().state == "paused"
    core.p0 = False
    lv.svc.scheduler.tick()
    assert w.run_once().state == "done"
    ol.stop(); core.stop(); api.close()


def test_scheduler_core_down_does_not_pause(lv):
    lv.svc.runtime = cc.CoreClient("http://127.0.0.1:9", timeout=0.3)
    st = lv.svc.scheduler.tick()
    assert st["core"] == "down" and st["pause"] is False


def test_worker_token_required_for_internal_routes(lv):
    import httpx
    tok = lv.svc.first_run_tokens
    r = httpx.get(lv.url + "/internal/v1/jobs/next", headers={"Authorization": f"Bearer {tok['Portable_Agentic-dev-kit']}"})
    assert r.status_code == 403
    r = httpx.get(lv.url + "/internal/v1/jobs/next")
    assert r.status_code == 401
    r = httpx.get(lv.url + "/internal/v1/jobs/next", headers={"Authorization": f"Bearer {tok['worker']}"})
    assert r.status_code == 200 and r.json()["job"] is None


def test_next_slice_enqueued_when_remaining(lv):
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    sid = lv.svc.open_stream(c, {"namespace": "dev/jarvis", "kind": "coding_session"})["stream_id"]
    lv.svc.cfg.observer.max_slice_tokens_gear1 = 500
    for i in range(12):
        lv.svc.log_events(c, {"stream_id": sid, "role": "user", "content": f"message {i} " + "filler " * 40})
        lv.svc.log_events(c, {"stream_id": sid, "role": "assistant", "content": f"reply {i} " + "filler " * 40})
    lv.svc.close_stream(c, sid)
    ol = FakeOllama().start()
    core = FakeCore(ol.url).start()
    w, api = mk_worker(lv, ol, core)
    n = 0
    while w.run_once().state == "done":
        n += 1
        assert n < 30
    assert n >= 3
    st = lv.svc.db.query_one("SELECT observed_seq o, last_seq l FROM stream")
    assert st["o"] == st["l"]                           # every event eventually observed
    assert lv.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE status<>'done'")["c"] == 0
    ol.stop(); core.stop(); api.close()


# ------------------------------------------------------------------------------ back-off monitor
def test_backoff_hysteresis():
    t = {"now": 0.0}
    cpu = {"v": 10.0}
    m = BackoffMonitor(lambda: cpu["v"], lambda: t["now"], busy_pct=85, busy_sec=30, resume_pct=60, resume_sec=60)
    def step(dt, v):
        t["now"] += dt
        cpu["v"] = v
        return m.update()
    assert step(0, 90) is False
    assert step(20, 95) is False
    assert step(15, 92) is True            # > 85 for >= 30 s
    assert step(30, 70) is True            # between thresholds: stays paused
    assert step(1, 50) is True
    assert step(59, 50) is True
    assert step(2, 50) is False            # < 60 for >= 60 s
    assert step(1, 99) is False and step(5, 20) is False   # a short spike never pauses


def test_core_client_error_mapping():
    core = FakeCore("http://x").start()
    c = cc.CoreClient(core.url)
    assert c.reachable() and not c.p0_active()
    lease = c.acquire("qwen3.5:2b", priority=15, num_ctx=8192, cpu_only=True)
    assert lease["lease_id"] == "L1"
    assert c.heartbeat("L1") is True
    core.p0 = True
    with pytest.raises(cc.BusyWithP0):
        c.heartbeat("L1")
    core.busy_on_acquire = True
    with pytest.raises(cc.BusyWithP0):
        c.acquire("m", priority=15, num_ctx=1, cpu_only=True)
    core.stop()
    with pytest.raises(cc.CoreUnavailable):
        c.leases()
    assert not c.reachable()
    loc = cc.LocalRuntime("http://127.0.0.1:5")
    assert loc.acquire("m")["endpoint_url"] == "http://127.0.0.1:5" and not loc.p0_active()
    with pytest.raises(cc.CoreUnavailable):
        cc.LocalRuntime("").acquire("m")


def test_a_running_gear2_job_yields_when_another_module_starts_serving_a_request(lv):
    """Speech goes through Core's proxy without taking a lease; Core still reports it as an active request."""
    ol = FakeOllama().start()
    core = FakeCore(ol.url).start()
    w, api = mk_worker(lv, ol, core)
    w._heartbeat = lambda job_id: True
    w._last_stop_poll = float("inf")                            # skip the service-side stop poll: only Core signals here
    assert w._should_stop("j", 2) is None
    core.active_requests["audio-engine"] = 1
    assert w._should_stop("j", 2) == "other_active"
    assert w._should_stop("j", 1) is None                      # a CPU job does not touch the GPU: it keeps going
    core.active_requests["audio-engine"] = 0
    core.active_requests["memory-fabric"] = 3                  # our own requests never stop us
    assert w._should_stop("j", 2) is None
    ol.stop(); core.stop(); api.close()
