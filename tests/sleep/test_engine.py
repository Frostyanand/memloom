"""The sleep runner end to end with a scripted model: order, resume, abort + revert, circuit breaker, fault injection."""
import json

from memfab.sleep import guards
from memfab.sleep.engine import JOBS


def scripted(rig, behaviour):
    """llm(work) -> output. `behaviour(kind, work)` returns the model answer; every call is recorded."""
    calls = []

    def llm(work):
        calls.append(work["kind"])
        return behaviour(work["kind"], work)

    llm.calls = calls
    return llm


def seed_world(rig):
    rig.svc.cfg.sleep.dedupe_cosine = 0.6
    ids = {}
    ids["a"] = rig.add("The memory store uses SQLite as the database", entity="Jarvis")
    ids["b"] = rig.add("The memory store uses SQLite as its database", entity="Jarvis")
    ids["c"] = rig.add("The exporter writes CSV files only", entity="Jarvis")
    ids["d"] = rig.add("Deploy uses the blue green strategy for releases", entity="Jarvis", subtype="decision", day="2026-01-05T00:00:00.000Z")
    ids["e"] = rig.add("Deploy uses a rolling strategy for releases", entity="Jarvis", subtype="decision", day="2026-02-05T00:00:00.000Z")
    for i in range(20):                                # a namespace big enough that two changes are not 15 %
        rig.add(f"Filler fact {i}: component Z{i} is configured with value {i * 13}", entity=f"Z{i}", kind="module")
    return ids


def noop(kind, work):
    return {"results": []} if kind == "sleep_fidelity" else {"ops": [{"op": "NOOP"}]}


def test_a_night_runs_jobs_in_order_applies_ops_and_reverts_byte_identical(rig):
    ids = seed_world(rig)
    before = rig.sums()

    def behaviour(kind, work):
        if kind == "sleep_dedupe":
            return {"ops": [{"op": "MERGE", "ids": ["m1", "m2"], "text": "The memory store uses SQLite as its database"}]}
        if kind == "sleep_conflicts":
            return {"ops": [{"op": "SUPERSEDE", "old_id": "m1", "new_id": "m2"}]}
        if kind == "sleep_fidelity":
            sh = [ln.split(":")[0] for ln in work["messages"][1]["content"].splitlines() if ln[:1] == "m"]
            return {"results": [{"id": s, "verdict": "yes"} for s in sh]}
        return {"ops": [{"op": "NOOP"}]}

    llm = scripted(rig, behaviour)
    res = rig.svc.sleep.run_inline(llm, backup=True)
    assert res["status"] == "committed" and not res["truncated"], res
    order = [k for i, k in enumerate(llm.calls) if k not in llm.calls[:i]]
    assert order == [k for k in ("sleep_fidelity", "sleep_dedupe", "sleep_conflicts", "sleep_reflect", "sleep_summaries") if k in order]
    assert rig.row(ids["a"])["status"] == "superseded" and rig.row(ids["b"])["status"] == "superseded"
    assert rig.row(ids["d"])["status"] == "superseded" and rig.row(ids["d"])["superseded_by"] == ids["e"]
    merged = rig.row(ids["a"])["superseded_by"]
    assert rig.row(merged)["extractor"] == "sleep:dedupe" and rig.row(merged)["trust"] != "S0"
    run = rig.svc.db.query_one("SELECT * FROM run WHERE kind='sleep'")
    stats = json.loads(run["stats_json"])
    assert stats["changes"]["insert:memory"] >= 1 and set(stats["jobs_run"]) == set(JOBS)
    assert (rig.svc.paths.backups_dir / "daily").glob("memory-*.db")
    assert any((rig.svc.paths.backups_dir / "daily").glob("memory-*-prerun.db"))
    # every change carries the run and is revertable: tables, FTS and vector placement return byte for byte
    # (tiers/views/packets are caches that this tiny world leaves unchanged)
    out = rig.svc.sleep.revert(run["run_id"])
    assert out["reverted"] > 0
    assert rig.sums() == before


def test_second_night_does_not_re_ask_what_was_answered(rig):
    seed_world(rig)
    llm = scripted(rig, noop)
    rig.svc.sleep.run_inline(llm)
    n1 = len(llm.calls)
    assert n1 > 0
    rig.svc.sleep.run_inline(llm)
    assert len(llm.calls) == n1                       # every unit hash was remembered


