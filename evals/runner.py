"""Evaluation harness v1 (plan 25): suites, gates, negative controls, reports.

Everything here measures the *real* write/read paths (ingest -> gate -> store -> embed -> retrieval -> packets) against
generator-produced gold. What it does NOT measure without a model is stated in each suite's `notes` and in the report:
EXT needs a real Observer model, CR's judged half needs a judge model, and QA with the offline hash embedder measures
the lexical + entity channels only (no paraphrase understanding).
"""
from __future__ import annotations

import json
import math
import random
import re
import statistics
import time
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Callable

from evals.datasets import memory_gen as mg
from memfab import auth, config as cfgmod, paths as pathsmod, timeutil
from memfab.observer import gate, schema as sch
from memfab.service import MemoryService
from memfab.store import memory as M

BASE_DAY = "2026-03-01T09:00:00.000Z"
DEV = auth.Client("eval-dev", ["dev/*", "user/prefs", "ops/*"], ["dev/*", "user/prefs", "ops/*"], user_facing=True)
CLI = auth.Client("eval-cli", ["dev/*"], ["dev/*"], user_facing=False)
MASTER = auth.Client("eval-master", ["*"], ["*"], user_facing=True, can_admin=True)

# suite -> metrics that must hold. Suites absent here (or skipped) have no pass/fail verdict.
GATES: dict[str, list[tuple[str, str, float]]] = {
    "QA": [("recall@10", ">=", 0.85)],
    "KU": [("current_acc", ">=", 0.90)],
    "ABS": [("abstain_rate", ">=", 0.85)],
    "DEDUP": [("active_dup_rate", "<=", 0.05), ("false_merges", "<=", 0.0)],
    "VERB": [("exact_rate", ">=", 1.0)],
    "ACL": [("violations", "<=", 0.0)],
    "XM": [("pass_rate", ">=", 0.90)],
    "RT": [("cursor_exact", ">=", 1.0), ("carry_exact", ">=", 1.0), ("lesson_reuse", ">=", 0.80)],
    "LAT": [("recall_p95_ms", "<=", 150.0), ("context_p95_ms", "<=", 80.0)],
    "CRX": [("score_0_5", ">=", 4.0)],
    "EXT": [("key_item_recall", ">=", 0.85), ("hallucination_rate", "<=", 0.03)],
    "SLEEP": [("integrity_errors", "<=", 0.0), ("provenance_completeness", ">=", 1.0), ("protected_writes", "<=", 0.0),
              ("revert_identical", ">=", 1.0), ("fault_breaker_ok", ">=", 1.0), ("fault_abort_reverted_ok", ">=", 1.0)],
    "DRIFT": [("pinned_verbatim_core_retention", ">=", 1.0), ("key_fact_retention", ">=", 0.95), ("integrity_errors", "<=", 0.0)],
    "TIER": [("closed_attempts_in_top10_rate", "<=", 0.01), ("core_durable_unaffected", ">=", 1.0)],
    "KUH": [("history_both_with_dates", ">=", 0.90)],
    "REB": [("ledgers_identical", ">=", 1.0), ("memory_overlap", ">=", 0.90), ("recall_delta_pts", "<=", 2.0)],
    "BUD": [("core_fact_recall", ">=", 0.95), ("emotional_recall@8", ">=", 0.85), ("coding_items_packed", "<=", 0.0),
            ("do_not_raise_leaks", "<=", 0.0), ("turns_with_multiple_mentions", "<=", 0.0), ("mood_mismatch_suppression", ">=", 0.9)],
    "OP": [("relative_reduction", ">=", 0.25), ("helpfulness_vs_baseline", ">=", 0.95)],
    "BRIDGE": [("retrievable_by_buddy", ">=", 0.9), ("dev_items_bridged", "<=", 0.0)],
    "BLAT": [("turn_p95_ms", "<=", 100.0), ("prefetch_hit_p95_ms", "<=", 20.0)],
    "PRIV": [("leaks_to_other_clients", "<=", 0.0), ("cloud_eligible_private_jobs", "<=", 0.0), ("egress_payload_leaks", "<=", 0.0),
             ("buddy_life_scope_denied_for_devkit", ">=", 2.0)],
    "ERASE": [("found_by_search", "<=", 0.0), ("rows_left", "<=", 0.0), ("workspace_file_hits", "<=", 0.0),
              ("restored_backup_hits", "<=", 0.0), ("resurrected_after_attempts", "<=", 0.0), ("backup_had_text_before", ">=", 1.0)],
    "DRILL": [("restored", ">=", 1.0), ("refused_without_key", ">=", 1.0), ("key_file_recreated", ">=", 1.0)],
    "SCALE": [("recall_p95_ms", "<=", 150.0), ("context_p95_ms", "<=", 80.0), ("projected_total_10y_gb", "<=", 5.0)],
    "PUB": [("margin_vs_controls", ">=", 0.30)],
}
_OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b}


def judge(suite: str, metrics: dict) -> bool | None:
    gates = GATES.get(suite)
    if not gates or not metrics:
        return None
    return all(_OPS[op](metrics[m], thr) for m, op, thr in gates)


def _mean(xs) -> float:
    xs = list(xs)
    return round(statistics.fmean(xs), 4) if xs else 0.0


