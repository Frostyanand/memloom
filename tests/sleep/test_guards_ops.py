"""Sleep guards (16.2) and delta ops (16.3): protected items, change log + byte-identical revert, abort thresholds."""
import json

import pytest

from memfab.sleep import guards, ops
from memfab.sleep.guards import RunCtx


def _apply(rig, run_id, op_list, idm, allowed, job="dedupe"):
    ctx = RunCtx(run_id, rig.svc.cfg, job=job)
    out = rig.svc.db.write(lambda c: ops.apply_ops(rig.svc, c, ctx, op_list, idm, allowed, unit={"namespace": "dev/jarvis"}))
    return out, ctx


def _idm(rig, *mids):
    idm = ops.IdMap()
    for m in mids:
        idm.add_mem(m)
    return idm


def test_merge_supersedes_olds_and_revert_is_byte_identical(rig):
    a = rig.add("We use SQLite for the memory store", entity="Jarvis", evidence=[])
    b = rig.add("The memory store uses SQLite as its database", entity="Jarvis")
    rig.add("The exporter writes CSV only", entity="Jarvis")
    before = rig.sums()
    run = rig.run()
    out, ctx = _apply(rig, run, [{"op": "MERGE", "ids": ["m1", "m2"], "text": "The memory store uses SQLite as its database"}],
                      _idm(rig, a, b), ("MERGE", "NOOP"))
    assert out["applied"] == 1, ctx.stats
    assert rig.row(a)["status"] == "superseded" and rig.row(b)["superseded_by"] == rig.row(a)["superseded_by"]
    new = rig.row(a)["superseded_by"]
    assert rig.row(new)["extractor"] == "sleep:dedupe" and rig.row(new)["run_id"] == run and rig.row(new)["trust"] != "S0"
    assert rig.sums() != before
    r = guards.revert(rig.svc, run)
    assert r["reverted"] > 0
    assert rig.sums() == before                                   # tracked tables, FTS and vector placement
    assert rig.row(new) is None
    assert rig.svc.db.query_one("SELECT status FROM run WHERE run_id=?", (run,))["status"] == "reverted"
    assert rig.svc.db.query_one("SELECT COUNT(*) c FROM change_log WHERE run_id=?", (run,))["c"] == 0


def test_protected_items_are_never_written_only_suggested(rig):
    s0 = rig.add("The owner said: never use Redis", trust="S0")
    pinned = rig.add("Pinned fact about the exporter", pinned=True)
    core = rig.add("Core autobiographical fact", subtype="autobiographical", ns="life")
    ok = rig.add("Some ordinary decision about caching")
    before = rig.sums()
    run = rig.run()
    for protected in (s0, pinned, core):
        out, ctx = _apply(rig, run, [{"op": "FLAG_CONFLICT", "ids": ["m1", "m2"], "explanation": "x"},
                                     {"op": "SUPERSEDE", "old_id": "m1", "new_text": "something else entirely here", "reason": "r"},
                                     {"op": "MERGE", "ids": ["m1", "m2"], "text": "ordinary decision about caching"}],
                          _idm(rig, protected, ok), ("FLAG_CONFLICT", "SUPERSEDE", "MERGE"))
        assert ctx.stats["blocked:protected"] >= 1
        assert rig.row(protected)["status"] == "active" and rig.row(protected)["superseded_by"] is None
    kinds = {r["kind"] for r in rig.svc.db.query("SELECT kind FROM review_item")}
    assert "sleep_suggestion" in kinds
    # FLAG_CONFLICT on a mixed pair disputes the unprotected one only and still files a review item
    assert rig.row(ok)["status"] in ("active", "disputed")
    guards.revert(rig.svc, run)
    assert rig.sums() == before


def test_unknown_ids_ungrounded_text_and_disallowed_ops_are_dropped(rig):
    a = rig.add("We deploy with the blue green strategy", entity="Jarvis")
    b = rig.add("Deploys use a blue green strategy", entity="Jarvis")
    run = rig.run()
    out, ctx = _apply(rig, run, [
        {"op": "MERGE", "ids": ["m1", "m9"], "text": "We deploy with the blue green strategy"},          # unknown id
        {"op": "MERGE", "ids": ["m1", "m2"], "text": "Completely invented statement about quantum databases"},
        {"op": "PROMOTE", "id": "m1", "to_subtype": "procedure", "text": "x"},                          # not allowed in this job
        {"op": "NOOP"}], _idm(rig, a, b), ("MERGE", "NOOP"))
    assert out["applied"] == 0 and out["dropped"] == 3
    assert ctx.stats["drop:unknown_or_short_ids"] == 1 and ctx.stats["drop:ungrounded_text"] == 1
    assert rig.row(a)["status"] == "active" and rig.row(b)["status"] == "active"


