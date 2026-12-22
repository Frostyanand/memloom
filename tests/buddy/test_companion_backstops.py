"""Post-acceptance backstops for a small observer model: boundaries are never left to the model, and a companion slice with real
content that yields nothing is retried once."""
import json

import pytest

from tests.buddy.test_buddy_observer import item, out, talk
from tests.conftest import Http

PASS = "correct horse battery staple"


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})
    x.svc.vault.init(PASS)
    yield x
    x.close()


def convo(h, lines):
    sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
    for i, t in enumerate(lines):
        h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": t, "idem_key": f"u{i}"})
        h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "assistant", "content": "I hear you.", "idem_key": f"a{i}"})
    return sid


LINES = ["My grandmother passed away last spring. I still cannot talk about it without crying, please don't bring it up unless I do.",
         "I started learning the violin two weeks ago and my fingers hurt.", "My teacher is strict but kind and her name is Mrs Rao.",
         "I practise thirty minutes every morning before college starts.", "Today I played the first line of Twinkle without a mistake.",
         "I want to play at the college fest in April if I am ready."]


def test_a_stated_boundary_becomes_a_do_not_raise_item_even_if_the_model_missed_it(h):
    convo(h, LINES)
    nj = h.svc.next_job([1, 2])
    res = h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": nj["work"]["gear"], "extractor": nj["work"]["extractor"],
                                   "output": out(item(type="personal", subtype="life_event", text="The user started learning the violin two weeks ago.",
                                                      emotion_label="joy", valence=0.6, sensitivity="normal", closure_status="ongoing", evidence=["e2"]))})
    assert res["ok"], res
    rows = [dict(r) for r in h.svc.vault.stack.db.query("SELECT subtype, closure_status, sensitivity, trust, extractor, text FROM memory ORDER BY subtype")]
    b = [r for r in rows if r["subtype"] == "boundary"]
    assert len(b) == 1 and b[0]["closure_status"] == "do_not_raise" and b[0]["sensitivity"] == "high"
    assert b[0]["trust"] == "S0" and b[0]["extractor"] == "rule:boundary" and "bring it up" in b[0]["text"]


def test_no_duplicate_boundary_when_the_model_already_recorded_it(h):
    convo(h, LINES)
    nj = h.svc.next_job([1, 2])
    h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": nj["work"]["gear"], "extractor": nj["work"]["extractor"],
                             "output": out(item(type="personal", subtype="boundary", text="The user does not want the grandmother's death brought up.",
                                                emotion_label=None, valence=None, arousal=None, sensitivity="high", closure_status="do_not_raise", evidence=["e1"]))})
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM memory WHERE subtype='boundary'")["c"] == 1


def test_a_normal_conversation_gets_no_boundary_item(h):
    convo(h, LINES[1:] + ["I will keep you posted about how the lessons go this month."])
    nj = h.svc.next_job([1, 2])
    h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": nj["work"]["gear"], "extractor": nj["work"]["extractor"],
                             "output": out(item(type="personal", subtype="life_event", text="The user started learning the violin.", evidence=["e1"]))})
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM memory WHERE subtype='boundary'")["c"] == 0


def test_an_empty_answer_for_a_substantive_companion_slice_is_retried_once_then_accepted(h):
    convo(h, LINES)
    nj = h.svc.next_job([1, 2])
    first = h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": nj["work"]["gear"], "extractor": nj["work"]["extractor"],
                                     "output": {"noop": True, "stream_gist": "nothing", "items": [], "ledger_ops": [], "tag_proposals": []}})
    assert first["ok"] is False and "incomplete" in first["error"]
    nj2 = h.svc.next_job([1, 2])
    assert nj2["job"]["job_id"] == nj["job"]["job_id"]
    second = h.svc.apply_observation({"job_id": nj2["job"]["job_id"], "gear": nj2["work"]["gear"], "extractor": nj2["work"]["extractor"],
                                      "output": {"noop": True, "stream_gist": "nothing", "items": [], "ledger_ops": [], "tag_proposals": []}})
    assert second["ok"] is True                              # the second answer at a gear is accepted whatever it covers


def test_small_talk_slices_are_not_retried(h):
    convo(h, ["hi there", "ok", "thanks", "bye now"])
    nj = h.svc.next_job([1, 2])
    if nj["job"] is None:                                      # fewer than six user turns never enqueue: nothing to retry
        return
    r = h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": nj["work"]["gear"], "extractor": nj["work"]["extractor"],
                                 "output": {"noop": True, "stream_gist": "hi", "items": [], "ledger_ops": [], "tag_proposals": []}})
    assert r["ok"] is True