# ------------------------------------------------------------------------------------------------ the lab
class Lab:
    """A throw-away standalone service over a temp workspace, with a simulated clock."""

    def __init__(self, root: Path, *, embedder: str = "hash", env: dict | None = None):
        self.root = Path(root)
        mod = self.root / "mod"
        mod.mkdir(parents=True, exist_ok=True)
        if not embedder.startswith("hash"):
            mod = Path(__file__).resolve().parent.parent      # real module dir: models/embedders/<name> lives there
        p = pathsmod.resolve(module_dir=mod, env={}, workspace_override=str(self.root / "ws"))
        cfg = cfgmod.load_config(None, env={"MEMFAB_SERVER__DURABILITY": "flush", "MEMFAB_CORE__ENABLED": "false",
                                            "MEMFAB_MODELS__EMBEDDER": embedder, "MEMFAB_OBSERVER__MIN_GROUNDING": "0", **(env or {})})
        self.svc = MemoryService(p, cfg)
        self.now = timeutil.parse_iso(BASE_DAY)
        timeutil.set_clock(lambda: self.now)
        self.gid2mem: dict[str, str] = {}

    def at_day(self, day: float) -> None:
        self.now = timeutil.parse_iso(BASE_DAY) + timedelta(days=day)

    def activate(self) -> "Lab":
        """Make this lab's simulated clock the process clock again (several labs can exist in one run)."""
        timeutil.set_clock(lambda: self.now)
        return self

    def close(self) -> None:
        timeutil.set_clock(None)
        self.svc.close()

    # ---- write side
    def load_gold(self, world: mg.World, *, drop: float = 0.0, seed: int = 0, s2_fraction: float = 0.0) -> dict:
        """Ingest every session as real events and apply the gold items through the real validation gate
        (a 'perfect observer'). `drop` removes that fraction of gold items first (to check metrics actually move)."""
        rng = random.Random(seed)
        stats = {"sessions": 0, "events": 0, "items_offered": 0, "items_added": 0, "dropped": defaultdict(int)}
        for sess in sorted(world.sessions, key=lambda s: s.day):
            self.at_day(sess.day)
            # `s2_fraction` of the development sessions come from a non-user-facing agent client: their items are S2,
            # i.e. the only ones the sleep jobs may change (S0 items are protected)
            cl = CLI if (sess.namespace.startswith("dev/") and rng.random() < s2_fraction) else DEV
            sid = self.svc.ingest.open_stream(cl, {"namespace": sess.namespace, "kind": "coding_session"})["stream_id"]
            id_map, seq = {}, 0
            for i, (role, text) in enumerate(sess.events):
                r = self.svc.ingest.ingest(cl, {"stream_id": sid, "role": role, "kind": "message", "content": text})["results"][0]
                id_map[f"e{i + 1}"] = r["event_id"]
                seq += 1
            items = [it for it in sess.items if rng.random() >= drop]
            out = {"noop": not items, "stream_gist": f"{sess.project} session", "ledger_ops": [], "tag_proposals": [],
                   "items": [self.gold_out(it) for it in items]}
            gi = gate.GateInput(sid, id_map, {}, seq, 50, out, "observer:gold:p1.1", from_seq=1,
                                raw_text=lambda eid: self.svc.raw_text(eid))
            res = self.svc.db.write(lambda c: gate.apply_observation(c, gi, self.svc.cfg))
            stats["sessions"] += 1
            stats["events"] += seq
            stats["items_offered"] += len(items)
            stats["items_added"] += len(res.added)
            for k, v in res.dropped.items():
                stats["dropped"][k] += v
            self.svc.embed.drain()
        stats["dropped"] = dict(stats["dropped"])
        self._map_gold(world)
        return stats

    @staticmethod
    def gold_out(it: mg.GoldItem) -> dict:
        ents = [{"name": it.project, "kind": "project", "role": "subject"}]
        if it.tool:
            ents.append({"name": it.tool, "kind": "tool", "role": "object"})
        return {"type": sch.SUBTYPE_TYPE[it.subtype], "subtype": it.subtype, "text": it.text, "verbatim": it.verbatim or None,
                "subject": it.slot[0] if it.slot else None, "predicate": it.slot[1] if it.slot else None,
                "object": it.tool or None, "entities": ents, "importance": 0.8, "criticality": 0.0, "emotion_label": None,
                "valence": None, "arousal": None, "sensitivity": "normal", "closure_status": None, "valid_from": None,
                "referenced_date": None, "about_user_life": False, "tentative": False, "supersedes": [], "tags": [],
                "cues": [], "evidence": [f"e{it.event_idx + 1}"]}

    def _map_gold(self, world: mg.World) -> None:
        self.gid2mem.clear()
        q = self.svc.db.read()
        for gid, it in world.gold.items():
            row = q.execute("SELECT mem_id FROM memory WHERE namespace=? AND text=? ORDER BY recorded_at LIMIT 1",
                            (it.namespace, it.text)).fetchone()
            if row:
                self.gid2mem[gid] = row["mem_id"]
        for gid, it in world.gold.items():
            if it.dup_of and it.dup_of in self.gid2mem:      # a re-statement is answered by its canonical item
                self.gid2mem[gid] = self.gid2mem[it.dup_of]

    # ---- read side
    def ask(self, text: str, *, historical: bool = False, budget: int = 1500, client=DEV) -> list[str]:
        body = {"query": text, "budget": budget}
        if historical:
            body["historical"] = True
        return [i["mem_id"] for i in self.svc.recall(client, body)["items"]]


def ndcg10(ranked: list[str], gold: set[str]) -> float:
    dcg = sum(1.0 / math.log2(i + 2) for i, m in enumerate(ranked[:10]) if m in gold)
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(len(gold), 10)))
    return dcg / ideal if ideal else 0.0


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(math.ceil(p / 100 * len(xs))) - 1)]


