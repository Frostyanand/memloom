"""Phase 5.5: the nightly buddy job (blocks, emotional timeline, rumination check, opener) runs inside the vault."""
import json
from datetime import timedelta

import pytest

from memfab import timeutil
from memfab.sleep.guards import RunCtx
from memfab.sleep import buddy_job
from memfab.store import memory as M
from tests.conftest import Http

PASS = "correct horse battery staple"


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})
    x.svc.vault.init(PASS)
    yield x
    x.close()


def add(vs, text, *, days_ago=1, valence=None, label=None, closure=None, ent=None, subtype="emotional_event", importance=0.8):
    when = timeutil.iso(timeutil.now() - timedelta(days=days_ago))

    def _w(c):
        pairs = [(M.resolve_entity(c, "buddy", ent, "person", privacy="private"), "mention")] if ent else []
        return M.insert_item(c, namespace="buddy", type="personal", subtype=subtype, text=text, importance=importance, trust="S2",
                             privacy="private", source_module="buddy", extractor="t", valence=valence, arousal=0.6,
                             emotion_label=label, closure_status=closure, entities=pairs, recorded_at=when, valid_from=when)
    return vs.db.write(_w)


def run(h):
    vs = h.svc.vault.stack
    return vs.db.write(lambda c: buddy_job.run(vs, c, RunCtx("run_test", vs.cfg, job="buddy_model")))


def block(vs, label):
    return vs.db.query_one("SELECT text, version FROM block WHERE scope='buddy' AND label=?", (label,))


def test_blocks_timeline_and_opener_are_built_from_stored_items_only(h):
    vs = h.svc.vault.stack
    add(vs, "The user was anxious about the chemistry exam.", valence=-0.5, label="anxiety", closure="open", ent="Chemistry")
    add(vs, "The user felt proud after finishing the science project.", valence=0.7, label="pride", days_ago=3)
    add(vs, "The user said talking it through with Riya helped.", subtype="support_experience", days_ago=2)
    out = run(h)
    assert out["blocks"] == 2 and out["timeline"] >= 1
    assert "chemistry exam" in block(vs, "ongoing_threads")["text"]
    state = block(vs, "relationship_state")["text"]
    assert "Mood:" in state and "talking it through" in state
    op = vs.db.query_one("SELECT text FROM precomputed_packet WHERE key='buddy_opener'")
    assert op and "chemistry exam" in op["text"]
    summ = vs.db.query_one("SELECT * FROM summary WHERE level='period' AND is_current=1")
    assert summ and len(json.loads(summ["child_ids_json"])) >= 3


def test_second_run_with_nothing_new_changes_nothing(h):
    vs = h.svc.vault.stack
    for i in range(3):
        add(vs, f"The user felt happy about event number {i}.", valence=0.6, label="joy", days_ago=2)
    run(h)
    v1 = block(vs, "relationship_state")["version"]
    n1 = vs.db.query_one("SELECT COUNT(*) c FROM summary")["c"]
    out = run(h)
    assert out["blocks"] == 0 and out["timeline"] == 0
    assert block(vs, "relationship_state")["version"] == v1 and vs.db.query_one("SELECT COUNT(*) c FROM summary")["c"] == n1


def test_rumination_is_flagged_when_a_negative_theme_returns_more_often_and_is_still_open(h):
    vs = h.svc.vault.stack
    add(vs, "The user was upset about the fight with Dev.", valence=-0.7, ent="Dev", closure="open", days_ago=20)
    for d in (1, 3, 6, 9):
        add(vs, f"The user felt low again thinking about Dev ({d}).", valence=-0.6, ent="Dev", closure="open", days_ago=d)
    out = run(h)
    assert out["rumination"] == 1
    rv = vs.db.query("SELECT * FROM review_item WHERE kind='rumination_check'")
    assert len(rv) == 1 and "Dev" in rv[0]["summary"]
    flags = json.loads(vs.db.query_one("SELECT v FROM kv WHERE k='buddy_guidance_flags'")["v"])
    assert "Do not diagnose" in flags[0]["guidance"] or "diagnose" in flags[0]["guidance"]
    assert "Care:" in vs.db.query_one("SELECT text FROM precomputed_packet WHERE key='buddy_opener'")["text"]
    run(h)
    assert len(vs.db.query("SELECT * FROM review_item WHERE kind='rumination_check'")) == 1      # not re-raised every night


def test_a_fading_or_resolved_theme_is_not_flagged(h):
    vs = h.svc.vault.stack
    for d in (22, 24, 26, 28):
        add(vs, f"The user felt low about Sam ({d}).", valence=-0.6, ent="Sam", closure="open", days_ago=d)
    add(vs, "The user felt a bit low about Sam.", valence=-0.4, ent="Sam", closure="resolved", days_ago=2)
    assert run(h)["rumination"] == 0


def test_locked_blocks_are_never_overwritten(h):
    vs = h.svc.vault.stack
    vs.db.write(lambda c: c.execute("UPDATE block SET locked=1, text='owner text' WHERE scope='buddy' AND label='ongoing_threads'"))
    add(vs, "The user was anxious about the exam.", valence=-0.5, closure="open")
    run(h)
    assert block(vs, "ongoing_threads")["text"] == "owner text"


def test_the_buddy_job_is_part_of_the_nightly_run_and_never_runs_on_the_main_store(h):
    from memfab.sleep.engine import JOBS
    assert "buddy_model" in JOBS and JOBS.index("buddy_model") < JOBS.index("precompute")
    assert buddy_job.run(h.svc, h.svc.db.read(), None) == {"skipped": "not_vault"}


def test_engine_runs_the_buddy_job_on_the_vault_and_skips_it_when_locked(h):
    vs = h.svc.vault.stack
    add(vs, "The user was anxious about the chemistry exam.", valence=-0.5, label="anxiety", closure="open")
    h.svc.sleep.start(jobs=["buddy_model"], backup=False)
    for _ in range(5):
        h.svc.sleep.tick()
    assert "chemistry exam" in block(vs, "ongoing_threads")["text"]
    h.svc.vault.lock()
    h.svc.sleep.start(jobs=["buddy_model"], backup=False)
    for _ in range(5):
        h.svc.sleep.tick()
    last = h.svc.db.query_one("SELECT status, stats_json FROM run WHERE kind='sleep' ORDER BY started_at DESC")
    assert last["status"] == "committed", last["status"]
    assert "vault_locked" in last["stats_json"]
