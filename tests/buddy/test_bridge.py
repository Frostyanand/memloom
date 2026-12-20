"""Phase 5.6: the life bridge end to end (Master chat -> life -> buddy), what must never bridge, and share-to-life."""
import pytest

from memfab.observer import gate
from memfab.store import memory as M
from tests.conftest import Http

PASS = "correct horse battery staple"


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path)
    x.svc.vault.init(PASS)
    yield x
    x.close()


def item(**kw):
    base = dict(type="plan", subtype="commitment", text="x", verbatim=None, subject=None, predicate=None, object=None, entities=[],
                importance=0.8, criticality=0.0, emotion_label=None, valence=None, arousal=None, sensitivity="normal",
                closure_status=None, valid_from=None, referenced_date=None, about_user_life=True, tentative=False, supersedes=[],
                tags=[], cues=[], evidence=["e1"])
    base.update(kw)
    return base


def observe(h, who, ns, kind, content, items):
    sid = h.req("POST", "/v1/streams", who=who, json={"namespace": ns, "kind": kind}).json()["stream_id"]
    ev = h.req("POST", "/v1/events", who=who, json={"stream_id": sid, "role": "user", "content": content, "idem_key": "1"}).json()
    eid = ev.get("event_id") or ev["results"][0]["event_id"]
    last = h.svc.db.query_one("SELECT last_seq FROM stream WHERE stream_id=?", (sid,))["last_seq"]
    out = {"noop": False, "stream_gist": "g", "items": items, "ledger_ops": [], "tag_proposals": []}
    gi = gate.GateInput(sid, {"e1": eid}, {}, last, 50, out, "observer:t:p1.1", from_seq=1)
    return h.svc.db.write(lambda c: gate.apply_observation(c, gi, h.svc.cfg))


def test_a_life_fact_said_to_master_reaches_the_buddy_but_dev_chatter_does_not(h):
    r = observe(h, "master", "master", "master", "My chemistry exam is on the 22nd and I am worried.",
                [item(text="The user has a chemistry exam on 2026-12-22 and is worried about it.")])
    assert len(r.bridged) == 1
    d = observe(h, "Portable_Agentic-dev-kit", "dev/jarvis", "coding_session", "I hate how my week is going lately",
                [item(subtype="user_state", type="personal", text="The user hates how their week is going lately.")])
    assert d.bridged == []
    h.svc.embed.drain()
    got = h.req("POST", "/v1/buddy/turn-context", who="buddy", json={"text": "I am worried about the chemistry exam"}).json()
    texts = " ".join(m["text"] for m in got["memories"])
    assert "chemistry exam" in texts and "week is going" not in texts


def test_the_bridged_copy_is_personal_and_points_back_to_its_source(h):
    observe(h, "master", "master", "master", "I just got a new job at the hospital.",
            [item(subtype="life_event", type="fact", text="The user got a new job at the city hospital.")])
    life = h.svc.db.query_one("SELECT * FROM memory WHERE namespace='life'")
    assert life["privacy"] == "personal" and life["bridged_from"]
    assert M.get(h.svc.db.read(), life["bridged_from"])["namespace"] == "master"


def test_buddy_conversations_never_bridge_into_life_or_leave_the_vault(h):
    sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
    assert sid.startswith("sb_")
    h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": "I miss my sister a lot.", "idem_key": "1"})
    vs = h.svc.vault.stack
    last = vs.db.query_one("SELECT last_seq FROM stream WHERE stream_id=?", (sid,))["last_seq"]
    eid = vs.db.query_one("SELECT event_id FROM raw_event WHERE stream_id=?", (sid,))["event_id"]
    out = {"noop": False, "stream_gist": "g", "ledger_ops": [], "tag_proposals": [],
           "items": [item(subtype="relationship", type="personal", text="The user misses their sister a lot.", valence=-0.5)]}
    gi = gate.GateInput(sid, {"e1": eid}, {}, last, 50, out, "observer:t:p1.1", from_seq=1)
    r = vs.db.write(lambda c: gate.apply_observation(c, gi, vs.cfg))
    assert r.bridged == [] and vs.db.query_one("SELECT COUNT(*) c FROM memory WHERE namespace='buddy'")["c"] == 1
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text LIKE '%sister%'")["c"] == 0


def test_share_to_life_makes_a_copy_in_life_and_keeps_the_private_original_in_the_vault(h):
    r = h.req("POST", "/v1/memories", who="buddy", json={"namespace": "buddy", "subtype": "autobiographical",
                                                          "text": "The user plays chess every Sunday with their uncle.",
                                                          "share_to_life": True, "origin": "user"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["namespace"] == "buddy" and body["mem_id"].startswith("mem_") and body["life_copy"]
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=?", (body["mem_id"],))["c"] == 1
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=?", (body["mem_id"],))["c"] == 0
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=? AND namespace='life'", (body["life_copy"],))["c"] == 1
    assert h.req("GET", f"/v1/memories/{body['mem_id']}", who="buddy").status_code == 200       # expand routes to the vault
    assert h.req("GET", f"/v1/memories/{body['mem_id']}", who="Portable_Agentic-dev-kit").status_code in (403, 404)


def test_a_client_without_life_share_scope_cannot_share(h):
    r = h.req("POST", "/v1/memories", who="Portable_Agentic-dev-kit", json={"namespace": "dev/x", "subtype": "decision",
                                                                           "text": "Use sqlite for the store layer.", "share_to_life": True, "origin": "user"})
    assert r.status_code == 403


def test_private_namespaces_cannot_be_written_by_other_clients(h):
    r = h.req("POST", "/v1/memories", who="cli-bridge", json={"namespace": "buddy", "subtype": "autobiographical",
                                                              "text": "The user likes tea in the morning."})
    assert r.status_code == 403