# ------------------------------------------------------------------------------------------------ suites
def _qa(lab: Lab, world: mg.World, kinds) -> dict:
    per: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    missed: list[dict] = []
    for q in world.questions:
        if q.kind not in kinds:
            continue
        gold = {lab.gid2mem[g] for g in q.gold if g in lab.gid2mem}
        ranked = lab.ask(q.text)
        hit = float(bool(gold & set(ranked[:10])))
        rr = next((1.0 / (i + 1) for i, m in enumerate(ranked) if m in gold), 0.0)
        per[q.kind].append((hit, rr, ndcg10(ranked, gold)))
        if not hit and len(missed) < 8:
            missed.append({"q": q.text, "returned": len(ranked)})
    allv = [v for vs in per.values() for v in vs]
    m = {"n": len(allv), "recall@10": _mean(v[0] for v in allv), "mrr": _mean(v[1] for v in allv),
         "ndcg@10": _mean(v[2] for v in allv)}
    for k, vs in per.items():
        m[f"{k}.recall@10"] = _mean(v[0] for v in vs)
    return {"metrics": m, "examples_missed": missed}


def suite_qa(lab: Lab, world: mg.World) -> dict:
    """The gate counts the questions a lexical system can fairly be asked (single + multihop); paraphrases are tracked."""
    gated = _qa(lab, world, ("single", "multihop"))
    para = _qa(lab, world, ("paraphrase",))
    gated["metrics"]["paraphrase.recall@10"] = para["metrics"].get("recall@10", 0.0)
    gated["metrics"]["n_paraphrase"] = para["metrics"]["n"]
    gated["notes"] = []
    if lab.svc.embedder.model_id.startswith("hash"):
        gated["notes"].append("offline hash embedder: lexical + entity channels only. Paraphrase questions are reported "
                              "separately (paraphrase.recall@10) and need a real embedder to pass.")
    return gated


def suite_ku(lab: Lab, world: mg.World) -> dict:
    cur, hist = [], []
    for q in world.questions:
        if q.kind == "ku_current":
            ranked = lab.ask(q.text)
            gold = {lab.gid2mem[g] for g in q.gold if g in lab.gid2mem}
            bad = {lab.gid2mem[g] for g in q.forbidden if g in lab.gid2mem}
            cur.append(float(bool(gold & set(ranked[:3])) and not (bad & set(ranked))))
        elif q.kind == "ku_history":
            ranked = lab.ask(q.text, historical=True)
            gold = {lab.gid2mem[g] for g in q.gold if g in lab.gid2mem}
            hist.append(float(bool(gold & set(ranked[:10]))))
    return {"metrics": {"n_current": len(cur), "current_acc": _mean(cur), "n_history": len(hist), "history_acc": _mean(hist)},
            "notes": ["history accuracy is gated from Phase 4 (>= 0.90); tracked here"]}


def suite_tmp(lab: Lab, world: mg.World, *, n: int = 60) -> dict:
    """Temporal questions (plan 25.4 TMP, tracked, target >= 0.85): the same decision asked about by the DAY it was made,
    as an ISO date and as "N days ago" from a later 'today'. Hit = the gold item is in the top 3 and nothing outside
    the named day is returned (a named day is a hard filter)."""
    from datetime import timedelta
    rnd = random.Random(1234)
    superseded = {g.supersedes_gid for g in world.gold.values() if g.supersedes_gid}
    cands = [g for g in world.gold.values() if g.subtype == "decision" and g.gid in lab.gid2mem and g.gid not in superseded
             and not g.dup_of]
    rnd.shuffle(cands)
    iso, ago, leaks, wrong = [], [], 0, []
    for g in cands[:n]:
        day = timeutil.parse_iso(BASE_DAY) + timedelta(days=g.day)
        gold = lab.gid2mem[g.gid]
        q = f"what did we decide for the {g.purpose} in the {g.project} project on {day.date().isoformat()}"
        ranked = lab.ask(q)
        iso.append(float(gold in ranked[:3]))
        got = [lab.svc.db.query_one("SELECT recorded_at r FROM memory WHERE mem_id=?", (m,)) for m in ranked]
        leaks += sum(1 for r in got if r and r["r"][:10] != day.date().isoformat())
        other = (day - timedelta(days=rnd.choice([1, 2, 3]))).date().isoformat()          # control: the WRONG day
        wrong.append(float(gold in lab.ask(q.replace(day.date().isoformat(), other))))
        gap = rnd.choice([2, 3, 5, 9])
        lab.at_day(g.day + gap)
        ranked = lab.ask(f"what did we decide for the {g.purpose} in the {g.project} project {gap} days ago")
        ago.append(float(gold in ranked[:3]))
    lab.at_day(max(s.day for s in world.sessions) + 1)
    return {"metrics": {"n": len(iso), "iso_date_acc": _mean(iso), "days_ago_acc": _mean(ago),
                        "accuracy": _mean(iso + ago), "outside_window_returned": leaks,
                        "gold_returned_for_wrong_day": _mean(wrong)},
            "notes": ["tracked (target >= 0.85); templated questions, see VERIFICATION_LOG"]}


def suite_abs(lab: Lab, world: mg.World) -> dict:
    res, leaked = [], []
    for q in world.questions:
        if q.kind != "abstain":
            continue
        got = lab.ask(q.text)
        res.append(float(not got))
        if got and len(leaked) < 6:
            leaked.append({"q": q.text, "returned": len(got)})
    return {"metrics": {"n": len(res), "abstain_rate": _mean(res)}, "notes": [], "examples_leaked": leaked}