def test_mass_invalidation_aborts_and_reverts_the_whole_run(rig):
    for i in range(12):
        rig.add(f"Decision {i}: component C{i} gets setting S{i}", entity="Jarvis")
    rig.svc.cfg.sleep.dedupe_cosine = 0.99
    before = rig.sums()

    def behaviour(kind, work):
        if kind == "sleep_conflicts":
            n = len([ln for ln in work["messages"][1]["content"].splitlines() if ln[:1] == "m"])
            return {"ops": [{"op": "FLAG_CONFLICT", "ids": ["m1", "m2", "m3", "m4"], "explanation": "everything conflicts"}]}
        return noop(kind, work)

    res = rig.svc.sleep.run_inline(scripted(rig, behaviour))
    assert res["status"] == "aborted" and "invalidate" in res["reason"], res
    run = rig.svc.db.query_one("SELECT * FROM run WHERE kind='sleep'")
    assert run["status"] == "aborted" and run["abort_reason"]
    assert rig.svc.db.query_one("SELECT COUNT(*) c FROM review_item WHERE kind='sleep_abort'")["c"] == 1
    after = rig.sums()
    after.pop("review_item"), before.pop("review_item")          # the abort itself files a review item
    assert after == before
    assert rig.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE status='disputed'")["c"] == 0


def test_circuit_breaker_stops_one_job_and_the_night_continues(rig):
    seed_world(rig)
    for i in range(6):
        rig.add(f"Distinct fact number {i} about module M{i}", entity=f"M{i}")
    rig.svc.cfg.sleep.circuit_breaker_errors = 2

    def behaviour(kind, work):
        if kind == "sleep_dedupe":
            return {"garbage": True}                     # malformed output, every time
        return noop(kind, work)

    llm = scripted(rig, behaviour)
    res = rig.svc.sleep.run_inline(llm, jobs=["dedupe", "conflicts", "tiers"])
    assert res["status"] == "committed"
    assert "dedupe" in res["stats"]["tripped"] and "conflicts" in res["stats"]["jobs_run"]
    assert llm.calls.count("sleep_dedupe") <= 8


def test_three_tripped_jobs_abort_the_run(rig):
    seed_world(rig)
    rig.svc.cfg.sleep.circuit_breaker_errors = 1

    def behaviour(kind, work):
        return {"garbage": True} if kind in ("sleep_dedupe", "sleep_conflicts", "sleep_fidelity") else noop(kind, work)

    res = rig.svc.sleep.run_inline(scripted(rig, behaviour), jobs=["fidelity", "dedupe", "conflicts", "summaries"])
    assert res["status"] == "aborted" and "circuit breaker" in res["reason"], res


def test_deadline_truncates_and_the_next_night_resumes_where_it_stopped(rig):
    seed_world(rig)
    llm = scripted(rig, noop)
    res = rig.svc.sleep.run_inline(llm, jobs=["fidelity", "dedupe", "tiers", "views"], deadline="2000-01-01T00:00:00.000Z")
    assert res["truncated"] is True
    carry = json.loads(rig.svc.db.query_one("SELECT v FROM kv WHERE k='sleep_carry'")["v"])
    assert carry[0] == "fidelity"
    run_id = rig.svc.sleep.start()                       # the next night starts with the carried jobs
    st = json.loads(rig.svc.db.query_one("SELECT v FROM kv WHERE k='sleep_state'")["v"])
    assert st["jobs"][0] == "fidelity" and st["run_id"] == run_id


def test_generation_options_are_capped_and_a_retry_samples_with_a_new_seed(rig):
    svc = rig.svc
    first = svc.observer.gen_options(2, {})
    assert first["temperature"] == 0 and first["seed"] == 42 and first["num_predict"] == 3000
    retry = svc.observer.gen_options(2, {"_fails": {"2": 1}})
    assert retry["temperature"] == 0.2 and retry["seed"] == 43 and retry["num_predict"] == 3000
    assert svc.observer.gen_options(1, {"_fails": {"2": 3}})["temperature"] == 0      # failures at another gear do not count