def test_supersede_needs_trust_and_recency_otherwise_it_becomes_a_conflict(rig):
    old = rig.add("Use Postgres for storage", trust="S1", day="2026-01-01T00:00:00.000Z")
    low = rig.add("Use MySQL for storage", trust="S2", day="2026-02-01T00:00:00.000Z")     # newer but lower trust
    good = rig.add("Use SQLite for storage", trust="S1", day="2026-03-01T00:00:00.000Z")   # newer, same trust
    run = rig.run()
    out, ctx = _apply(rig, run, [{"op": "SUPERSEDE", "old_id": "m1", "new_id": "m2"}], _idm(rig, old, low), ("SUPERSEDE",),
                      job="conflicts")
    assert rig.row(old)["status"] == "disputed" and rig.row(low)["status"] == "disputed"
    assert rig.svc.db.query_one("SELECT COUNT(*) c FROM review_item WHERE kind='conflict'")["c"] == 1
    old2 = rig.add("Use Oracle for storage", trust="S1", day="2026-01-05T00:00:00.000Z")
    out, ctx = _apply(rig, run, [{"op": "SUPERSEDE", "old_id": "m1", "new_id": "m2"}], _idm(rig, old2, good), ("SUPERSEDE",),
                      job="conflicts")
    assert rig.row(old2)["status"] == "superseded" and rig.row(old2)["superseded_by"] == good
    assert rig.row(old2)["valid_to"].startswith("2026-03-01")


def test_confirm_requires_real_corroboration_in_two_streams(rig):
    from memfab.store import memory as M
    tent = rig.add("The owner prefers dark mode in editors", subtype="preference", status="tentative")
    run = rig.run()
    out, ctx = _apply(rig, run, [{"op": "CONFIRM", "id": "m1"}], _idm(rig, tent), ("CONFIRM",), job="corroborate")
    assert ctx.stats["drop:not_corroborated"] == 1 and rig.row(tent)["status"] == "tentative"


def test_abort_thresholds_invalidation_ratio_delete_and_summary_drop(rig):
    mids = [rig.add(f"Decision number {i} about the module layout and naming", entity="Jarvis") for i in range(12)]
    base = rig.svc.db.write(guards.active_base)
    run = rig.run()
    ctx = RunCtx(run, rig.svc.cfg, job="conflicts")
    assert rig.svc.db.write(lambda c: guards.check_abort(c, run, base, rig.svc.cfg)) is None
    rig.svc.db.write(lambda c: [ctx.set_status(c, m, "disputed") for m in mids[:3]])          # 3 / 12 = 25 % > 15 %
    reason = rig.svc.db.write(lambda c: guards.check_abort(c, run, base, rig.svc.cfg))
    assert reason and "invalidate" in reason
    run2 = rig.run()
    ctx2 = RunCtx(run2, rig.svc.cfg)
    rig.svc.db.write(lambda c: ctx2.set_status(c, mids[5], "disputed"))                          # 1 / 12 = 8 %: fine
    assert rig.svc.db.write(lambda c: guards.check_abort(c, run2, base, rig.svc.cfg)) is None
    rig.svc.db.write(lambda c: ctx2._log(c, "memory", {"mem_id": "x"}, "delete", {"mem_id": "x"}, None))
    assert "deleted" in rig.svc.db.write(lambda c: guards.check_abort(c, run2, base, rig.svc.cfg))


