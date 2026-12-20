"""Phase 5.3: buddy conversations are observed from the vault queue, never leave the device, and stay in the vault."""
import json

import pytest

from tests.conftest import Http

PASS = "correct horse battery staple"


def item(**kw):
    base = dict(type="personal", subtype="emotional_event", text="Riya moved to Pune and the user feels lonely about it.",
                verbatim=None, subject=None, predicate=None, object=None, entities=[], importance=0.8, criticality=0.0,
                emotion_label="loneliness", valence=-0.6, arousal=0.5, sensitivity="sensitive", closure_status="ongoing",
                valid_from=None, referenced_date=None, about_user_life=True, tentative=False, supersedes=[], tags=[],
                cues=[], evidence=["e1"])
    base.update(kw)
    return base


def out(*items):
    return {"noop": not items, "stream_gist": "talked about Riya", "items": list(items), "ledger_ops": [], "tag_proposals": []}


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})
    x.svc.vault.init(PASS)
    yield x
    x.close()


def talk(h, n_user=6, text="Riya moved to Pune and I feel lonely about it"):
    sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
    for i in range(n_user):
        h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": f"{text} ({i})", "idem_key": f"u{i}"})
        h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "assistant", "content": "I hear you.", "idem_key": f"a{i}"})
    return sid


def test_six_user_turns_enqueue_a_buddy_job_in_the_vault_only_and_never_for_gear_3(h):
    sid = talk(h)
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM job")["c"] == 0                   # nothing in the normal queue
    row = h.svc.vault.stack.db.query_one("SELECT * FROM job")
    assert row["kind"] == "observe" and row["privacy"] == "private" and row["max_gear"] == 2
    assert json.loads(row["payload_json"])["trigger"] == "buddy" and row["priority"] == 65


def test_fewer_than_six_turns_do_not_trigger(h):
    talk(h, n_user=5)
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM job")["c"] == 0


def test_the_worker_path_leases_applies_and_stores_items_in_the_vault(h):
    sid = talk(h)
    nj = h.svc.next_job([1, 2, 3])
    assert nj["job"]["kind"] == "observe" and nj["work"]["gear"] in (1, 2)
    assert "personal" in json.dumps(nj["work"]["messages"]).lower() or "buddy" in json.dumps(nj["work"]["messages"]).lower()
    res = h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": nj["work"]["gear"], "output": out(item()),
                                   "extractor": nj["work"]["extractor"]})
    assert res["ok"], res
    vs = h.svc.vault.stack
    mem = vs.db.query_one("SELECT * FROM memory")
    assert (mem["namespace"], mem["privacy"], mem["subtype"], mem["emotion_label"]) == ("buddy", "private", "emotional_event", "loneliness")
    assert mem["closure_status"] == "ongoing" and mem["sensitivity"] == "sensitive"
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory")["c"] == 0                # no copy in memory.db (no auto bridge)
    assert vs.db.query_one("SELECT COUNT(*) c FROM memory WHERE namespace='life'")["c"] == 0
    vs.embed.drain()
    assert vs.embed.index.count(None) == 1                                              # numpy index, in RAM


def test_gear3_is_never_offered_for_the_buddy_queue_even_with_cloud_enabled(h):
    h.svc.cfg.cloud.enabled = True
    h.svc.scheduler.state["gears"] = [1, 2, 3]
    talk(h)
    nj = h.svc.next_job([3])
    assert nj["job"] is None
    nj = h.svc.next_job([1, 2, 3])
    assert nj["job"] is not None and nj["work"]["gear"] <= 2


def test_a_failed_buddy_job_escalates_only_to_gear2_then_dies_without_cloud(h):
    h.svc.scheduler.state["gears"] = [1, 2]
    h.svc.scheduler.gear2_recheck = lambda: True
    talk(h)
    gears_seen = []
    for _ in range(8):
        nj = h.svc.next_job([1, 2])
        if nj["job"] is None:
            break
        gears_seen.append(nj["work"]["gear"])
        h.svc.job_fail(nj["job"]["job_id"], {"kind": "error", "gear": nj["work"]["gear"], "error": "boom"})
    assert max(gears_seen) <= 2
    assert h.svc.vault.stack.db.query_one("SELECT status s FROM job")["s"] == "dead"


def test_locking_the_vault_stops_the_buddy_queue(h):
    talk(h)
    h.svc.vault.lock()
    assert h.svc.next_job([1, 2])["job"] is None