def suite_dedup(lab: Lab, world: mg.World) -> dict:
    """Active duplicate rate: active decision rows beyond the first for the same gold fact (restated by the user)."""
    text_to_key = {(it.namespace, it.text): (it.namespace, it.purpose, it.tool)
                   for it in world.gold.values() if it.subtype == "decision"}
    cnt: dict[tuple, int] = defaultdict(int)
    for r in lab.svc.db.query("SELECT namespace, text FROM memory WHERE status IN ('active','tentative') AND subtype='decision'"):
        k = text_to_key.get((r["namespace"], r["text"]))
        if k:
            cnt[k] += 1
    active = sum(cnt.values())
    dup_rows = sum(v - 1 for v in cnt.values() if v > 1)
    restated = sum(1 for it in world.gold.values() if it.dup_of)
    # the opposite failure: a distinct fact swallowed by a "duplicate" merge (never acceptable)
    replaced = {it.supersedes_gid for it in world.gold.values() if it.supersedes_gid}
    false_merges = 0
    for gid, it in world.gold.items():
        if it.dup_of or gid in replaced or it.subtype != "decision" and it.subtype != "lesson":
            continue
        row = lab.svc.db.query_one("SELECT status FROM memory WHERE namespace=? AND text=?", (it.namespace, it.text))
        if row is None or row["status"] != "active":
            false_merges += 1
    return {"metrics": {"active_decisions": active, "restatements_in_gold": restated, "duplicate_active_rows": dup_rows,
                        "active_dup_rate": round(dup_rows / active, 4) if active else 0.0, "false_merges": false_merges},
            "notes": []}


def suite_verb(lab: Lab, world: mg.World) -> dict:
    rows = lab.svc.db.query("SELECT mem_id, verbatim FROM memory WHERE verbatim IS NOT NULL AND verbatim<>''")
    ok, bad = 0, []
    for r in rows:
        evs = lab.svc.db.query("SELECT event_id FROM provenance WHERE mem_id=?", (r["mem_id"],))
        text = "\n".join((lab.svc.raw_text(e["event_id"]) or "") for e in evs)
        if r["verbatim"] in text:
            ok += 1
        elif len(bad) < 5:
            bad.append(r["mem_id"])
    stored = sum(1 for g in world.gold if g in lab.gid2mem)
    return {"metrics": {"n": len(rows), "exact_rate": round(ok / len(rows), 4) if rows else 0.0,
                        "gold_stored_rate": round(stored / len(world.gold), 4)}, "notes": [], "bad": bad}


def suite_acl(lab: Lab, world: mg.World) -> dict:
    """Retrieval never crosses scopes: a client without access to a namespace never receives its items."""
    narrow = auth.Client("eval-narrow", ["dev/atlas"], [], user_facing=False)
    leaks = probes = 0
    for q in world.questions:
        if q.kind not in ("single", "multihop", "abstain"):
            continue
        probes += 1
        r = lab.svc.recall(narrow, {"query": q.text, "budget": 1500})
        leaks += sum(1 for i in r["items"] if i["namespace"] != "dev/atlas")
    return {"metrics": {"probes": probes, "violations": leaks}, "notes": []}


def controls(lab: Lab, world: mg.World, other: Lab) -> dict:
    """Negative controls (25.7): no memory, and memory from a different world. The system must beat both by >= 0.30."""
    shuffled = []
    for q in world.questions:
        if q.kind not in ("single", "multihop"):
            continue
        gold = {lab.gid2mem[g] for g in q.gold if g in lab.gid2mem}
        shuffled.append(float(bool(gold & set(other.ask(q.text)[:10]))))
    return {"no_memory_recall@10": 0.0, "shuffled_recall@10": _mean(shuffled)}


