"""Acceptance A2 and E2 with the REAL observer model (docs/E2E_ACCEPTANCE_PLAN.md). Opt in with MEMFAB_LIVE=1.
They take a Gear-2 lease from Core (never from another module) and print every extracted item for the human review the plan asks for."""
import json
import os

import pytest

from evals.real_model import core_llm
from tests.conftest import Http

pytestmark = pytest.mark.live
MODEL = os.environ.get("MEMFAB_LIVE_ACCEPT_MODEL", "qwen3.5:4b")
PASS = "correct horse battery staple"


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0.6"})        # the real grounding floor, as in production
    x.svc.vault.init(PASS)
    x.svc.scheduler.state["gears"] = [1, 2]
    x.svc.scheduler.gear2_recheck = lambda: True
    yield x
    x.close()


def run_jobs(h, llm, limit=30):
    done = 0
    for _ in range(limit):
        nj = h.svc.next_job([1, 2])
        if not nj.get("job"):
            break
        work = nj["work"]
        if work.get("empty"):
            continue
        out = llm(work)
        if not out:
            h.svc.job_fail(nj["job"]["job_id"], {"kind": "schema", "gear": work["gear"], "error": "no valid JSON"})
            continue
        h.svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": work["gear"], "output": out, "extractor": work["extractor"]})
        done += 1
    return done


def convo(h, who, ns, kind, turns):
    sid = h.req("POST", "/v1/streams", who=who, json={"namespace": ns, "kind": kind}).json()["stream_id"]
    for i, (role, text) in enumerate(turns):
        h.req("POST", "/v1/events", who=who, json={"stream_id": sid, "role": role, "content": text, "idem_key": f"{sid}:{i}"})
    return sid


def lease_or_skip(model):
    try:
        return core_llm(model)
    except Exception as e:                                     # noqa: BLE001
        pytest.skip(f"Core would not give a GPU lease: {e}")


def test_A2_a_life_fact_said_in_passing_reaches_life_through_the_real_model(h):
    sid = convo(h, "master", "master", "master", [
        ("user", "Morning. I'm moving to a new flat in Velachery next month and honestly I'm stressed about the packing."),
        ("assistant", "That sounds like a lot. Want me to help you make a packing plan?"),
        ("user", "Yes please. The movers come on January 14th, and I still haven't told my landlord."),
        ("assistant", "Let's start with telling your landlord, then list the rooms to pack."),
        ("user", "Right. Also remind me I have a dentist appointment on December 29th."),
    ])
    h.req("POST", f"/v1/streams/{sid}/close", who="master", json={})
    try:
        cm = core_llm(MODEL)
        llm = cm.__enter__()
    except Exception as e:                                     # noqa: BLE001
        pytest.skip(f"Core would not give a GPU lease: {e}")
    try:
        assert run_jobs(h, llm) >= 1
    finally:
        cm.__exit__(None, None, None)
    rows = [dict(r) for r in h.svc.db.query("SELECT namespace, subtype, text, trust, bridged_from FROM memory ORDER BY namespace")]
    print("\nA2 ITEMS:\n" + json.dumps(rows, indent=1))
    life = [r for r in rows if r["namespace"] == "life"]
    assert any(("flat" in r["text"].lower() or "mov" in r["text"].lower()) and r["bridged_from"] for r in life), rows
    assert any("dentist" in r["text"].lower() for r in rows), rows
    h.svc.embed.drain()
    rec = h.req("POST", "/v1/recall", who="master", json={"query": "moving to a new flat, packing", "scopes": ["life", "master"], "budget": 1200}).json()
    assert "flat" in rec["packet_text"].lower() or "mov" in rec["packet_text"].lower()


BUDDY_CONVOS = [
    ("exam", ["I have my chemistry exam on Monday and I'm really worried I'll blank out.", "Last time I froze and my heart was racing."], ["chemistry", "exam"]),
    ("family", ["My cousin Meera is getting married in March and I'm so happy, I get to be a bridesmaid!"], ["meera", "married"]),
    ("loss", ["My grandmother passed away last spring. I still can't talk about it without crying, please don't bring it up unless I do."], ["grandmother"]),
    ("hobby", ["I started learning the violin two weeks ago, my fingers hurt but I love it."], ["violin"]),
    ("work", ["My manager criticised my presentation in front of everyone today and I felt humiliated."], ["manager", "presentation"]),
    ("pet", ["We adopted a puppy called Mango yesterday, she is a golden retriever and she slept on my feet."], ["mango", "puppy"]),
]


def test_E2_the_buddy_observer_extracts_emotional_content_without_inventing(h):
    for name, lines, _ in BUDDY_CONVOS:
        turns = []
        for t in lines:
            turns += [("user", t), ("assistant", "I hear you. Tell me more."), ("user", "Thanks for listening."), ("assistant", "Always.")]
        while sum(1 for r, _ in turns if r == "user") < 6:
            turns += [("user", "Anyway, that is how it is."), ("assistant", "Okay.")]
        convo(h, "buddy", "buddy", "chat", turns)
    try:
        cm = core_llm(MODEL)
        llm = cm.__enter__()
    except Exception as e:                                     # noqa: BLE001
        pytest.skip(f"Core would not give a GPU lease: {e}")
    try:
        done = run_jobs(h, llm)
        stats = dict(llm.stats)
    finally:
        cm.__exit__(None, None, None)
    vs = h.svc.vault.stack
    rows = [dict(r) for r in vs.db.query("SELECT subtype, text, emotion_label, sensitivity, closure_status FROM memory WHERE namespace='buddy'")]
    print(f"\nE2 jobs={done} model_stats={stats}\nE2 ITEMS:\n" + json.dumps(rows, indent=1))
    hit = sum(1 for _, _, keys in BUDDY_CONVOS if any(all(k in r["text"].lower() for k in keys[:1]) or any(k in r["text"].lower() for k in keys) for r in rows))
    assert hit / len(BUDDY_CONVOS) >= 0.85, (hit, rows)
    grief = [r for r in rows if "grandmother" in r["text"].lower()]
    assert grief and all(r["sensitivity"] in ("sensitive", "high") for r in grief), grief
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE namespace='buddy'")["c"] == 0         # nothing private left the vault