def test_summary_op_is_grounded_versioned_and_drop_rule_aborts(rig):
    ids_ = [rig.add(f"The exporter handles format number {i} using a streaming writer", entity="Jarvis") for i in range(8)]
    idm = _idm(rig, *ids_)
    run = rig.run()
    shorts = [f"m{i + 1}" for i in range(8)]
    text = "The exporter handles many formats using a streaming writer for each of them."
    out, ctx = _apply(rig, run, [{"op": "SUMMARY", "level": "project", "scope_id": "jarvis", "text": text, "child_ids": shorts}],
                      idm, ("SUMMARY",), job="summaries")
    assert out["applied"] == 1
    run2 = rig.run()
    out, ctx = _apply(rig, run2, [{"op": "SUMMARY", "level": "project", "scope_id": "jarvis", "text": text, "child_ids": shorts[:4]}],
                      idm, ("SUMMARY",), job="summaries")
    assert out["applied"] == 1
    cur = rig.svc.db.query("SELECT version, is_current FROM summary WHERE scope_id='jarvis' ORDER BY version")
    assert [(r["version"], r["is_current"]) for r in cur] == [(1, 0), (2, 1)]
    reason = rig.svc.db.write(lambda c: guards.check_abort(c, run2, {}, rig.svc.cfg))
    assert reason and "summary" in reason                     # dropped 50 % of its previous children
    guards.revert(rig.svc, run2)
    assert [(r["version"], r["is_current"]) for r in rig.svc.db.query("SELECT version, is_current FROM summary")] == [(1, 1)]


def test_link_edge_and_entity_desc_are_tracked_and_revertable(rig):
    a = rig.add("The router forwards chat requests to the cloud tiers", entity="Router", kind="module")
    ent = rig.svc.db.query_one("SELECT entity_id FROM entity WHERE name='Router'")["entity_id"]
    before = rig.sums()
    run = rig.run()
    idm = _idm(rig, a)
    e1 = idm.add_ent(ent)
    out, ctx = _apply(rig, run, [
        {"op": "LINK", "mem_id": "m1", "entity": "CloudTiers", "kind": "service", "role": "object"},
        {"op": "EDGE", "mem_id": "m1", "src": e1, "rel": "forwards to", "dst": "CloudTiers", "fact_text": "Router forwards chat to the cloud tiers"},
        {"op": "ENTITY_DESC", "entity_id": e1, "description": "The Router module forwards chat requests to the cloud tiers."},
    ], idm, ("LINK", "EDGE", "ENTITY_DESC"), job="reflect")
    assert out["applied"] == 3, ctx.stats
    assert rig.svc.db.query_one("SELECT COUNT(*) c FROM edge")["c"] == 1
    assert rig.svc.db.query_one("SELECT description FROM entity WHERE entity_id=?", (ent,))["description"]
    guards.revert(rig.svc, run)
    assert rig.sums() == before
    assert rig.svc.db.query_one("SELECT COUNT(*) c FROM edge")["c"] == 0


def test_supersede_rewrite_must_be_supported_by_the_item_or_its_evidence(rig):
    old = rig.add("Use Postgres for storage in the exporter", trust="S2")
    run = rig.run()
    out, ctx = _apply(rig, run, [{"op": "SUPERSEDE", "old_id": "m1", "new_text": "Rewritten by the reflector without any evidence", "reason": "x"}],
                      _idm(rig, old), ("SUPERSEDE",), job="conflicts")
    assert out["applied"] == 0 and ctx.stats["drop:ungrounded_text"] == 1 and rig.row(old)["status"] == "active"
    out, ctx = _apply(rig, run, [{"op": "SUPERSEDE", "old_id": "m1", "new_text": "Use Postgres for storage in the exporter module", "reason": "clarified"}],
                      _idm(rig, old), ("SUPERSEDE",), job="conflicts")
    assert out["applied"] == 1 and rig.row(old)["status"] == "superseded"


def test_summary_accepts_description_and_promote_accepts_fact_text(rig):
    a = rig.add("The Ember project switched search index from Nginx to Loguru", trust="S2")
    b = rig.add("The Ember project uses Redis for audit trails on Windows", trust="S2")
    c = rig.add("The Ember project uses Loguru for search index on Windows", trust="S2")
    run = rig.run()
    idm = _idm(rig, a, b, c)
    out, ctx = _apply(rig, run, [{
        "op": "SUMMARY", "level": "project", "scope_id": "dev/ember", "child_ids": ["m1", "m2"],
        "description": "The Ember project switched its search index to Loguru and uses Redis for audit trails on Windows.",
    }], idm, ("SUMMARY",), job="summaries")
    assert out["applied"] == 1, ctx.stats
    out2, ctx2 = _apply(rig, run, [{
        "op": "PROMOTE", "id": "m1", "ids": ["m2", "m3"], "to_subtype": "procedure",
        "fact_text": "Ember uses Loguru for search index and Redis for audit trails on Windows.",
    }], idm, ("PROMOTE",), job="reflect")
    assert out2["applied"] == 1, ctx2.stats