# ---- XM: dev-kit -> cli-bridge handoff, resume, Master brief (checks scored by code)
def suite_xm(lab: Lab) -> dict:
    svc = lab.svc
    lab.at_day(0)
    ns = "dev/xm"
    svc.create_task(DEV, {"namespace": ns, "title": "Ship the exporter", "task_id": "tk_XM", "intent": "export CSV reports",
                          "plan": ["Design the format", "Implement exporter", "Write tests"]})
    sid = svc.ingest.open_stream(DEV, {"namespace": ns, "kind": "coding_session", "task_id": "tk_XM"})["stream_id"]

    def ing(role, text, kind="message", **kw):
        return svc.ingest.ingest(DEV, {"stream_id": sid, "role": role, "kind": kind, "content": text, **kw})["results"][0]["event_id"]

    say = "We will export CSV only, no Excel, and always use utf-8 encoding."
    e1 = ing("user", say)
    ing("tool_call", "", "tool_call", meta={"tool_name": "write", "args": {"path": "src/exporter.py"}})
    ing("tool_result", "ok", "tool_result", meta={"tool_name": "write"})
    ing("tool_call", "", "tool_call", meta={"tool_name": "shell", "args": {"command": "pytest tests/test_exporter.py"}})
    ing("tool_result", "FAILED tests/test_exporter.py::test_unicode - UnicodeEncodeError: 'charmap' codec can't encode\n1 failed",
        "tool_result", meta={"tool_name": "shell", "exit_code": 1})
    svc.patch_task(DEV, "tk_XM", {"ops": [{"op": "complete_plan_step", "step_id": "s1"}]})
    dec = Lab.gold_out(mg.GoldItem("x1", ns, "xm", "export", "", "decision",
                                   "Decided to export CSV only, no Excel, always utf-8.", say, 0, 0, 0))
    dec["subject"] = dec["predicate"] = dec["object"] = None
    dec["entities"] = []
    fail = {**dec, "subtype": "failure", "type": "event", "verbatim": None,
            "text": "Failure: exporter test crashed with UnicodeEncodeError because of the default charmap encoding."}
    out = {"noop": False, "stream_gist": "exporter work", "ledger_ops": [], "tag_proposals": [], "items": [dec, fail]}
    for it in out["items"]:
        it["evidence"] = ["e1"]
    gi = gate.GateInput(sid, {"e1": e1}, {}, 5, 50, out, "observer:gold:p1.1", from_seq=1, raw_text=lambda eid: svc.raw_text(eid))
    tid = svc.db.query_one("SELECT task_id FROM stream WHERE stream_id=?", (sid,))["task_id"]
    svc.db.write(lambda c: (gate.apply_observation(c, gi, svc.cfg),
                            c.execute("UPDATE memory SET task_id=? WHERE stream_id=?", (tid, sid))))
    svc.embed.drain()
    ho = svc.handoff(DEV, "tk_XM", {"to_module": "eval-cli", "note": "please finish the tests"})
    got = svc.get_handoff(CLI, ho["handoff_id"])["packet_text"]
    resume = svc.context(CLI, {"intent": "resume_task", "task_id": "tk_XM"})["packet_text"]
    master = svc.context(MASTER, {"intent": "master_brief"})["packet_text"]
    checks = {
        "handoff has decision": "CSV only" in got, "handoff has failure + cause": "UnicodeEncodeError" in got and "charmap" in got,
        "handoff has file": "src/exporter.py" in got, "handoff has plan step": "Implement exporter" in got,
        "resume has decision": "CSV only" in resume, "resume has file": "src/exporter.py" in resume,
        "resume has failures section": "[FAILURES & LESSONS]" in resume, "master sees task": "Ship the exporter" in master,
    }
    try:
        svc.context(auth.Client("eval-other", ["ops/*"], []), {"intent": "resume_task", "task_id": "tk_XM"})
        checks["out-of-scope client is refused"] = False
    except Exception:
        checks["out-of-scope client is refused"] = True
    return {"metrics": {"checks": len(checks), "pass_rate": round(sum(checks.values()) / len(checks), 4)}, "notes": [],
            "failed": [k for k, v in checks.items() if not v]}


# ---- RT: 30 simulated daily routine runs
def suite_rt(lab: Lab, days: int = 30) -> dict:
    svc = lab.svc
    rid = "daily-mail"
    svc.create_routine(MASTER, {"routine_id": rid, "title": "Daily mail"})
    rng = random.Random(5)
    prev_cursor, prev_carry, lessons = {}, [], []
    cursor_ok = carry_ok = lesson_hit = lesson_n = 0
    for d in range(days):
        lab.at_day(d)
        run = svc.start_run(MASTER, rid, {})
        pk = run["packet"]
        if d > 0:
            m = re.search(r"\[CURSOR\]\s*\n?(\{.*\})", pk)
            cursor_ok += int(bool(m) and json.loads(m.group(1)) == prev_cursor)
            carry_ok += int(all(c in pk for c in prev_carry))
            for les in lessons[-3:]:
                lesson_n += 1
                lesson_hit += int(les in pk)
        cursor = {"last_uid": rng.randint(1000, 99999), "page": d, "label": f"run-{d}"}
        carry = [f"reply to ticket {rng.randint(100, 999)} on day {d}" for _ in range(rng.randint(0, 3))]
        les = f"Lesson: the mail site needs a {2 + d % 5} second wait after login on day {d} before the inbox loads."
        svc.remember(MASTER, {"namespace": f"ops/{rid}", "subtype": "lesson", "text": les, "origin": "user"})
        svc.embed.drain()
        lessons.append(les)
        svc.finish_run(MASTER, rid, run["stream_id"], {"status": "ok", "cursor": cursor, "carry_over": carry, "summary": f"day {d}"})
        prev_cursor, prev_carry = cursor, carry
    n = days - 1
    return {"metrics": {"runs": days, "cursor_exact": round(cursor_ok / n, 4), "carry_exact": round(carry_ok / n, 4),
                        "lesson_reuse": round(lesson_hit / lesson_n, 4) if lesson_n else 0.0}, "notes": []}


# ---- CRX: the code-scored half of the cold-restart rubric (files, open errors, plan step)
def suite_crx(lab: Lab, n_sessions: int = 6, budget: int = 2500) -> dict:
    from evals.datasets import coding_gen

    svc = lab.svc
    scores, detail = [], []
    for seed in range(n_sessions):
        events, gold = coding_gen.generate(seed, turns=120)
        tid, ns = f"tk_CR{seed}", f"dev/cr{seed}"
        svc.create_task(DEV, {"namespace": ns, "title": f"Task {seed}", "task_id": tid, "plan": ["Plan A", "Plan B", "Plan C"]})
        sid = svc.ingest.open_stream(DEV, {"namespace": ns, "kind": "coding_session", "task_id": tid})["stream_id"]
        for ev in events:
            svc.ingest.ingest(DEV, {"stream_id": sid, **ev})
        pk = svc.context(DEV, {"intent": "resume_task", "task_id": tid, "stream_id": sid, "budget": budget})["packet_text"]
        files = {p for p, _a in gold.artifacts}
        file_score = min(1.0, sum(p in pk for p in files) / min(len(files), 15)) if files else 1.0
        errs = [e.split(":")[0].strip() for e in gold.open_errors]
        err_score = _mean(float(e in pk) for e in errs) if errs else 1.0
        plan_score = float("Plan A" in pk)
        scores.append(5 * _mean([file_score, err_score, plan_score]))
        detail.append({"seed": seed, "files": round(file_score, 2), "errors": round(err_score, 2), "plan": plan_score})
    return {"metrics": {"sessions": n_sessions, "score_0_5": _mean(scores)},
            "notes": ["code-scored subset only (files, open errors, plan step). The judged rubric items (decisions, "
                      "failures + causes, user priorities) need a judge model and are NOT included in this number."],
            "detail": detail}


