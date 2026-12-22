"""Post-QA audit fixes: spool drain through the router, per-job Gear-2 model, rebuild carry-over, cross-namespace life bridge."""
import json
from pathlib import Path

import pytest

from memfab.store import memory as M
from memfab.rebuild import rebuild_from_raw
from memfab.sched.worker import Worker
from tests.conftest import Http

PASS = "correct horse battery staple"
MODULE_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path)
    x.svc.vault.init(PASS)
    yield x
    x.close()


def test_a_spooled_buddy_event_drains_into_the_vault_not_the_main_store(h):
    sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
    f = h.svc.paths.spool_dir / "buddy-123-abc.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"stream_id": sid, "role": "user", "content": "spooled hello from the companion", "idem_key": "sp1"}) + "\n")
    assert h.svc.drain_spool() == 1 and not f.exists()
    vs = h.svc.vault.stack
    assert vs.db.query_one("SELECT COUNT(*) c FROM event_index")["c"] == 1
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM event_index WHERE stream_id=?", (sid,))["c"] == 0


def test_a_spooled_event_outside_the_clients_scope_is_dropped_not_stuck(h):
    sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
    f = h.svc.paths.spool_dir / "cli-bridge-5-abc.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"stream_id": sid, "role": "user", "content": "should never land", "idem_key": "x"}) + "\n")
    h.svc.drain_spool()
    assert not f.exists()
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM event_index")["c"] == 0


class _Rt:
    def __init__(self):
        self.models = []

    def acquire(self, model, **kw):
        self.models.append(model)
        return {"lease_id": f"l{len(self.models)}", "endpoint_url": "http://127.0.0.1:1"}

    def release(self, lease_id):
        pass


def test_gear2_lease_uses_the_job_model_and_reacquires_when_it_changes(h):
    cfg = h.svc.cfg
    cfg.models.sleep_gear2 = "sleep-model:9b"
    w = Worker.__new__(Worker)
    w.cfg, w.runtime, w.lease, w.lease_gear, w.llm, w.cloud = cfg, _Rt(), None, None, None, None
    w.llm_factory = lambda url: type("L", (), {"close": lambda s: None})()
    w.now = lambda: 0.0
    w.last_hb = 0.0
    w._ensure_lease(2, "sleep-model:9b")
    w._ensure_lease(2, "sleep-model:9b")           # same model: reuse
    assert w.runtime.models == ["sleep-model:9b"]
    w._ensure_lease(2, None)                       # an observe job wants the observer model: new lease
    assert w.runtime.models == ["sleep-model:9b", cfg.models.observer_gear2]


def test_rebuild_from_raw_carries_tasks_routines_erase_log_and_vault(h, tmp_path):
    t = h.req("POST", "/v1/tasks", who="master", json={"namespace": "master", "title": "Plan the move"}).json()
    r = h.req("POST", "/v1/routines", who="master", json={"routine_id": "morning-check", "title": "Morning check", "global_instructions": "Skip weekends."})
    assert r.status_code == 200, r.text
    ws = h.svc.paths.workspace
    (ws / "erase.log.jsonl").write_text('{"v":1,"mem":"gone"}\n')
    dest = tmp_path / "dest"
    st = rebuild_from_raw(ws, dest, h.svc.cfg, module_dir=MODULE_DIR, observe=False)
    import sqlite3
    c = sqlite3.connect(str(dest / "memory.db"))
    assert c.execute("SELECT title FROM task").fetchone()[0] == "Plan the move"
    assert c.execute("SELECT global_instructions FROM routine WHERE routine_id='morning-check'").fetchone()[0] == "Skip weekends."
    assert (dest / "erase.log.jsonl").read_text().startswith('{"v":1')
    assert (dest / "vault.db").is_file() and st["carried"]["task"] >= 1 and st["carried"]["routine"] >= 1


def _obs(h, who, ns, kind, text):
    from tests.buddy.test_bridge import observe, item
    return observe(h, who, ns, kind, "I said this again today.", [item(text=text)])


def test_the_same_life_fact_from_two_namespaces_makes_one_life_copy(h):
    t = "The user has a dentist appointment on 2026-12-29 and is nervous."
    _obs(h, "master", "master", "master", t)
    r = _obs(h, "master", "ops/morning", "routine_run", t)
    n = h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE namespace='life' AND status='active'")["c"]
    assert n == 1 and r.bridged == []


def test_an_erased_life_fact_is_not_re_bridged_from_another_namespace(h):
    t = "The user has a dentist appointment on 2026-12-29 and is nervous."
    _obs(h, "master", "master", "master", t)
    life = h.svc.db.query_one("SELECT mem_id FROM memory WHERE namespace='life'")["mem_id"]
    assert h.req("DELETE", f"/v1/memories/{life}?mode=erase&cascade=true", who="ui").status_code == 200
    r = _obs(h, "master", "ops/morning", "routine_run", t)
    assert r.bridged == []
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE namespace='life' AND status IN ('active','tentative')")["c"] == 0


@pytest.fixture
def hg(tmp_path):
    x = Http(tmp_path, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0.6"})
    yield x
    x.close()


def _next_monday():
    from datetime import date, timedelta
    d = date.today() + timedelta(days=1)
    while d.weekday() != 0:
        d += timedelta(days=1)
    return d


def _stated(h, text):
    from tests.buddy.test_bridge import observe, item
    return observe(h, "master", "master", "master", "I have my chemistry exam on Monday and I'm really worried I'll blank out.",
                   [item(type="event", subtype="emotional_event", text=text, emotion_label="anxiety", valence=-0.6, arousal=0.8)])


def test_grounding_accepts_an_absolute_date_the_model_derived_from_the_event_time(hg):
    d = _next_monday()
    text = f"The user is worried about blanking out on their chemistry exam on Monday, {d.strftime('%B')} {d.day}, {d.year}."
    r = _stated(hg, text)
    assert r.added and not r.dropped, (r.added, r.dropped)


def test_grounding_still_rejects_an_invented_date_and_invented_facts(hg):
    r = _stated(hg, "The user is worried about blanking out on their chemistry exam on March 3, 1999 at the Hamburg campus.")
    assert not r.added and r.dropped.get("ungrounded") == 1