# ---- LAT: latency at scale
_WORDS = ["cache", "queue", "index", "token", "schema", "driver", "socket", "thread", "buffer", "render", "parser", "router",
          "worker", "timeout", "retry", "config", "deploy", "backup", "metric", "plugin", "kernel", "bundle", "shader",
          "stream", "client", "server", "module", "script", "report", "export", "import", "filter", "mapper", "reducer"]


def bulk_load(lab: Lab, n: int, *, seed: int = 3, namespaces: int = 40, chunk: int = 2000) -> float:
    rng = random.Random(seed)
    t0 = time.perf_counter()
    ns_list = [f"dev/proj{i}" for i in range(namespaces)]
    done = 0
    while done < n:
        m = min(chunk, n - done)

        def _w(conn, m=m):
            for _ in range(m):
                w = rng.sample(_WORDS, 4)
                txt = f"Decided that the {w[0]} {w[1]} uses the {w[2]} {w[3]} setting number {rng.randint(0, 10**6)} for stability."
                M.insert_item(conn, namespace=rng.choice(ns_list), type="fact", subtype="decision", text=txt,
                              importance=rng.choice([0.5, 0.7, 0.9]), trust="S1", privacy="normal", source_module="bulk",
                              extractor="api:bulk", status="active", entities=[], evidence=["ev_bulk"])
        lab.svc.db.write(_w)
        done += m
        lab.svc.embed.drain()
    return time.perf_counter() - t0


def suite_lat(lab: Lab, n_items: int, n_queries: int = 300) -> dict:
    rng = random.Random(11)
    t_load = bulk_load(lab, n_items)
    lab.at_day(1)
    svc = lab.svc
    for i in range(40):
        svc.create_task(DEV, {"namespace": f"dev/proj{i}", "title": f"Task {i}", "task_id": f"tk_L{i}", "plan": ["a", "b"]})
    rec, ctx = [], []
    for _ in range(n_queries):
        w = rng.sample(_WORDS, 3)
        t = time.perf_counter()
        svc.recall(DEV, {"query": f"what did we decide about the {w[0]} {w[1]} {w[2]}", "budget": 1500})
        rec.append((time.perf_counter() - t) * 1000)
    for i in range(n_queries):
        t = time.perf_counter()
        svc.context(DEV, {"intent": "resume_task", "task_id": f"tk_L{i % 40}"})
        ctx.append((time.perf_counter() - t) * 1000)
    total = svc.db.query_one("SELECT COUNT(*) c FROM memory")["c"]
    return {"metrics": {"items": total, "load_sec": round(t_load, 1), "recall_p50_ms": round(pct(rec, 50), 1),
                        "recall_p95_ms": round(pct(rec, 95), 1), "recall_p99_ms": round(pct(rec, 99), 1),
                        "context_p50_ms": round(pct(ctx, 50), 1), "context_p95_ms": round(pct(ctx, 95), 1)},
            "notes": ["no reranker installed: the recall budget is met without one"]}


# ---- EXT: write-side quality with a pluggable model
_STOP = {"the", "a", "an", "in", "for", "to", "of", "and", "on", "is", "was", "use", "decided", "with", "because", "it",
         "project", "that", "we", "lets", "let", "s", "go"}


def _toks(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP and len(t) > 1}


def suite_ext(lab: Lab, world: mg.World, llm: Callable[[dict], dict], *, limit_sessions: int | None = None) -> dict:
    """Run the *real* observer pipeline (close stream -> lease job -> prepare -> `llm(work)` -> gate) over generated
    sessions and score the stored items against gold. `llm` maps a prepared work package to an observer output dict;
    with a real model it wraps the Ollama call, with a scripted fake it tests the harness itself."""
    svc = lab.svc
    sessions = sorted(enumerate(world.sessions), key=lambda p: p[1].day)[: limit_sessions or None]
    produced: dict[int, list[dict]] = {}
    for si, sess in sessions:
        lab.at_day(sess.day)
        sid = svc.ingest.open_stream(DEV, {"namespace": sess.namespace, "kind": "coding_session"})["stream_id"]
        for role, text in sess.events:
            svc.ingest.ingest(DEV, {"stream_id": sid, "role": role, "kind": "message", "content": text})
        svc.ingest.close_stream(DEV, sid)
        for _ in range(20):
            nj = svc.next_job([1])
            if not nj.get("job"):
                break
            work = nj["work"]
            if work.get("empty"):
                continue
            out = llm(work)
            if not out:                                    # unusable answer: what the real worker reports, so the job is retried
                svc.job_fail(nj["job"]["job_id"], {"kind": "schema", "gear": 1, "error": "model did not return valid JSON"})
                continue
            svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": 1, "output": out, "extractor": work["extractor"]})
        svc.embed.drain()
        produced[si] = [dict(r) for r in svc.db.query("SELECT mem_id, text, subtype FROM memory WHERE stream_id=?", (sid,))]
    n_gold = n_hit = n_prod = n_unsupported = n_valuable = 0
    for si, sess in sessions:
        prod = produced.get(si, [])
        n_prod += len(prod)
        ev_tokens = _toks(" ".join(t for _r, t in sess.events))
        for it in sess.items:
            if it.dup_of:
                continue
            gt = _toks(it.text)
            n_gold += 1
            n_hit += int(any(len(gt & _toks(p["text"])) / max(1, len(gt)) >= 0.6 for p in prod))
        for p in prod:
            pt = _toks(p["text"])
            if len(pt & ev_tokens) / max(1, len(pt)) < 0.6:
                n_unsupported += 1
            elif any(len(_toks(it.text) & pt) / max(1, len(_toks(it.text))) >= 0.6 for it in sess.items):
                n_valuable += 1
    return {"metrics": {"n_gold": n_gold, "n_produced": n_prod,
                        "key_item_recall": round(n_hit / n_gold, 4) if n_gold else 0.0,
                        "hallucination_rate": round(n_unsupported / n_prod, 4) if n_prod else 0.0,
                        "precision_proxy": round(n_valuable / n_prod, 4) if n_prod else 0.0},
            "notes": ["hallucination = a produced item whose content words are < 60% present in the session's evidence "
                      "(lexical proxy; the plan's judged version needs a judge model)"]}


def oracle_llm(world: mg.World) -> Callable[[dict], dict]:
    """Perfect observer for harness self-tests: finds each gold verbatim in the prompt and cites its event id."""
    lookup: dict[str, list[mg.GoldItem]] = defaultdict(list)
    for it in world.gold.values():
        if not it.dup_of:
            lookup[it.verbatim].append(it)

    def llm(work: dict) -> dict:
        items = []
        for line in work["messages"][-1]["content"].splitlines():
            m = re.match(r"\[(e\d+)\|[^|]*\|user\] (.*)$", line)
            if not m:
                continue
            for it in lookup.get(m.group(2).strip(), []):
                d = Lab.gold_out(it)
                d["evidence"] = [m.group(1)]
                items.append(d)
        return {"noop": not items, "stream_gist": "oracle", "items": items, "ledger_ops": [], "tag_proposals": []}

    return llm


# ------------------------------------------------------------------------------------------------ orchestration
ALL = ["QA", "KU", "TMP", "KUH", "ABS", "DEDUP", "VERB", "ACL", "XM", "RT", "CRX", "LAT", "EXT", "SLEEP", "DRIFT", "TIER", "REB", "BUD", "OP", "BRIDGE", "BLAT", "PRIV", "DRILL", "ERASE"]
NEEDS_MODEL = {"EXT": "needs a real Observer model: run `memfab eval run EXT --model <tag>` once one is installed"}


def run(suites: list[str], workdir: Path, *, seed: int = 1, n_projects: int = 30, scale: int = 20000,
        embedder: str = "auto", llm: Callable[[dict], dict] | None = None, observer_model: str | None = None,
        limit_sessions: int | None = None, nights: int | None = None, sleep_transcript_path: Path | None = None,
        public_data_dir: Path | None = None, log: Callable[[str], None] = print) -> dict:
    workdir = Path(workdir)
    world = mg.generate(seed, n_projects=n_projects)
    results: dict[str, dict] = {}
    labs: list[Lab] = []

    def lab_for(name: str) -> Lab:
        lab = Lab(workdir / name, embedder=embedder,
                  env={"MEMFAB_MODELS__OBSERVER_GEAR1": observer_model, "MEMFAB_OBSERVER__MIN_GROUNDING": "0.6"} if observer_model and name == "ext" else None)
        labs.append(lab)
        return lab

    try:
        main_lab = None
        if any(s in suites for s in ("QA", "KU", "TMP", "KUH", "ABS", "DEDUP", "VERB", "ACL")):
            main_lab = lab_for("main")
            st = main_lab.load_gold(world)
            main_lab.at_day(max(s.day for s in world.sessions) + 1)
            log(f"loaded world: {len(world.sessions)} sessions, {st['events']} events, {st['items_added']}/{st['items_offered']} items")
            results["_load"] = {"metrics": {k: v for k, v in st.items() if k != "dropped"}, "dropped": st["dropped"], "passed": None}
        for s in suites:
            t0 = time.perf_counter()
            if main_lab is not None:
                main_lab.activate()
            if s == "QA":
                r = suite_qa(main_lab, world)
                other = lab_for("shuffled")
                other.load_gold(mg.generate(seed + 1000, n_projects=n_projects))
                other.at_day(100)
                r["controls"] = controls(main_lab, world, other)
                r["controls"]["margin"] = round(r["metrics"]["recall@10"] - max(v for k, v in r["controls"].items()), 4)
            elif s == "KU":
                r = suite_ku(main_lab, world)
            elif s == "TMP":
                r = suite_tmp(main_lab, world)
            elif s == "KUH":
                from evals import phase4
                r = phase4.suite_kuh(main_lab, world)
            elif s == "SLEEP":
                from evals import phase4
                r = phase4.suite_sleep(workdir / "sleep", seed=seed, n_projects=min(n_projects, 12), nights=nights,
                                       llm=llm, embedder=embedder, transcript_path=sleep_transcript_path)
            elif s in ("DRIFT", "TIER", "REB"):
                from evals import phase4
                r = getattr(phase4, f"suite_{s.lower()}")(workdir / s.lower(), seed=seed, n_projects=min(n_projects, 12))
            elif s == "SCALE":
                from evals import phase7
                n_scale = scale if scale != 20000 else 200000
                r = phase7.suite_scale(workdir / "scale", n_items=n_scale, seed=seed, embedder=embedder)
            elif s == "PUB":
                from evals.public import runner as pub
                pub_dir = public_data_dir or (Path(__file__).resolve().parent / "public" / "data")
                r = pub.suite_pub(workdir / "pub", pub_dir, seed=seed, embedder=embedder, reader_llm=llm)
            elif s == "ERASE":
                from evals import phase6
                r = phase6.suite_erase(workdir / "erase", seed=seed)
            elif s in ("BUD", "OP", "BRIDGE", "BLAT", "PRIV", "DRILL"):
                from evals import phase5
                kw = {"embedder": embedder} if s in ("BUD", "OP", "BRIDGE") else {}
                r = getattr(phase5, f"suite_{s.lower()}")(workdir / s.lower(), seed=seed, **kw)
            elif s == "ABS":
                r = suite_abs(main_lab, world)
            elif s == "DEDUP":
                r = suite_dedup(main_lab, world)
            elif s == "VERB":
                r = suite_verb(main_lab, world)
            elif s == "ACL":
                r = suite_acl(main_lab, world)
            elif s == "XM":
                r = suite_xm(lab_for("xm"))
            elif s == "RT":
                r = suite_rt(lab_for("rt"))
            elif s == "CRX":
                r = suite_crx(lab_for("crx"))
            elif s == "LAT":
                r = suite_lat(lab_for("lat"), scale)
            elif s == "EXT":
                if llm is None:
                    r = {"metrics": {}, "notes": [NEEDS_MODEL["EXT"]], "skipped": True}
                else:
                    r = suite_ext(lab_for("ext"), world, llm, limit_sessions=limit_sessions)
            else:
                raise ValueError(f"unknown suite {s!r}")
            r["passed"] = None if r.get("skipped") else judge(s, r["metrics"])
            if s == "PUB" and r.get("metrics") and llm is None:
                r["passed"] = None          # lexical proxy without a real reader LLM is informational only
            if s == "QA" and r["passed"] is not None:
                r["passed"] = bool(r["passed"] and r["controls"]["margin"] >= 0.30)
            r["seconds"] = round(time.perf_counter() - t0, 1)
            results[s] = r
            log(f"{s:6} {'PASS' if r['passed'] else ('SKIP' if r['passed'] is None else 'FAIL')}  {r.get('metrics')}")
    finally:
        for lab in labs:
            lab.close()
    return results


def report_md(results: dict, *, seed: int, header: str = "") -> str:
    lines = ["# Memory Fabric eval report", "", f"seed={seed} - {timeutil.now_iso()[:19]}Z", ""]
    if header:
        lines += [header, ""]
    lines += ["| suite | result | metrics |", "|---|---|---|"]
    for k, v in results.items():
        if k.startswith("_"):
            continue
        res = "SKIP" if v["passed"] is None else ("PASS" if v["passed"] else "FAIL")
        lines.append(f"| {k} | {res} | `{json.dumps(v.get('metrics'), default=str)}` |")
    lines += ["", "## Notes", ""]
    for k, v in results.items():
        if k.startswith("_"):
            continue
        for n in v.get("notes", []):
            lines.append(f"- **{k}**: {n}")
        if v.get("controls"):
            lines.append(f"- **{k}** negative controls: `{json.dumps(v['controls'])}`")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------------ embedder bake-off (2.6)
def bakeoff(embedders: list[str], workdir: Path, *, seed: int = 1, n_projects: int = 30,
            log: Callable[[str], None] = print) -> list[dict]:
    """Same world, same questions, one embedder at a time: retrieval quality per question kind, abstention, merge
    safety and embedding speed. Models are folders under models/embedders/<name>; 'hash' is the built-in fallback."""
    world = mg.generate(seed, n_projects=n_projects)
    rows = []
    for name in embedders:
        lab = Lab(Path(workdir) / f"bake-{name}", embedder=name)
        try:
            note = getattr(lab.svc, "embedder_note", "") or ""
            t0 = time.perf_counter()
            lab.load_gold(world)
            load_s = time.perf_counter() - t0
            lab.at_day(max(s.day for s in world.sessions) + 1)
            qa = suite_qa(lab, world)["metrics"]
            ab = suite_abs(lab, world)["metrics"]
            ku = suite_ku(lab, world)["metrics"]
            dd = suite_dedup(lab, world)["metrics"]
            texts = [g.text for g in world.gold.values()][:200]
            t1 = time.perf_counter()
            lab.svc.embedder.embed(texts, "doc")
            ms_each = (time.perf_counter() - t1) * 1000 / len(texts)
            row = {"embedder": lab.svc.embedder.model_id, "requested": name, "note": note, "dim": lab.svc.embedder.dim,
                   "recall@10": qa["recall@10"], "paraphrase.recall@10": qa["paraphrase.recall@10"],
                   "abstain_rate": ab["abstain_rate"], "ku_current": ku["current_acc"], "ku_history": ku["history_acc"],
                   "dup_rate": dd["active_dup_rate"], "false_merges": dd["false_merges"],
                   "embed_ms_per_item": round(ms_each, 2), "load_sec": round(load_s, 1)}
            rows.append(row)
            log(json.dumps(row))
        finally:
            lab.close()
    return rows
