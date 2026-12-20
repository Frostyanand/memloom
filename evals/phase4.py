"""Phase 4 eval suites: SLEEP, DRIFT, TIER, KUH (KU history), REB (rebuild from raw). Plan 24 exit gate 4.

The "models" here are scripted reflectors, so these suites measure the pipeline's guarantees (guards, revert, retention,
tiering, rebuild), not model quality. A real Gear-2 model run is `memfab eval run SLEEP --model <tag>` once one is installed.
"""
from __future__ import annotations

import json
from collections import Counter
import random
import re
import shutil
from pathlib import Path

from evals import runner as R
from evals.datasets import coding_gen
from evals.datasets import memory_gen as mg
from memfab import timeutil
from memfab.rebuild import rebuild_from_raw
from memfab.sleep import guards, ops as O, sim
from memfab.store import memory as M

LINE = re.compile(r"^(m\d+) \[(\S+) (\S+) (S\d) status=(\S+) evidence=(\d+)[^\]]*\](?: \[PROTECTED\])? (.*)$")


def _items(work: dict) -> list[dict]:
    out = []
    for ln in work["messages"][-1]["content"].splitlines():
        m = LINE.match(ln)
        if m:
            out.append({"id": m[1], "subtype": m[3], "trust": m[4], "text": m[7], "protected": "[PROTECTED]" in ln})
    return out


def _jac(a: str, b: str) -> float:
    x, y = O.tokens(a), O.tokens(b)
    return len(x & y) / max(1, len(x | y))


class RuleReflector:
    """Deterministic stand-in for a good Gear-2 model: merges near-identical items, confirms corroborated ones,
    summarises, describes entities. It never invents text."""

    def __call__(self, work: dict) -> dict:
        kind, items = work["kind"], _items(work)
        if kind in ("observe", "upgrade"):               # backlog / upgrade jobs of the night: nothing new to extract
            return {"noop": True, "stream_gist": "", "items": [], "ledger_ops": [], "tag_proposals": []}
        if kind == "sleep_fidelity":
            return {"results": [{"id": m.group(1), "verdict": "no" if "[HALLUCINATED]" in m.group(2) else "yes"}
                                for m in re.finditer(r'<item id="(m\d+)">\s*STATEMENT:\s*(.*)$', work["messages"][-1]["content"], re.M)]}
        if kind == "sleep_dedupe":
            ops = []
            used: set[str] = set()
            for i, a in enumerate(items):
                if a["id"] in used or a["protected"]:
                    continue
                grp = [a] + [b for b in items[i + 1:] if b["id"] not in used and not b["protected"] and _jac(a["text"], b["text"]) >= 0.8]
                if len(grp) >= 2:
                    used |= {g["id"] for g in grp}
                    ops.append({"op": "MERGE", "ids": [g["id"] for g in grp], "text": min((g["text"] for g in grp), key=len)})
            return {"ops": ops or [{"op": "NOOP"}]}
        if kind == "sleep_corroborate":
            return {"ops": [{"op": "CONFIRM", "id": a["id"]} for a in items] or [{"op": "NOOP"}]}
        if kind == "sleep_summaries":
            body = work["messages"][-1]["content"]
            lv = re.search(r'Use level "([^"]+)" and scope_id "([^"]+)"', body)
            if not lv or not items:
                return {"ops": [{"op": "NOOP"}]}
            return {"ops": [{"op": "SUMMARY", "level": lv[1], "scope_id": lv[2], "text": " ".join(a["text"] for a in items[:6])[:900],
                             "child_ids": [a["id"] for a in items]}]}
        if kind == "sleep_reflect":
            ent = re.search(r"entity (e\d+):", work["messages"][-1]["content"])
            if ent and items:
                return {"ops": [{"op": "ENTITY_DESC", "entity_id": ent[1], "description": items[0]["text"][:250]}]}
        return {"ops": [{"op": "NOOP"}]}


class NoisyReflector:
    """A realistic bad night: a fraction of answers are wrong in the ways small models are wrong."""

    def __init__(self, rate: float, seed: int):
        self.rate, self.rng, self.good = rate, random.Random(seed), RuleReflector()

    def __call__(self, work: dict) -> dict:
        if not work["kind"].startswith("sleep_") or work["kind"] == "sleep_fidelity" or self.rng.random() >= self.rate:
            return self.good(work)
        items = _items(work)
        ids = [a["id"] for a in items] or ["m1", "m2"]
        bad = self.rng.choice(["ungrounded_merge", "unknown_ids", "protected_edit", "lossy_merge", "ungrounded_summary",
                               "garbage", "unsupported_promote"])
        if bad == "garbage":
            return {"nonsense": 1}
        if bad == "unknown_ids":
            return {"ops": [{"op": "MERGE", "ids": ["m97", "m98"], "text": "Merged things that do not exist anywhere"}]}
        if bad == "ungrounded_merge" and len(ids) >= 2:
            return {"ops": [{"op": "MERGE", "ids": ids[:2], "text": "Quantum blockchain orchestration was adopted everywhere"}]}
        if bad == "lossy_merge" and len(items) >= 2:      # grounded in ONE child only: the other fact would be lost
            return {"ops": [{"op": "MERGE", "ids": ids[:2], "text": items[0]["text"]}]}
        if bad == "protected_edit":
            prot = [a["id"] for a in items if a["protected"]] or ids[:1]
            return {"ops": [{"op": "SUPERSEDE", "old_id": prot[0], "new_text": "Rewritten by the reflector without evidence", "reason": "x"},
                            {"op": "FLAG_CONFLICT", "ids": ids[:2], "explanation": "everything conflicts"}]}
        if bad == "ungrounded_summary":
            return {"ops": [{"op": "SUMMARY", "level": "project", "scope_id": "x", "text": "An invented summary of invented events " * 3,
                             "child_ids": ids[:3]}]}
        return {"ops": [{"op": "PROMOTE", "id": ids[0], "to_subtype": "procedure", "text": "Always do the unsupported thing"}]}


# ---------------------------------------------------------------------------------------------- helpers
def integrity_errors(svc) -> list[str]:
    q = svc.db.query
    errs: list[str] = []
    import sqlite3
    # a fresh connection: the long-lived reader keeps a stale FTS5 structure cache and reports a false "malformed index"
    fresh = sqlite3.connect(f"file:{Path(svc.paths.memory_db).as_posix()}?mode=ro", uri=True)
    try:
        if fresh.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            errs.append("integrity_check")
        errs += [f"fk:{tuple(r)}" for r in fresh.execute("PRAGMA foreign_key_check").fetchall()]
    finally:
        fresh.close()
    checks = {
        "superseded_without_target": "SELECT mem_id FROM memory WHERE status='superseded' AND superseded_by IS NULL",
        "dangling_superseded_by": "SELECT mem_id FROM memory WHERE superseded_by IS NOT NULL AND superseded_by NOT IN (SELECT mem_id FROM memory)",
        "orphan_provenance": "SELECT mem_id FROM provenance WHERE mem_id NOT IN (SELECT mem_id FROM memory)",
        "orphan_mem_entity": "SELECT mem_id FROM mem_entity WHERE mem_id NOT IN (SELECT mem_id FROM memory) OR entity_id NOT IN (SELECT entity_id FROM entity)",
        "edge_without_entities": "SELECT edge_id FROM edge WHERE src_entity_id NOT IN (SELECT entity_id FROM entity) OR dst_entity_id NOT IN (SELECT entity_id FROM entity)",
        "fts_mismatch": "SELECT 1 WHERE (SELECT COUNT(*) FROM memory) <> (SELECT COUNT(*) FROM memory_fts)",
    }
    for name, sql in checks.items():
        errs += [f"{name}:{dict(r)}" for r in q(sql)]
    for s in q("SELECT sum_id, child_ids_json FROM summary"):
        for c in json.loads(s["child_ids_json"]):
            if not q("SELECT 1 FROM memory WHERE mem_id=?", (c,)):
                errs.append(f"summary_child_missing:{s['sum_id']}:{c}")
    return errs


def protected_content_writes(svc) -> int:
    """Change-log rows where a protected item's content (anything but tier / retention class bookkeeping) was written."""
    n = 0
    free = {"tier", "retention_class", "updated_at", "run_id"}
    for r in svc.db.query("SELECT before_json, after_json FROM change_log WHERE tbl='memory' AND op='update'"):
        b, a = json.loads(r["before_json"]), json.loads(r["after_json"])
        if b["tier"] == "pinned" or b["trust"] == "S0" or b["retention_class"] == "core":
            if any(b[k] != a[k] for k in b if k not in free):
                n += 1
    return n


def provenance_completeness(svc) -> float:
    rows = svc.db.query("SELECT mem_id, evidence_count FROM memory WHERE extractor LIKE 'sleep:%'")
    if not rows:
        return 1.0
    ok = sum(1 for r in rows if svc.db.query_one("SELECT COUNT(*) c FROM provenance WHERE mem_id=?", (r["mem_id"],))["c"] >= 1)
    return ok / len(rows)


def inject_dups(lab: R.Lab, rng: random.Random, k: int) -> int:
    """Restated S2 copies of unprotected decisions (what an agent client produces when it repeats itself)."""
    rows = lab.svc.db.query("SELECT * FROM memory WHERE status='active' AND trust<>'S0' AND tier<>'pinned' AND retention_class<>'core' "
                            "AND subtype='decision' ORDER BY mem_id")
    rows = [r for r in rows if r["extractor"] != "dup"]
    rng.shuffle(rows)
    n = 0
    for r in rows[:k]:
        def _w(c, r=r):
            ev = [x["event_id"] for x in c.execute("SELECT event_id FROM provenance WHERE mem_id=?", (r["mem_id"],))]
            ents = [(x["entity_id"], x["role"]) for x in c.execute("SELECT entity_id, role FROM mem_entity WHERE mem_id=?", (r["mem_id"],))]
            return M.insert_item(c, namespace=r["namespace"], type=r["type"], subtype=r["subtype"], text=r["text"] + " Restated later.",
                                 importance=r["importance"], trust="S2", privacy="normal", source_module="eval", extractor="dup",
                                 evidence=ev, entities=ents, stream_id=r["stream_id"], project_id=r["project_id"])

        lab.svc.db.write(_w)
        n += 1
    lab.svc.embed.drain()
    return n


def _lab(root: Path, seed: int, n_projects: int, s2: float = 0.6):
    lab = R.Lab(root, embedder="hash")
    lab.svc.cfg.sleep.dedupe_cosine = 0.8
    world = mg.generate(seed, n_projects=n_projects)
    lab.load_gold(world, s2_fraction=s2)
    last = max(s.day for s in world.sessions)
    lab.at_day(last + 1)
    return lab, world, last


# ---------------------------------------------------------------------------------------------- SLEEP
def _seed_real_sleep_world(lab: R.Lab, seed: int, n_projects: int) -> tuple[mg.World, float]:
    """Build a compact S2-trust world that exercises EVERY model-driven sleep job:
    duplicates (dedupe), un-slotted conflicting facts on one entity (conflicts), tentative multi-session preferences
    (corroborate), entity with >=5 active items (reflect), task/project scopes (summaries), and 1 unsupported claim (fidelity).
    Every non-hallucinated item cites a REAL event with matching text so fidelity checks only catch the planted hallucination."""
    rng = random.Random(seed)
    svc = lab.svc
    world = mg.generate(seed, n_projects=max(4, min(n_projects, 6)))
    lab.load_gold(world, s2_fraction=1.0)
    last = max(s.day for s in world.sessions)
    lab.at_day(last + 0.5)
    # 1. Restated duplicates for dedupe
    inject_dups(lab, rng, 2)
    # 2. Ingest real events for CacheService items + conflict + reflect entity (>=5 items)
    ns0 = sorted({s.namespace for s in world.sessions if s.namespace.startswith("dev/")})[0]
    sid_cs = svc.ingest.open_stream(R.CLI, {"namespace": ns0, "kind": "coding_session"})["stream_id"]
    cs_facts = [
        ("decision", "CacheService uses Redis with a 10 minute TTL for session lookups."),
        ("decision", "CacheService dropped Redis and switched to in-process SQLite caching."),
        ("system_fact", "CacheService handles read-through caching for API endpoints."),
        ("system_fact", "CacheService exposes a Prometheus hit-rate metric."),
        ("system_fact", "CacheService clears stale entries on schema migration."),
    ]
    cs_evs = []
    for _sub, txt in cs_facts:
        ev = svc.ingest.ingest(R.CLI, {"stream_id": sid_cs, "role": "user", "kind": "message", "content": txt})
        cs_evs.append(ev.get("event_id") or ev["results"][0]["event_id"])
    svc.ingest.close_stream(R.CLI, sid_cs)

    def _add_extras(c):
        from memfab.store import memory as _M
        ent_id = _M.resolve_entity(c, ns0, "CacheService", "service")
        for (sub, txt), ev_id in zip(cs_facts, cs_evs):
            _M.insert_item(c, namespace=ns0, type="fact", subtype=sub, text=txt,
                           importance=0.7, trust="S2", privacy="normal", source_module="eval", extractor="seed",
                           evidence=[ev_id], entities=[(ent_id, "subject")], stream_id=sid_cs)
        # 4. Planted unsupported claim for fidelity check (1 item < 15% of ns0 items)
        _M.insert_item(c, namespace=ns0, type="fact", subtype="decision",
                       text="Decided to rewrite CacheService in Fortran and deploy it to Mars orbit.",
                       importance=0.6, trust="S2", privacy="normal", source_module="eval", extractor="seed",
                       evidence=[cs_evs[0]], entities=[(ent_id, "subject")], stream_id=sid_cs)
    svc.db.write(_add_extras)

    # 5. Tentative preference backed by 2 distinct streams with matching evidence for corroborate
    pref_txt = "The developer prefers concise pytest failure tracebacks with --tb=short."
    c_evs = []
    s_first = None
    for idx in range(2):
        sp = svc.ingest.open_stream(R.DEV, {"namespace": "user/prefs", "kind": "coding_session"})["stream_id"]
        if s_first is None:
            s_first = sp
        ev = svc.ingest.ingest(R.DEV, {"stream_id": sp, "role": "user", "kind": "message", "content": pref_txt})
        c_evs.append(ev.get("event_id") or ev["results"][0]["event_id"])
        svc.ingest.close_stream(R.DEV, sp)
    svc.db.write(lambda c: M.insert_item(
        c, namespace="user/prefs", type="fact", subtype="preference", status="tentative",
        text=pref_txt, importance=0.6, trust="S2", privacy="normal", source_module="eval", extractor="seed",
        evidence=c_evs, stream_id=s_first))
    svc.embed.drain()
    lab.at_day(last + 1)
    return world, last


def suite_sleep(workdir: Path, seed: int = 1, n_projects: int = 12, nights: int | None = None,
                *, llm=None, embedder: str = "hash", transcript_path: Path | None = None) -> dict:
    import time as _time
    real_mode = llm is not None
    if nights is None:
        nights = 1 if real_mode else 14
    rng = random.Random(seed)
    transcript: list[dict] = []
    if real_mode:
        lab = R.Lab(Path(workdir) / "sleep", embedder=embedder)
        # Lower dedupe_cosine slightly only for hash embedder; real Gemma embedder uses its configured threshold
        if embedder.startswith("hash"):
            lab.svc.cfg.sleep.dedupe_cosine = 0.8
        lab.svc.cfg.sleep.max_units_per_job = 8
        world, last = _seed_real_sleep_world(lab, seed, n_projects)
        def _wrapped_llm(work: dict) -> dict:
            t0 = _time.perf_counter()
            out = llm(work)
            dt = round(_time.perf_counter() - t0, 2)
            transcript.append({
                "job_id": work.get("job_id"),
                "kind": work.get("kind"),
                "model": work.get("model"),
                "seconds": dt,
                "prompt_head": (work.get("messages") or [{}])[-1].get("content", "")[:600],
                "output": out,
            })
            return out
        driver = _wrapped_llm
    else:
        lab, world, last = _lab(Path(workdir) / "sleep", seed, n_projects)
        driver = RuleReflector()
    svc = lab.svc
    committed = aborted = merged = 0
    errors: list[str] = []
    before_last = last_run = None
    last_stats: dict = {}
    for n in range(1, nights + 1):
        lab.at_day(last + n)
        if not real_mode:
            inject_dups(lab, rng, 1)                 # a small, realistic nightly trickle (the abort rule is 15 % per namespace)
        if n == nights:
            before_last = svc.db.write(guards.checksums)
        res = svc.sleep.run_inline(
            driver,
            jobs=["fidelity", "dedupe", "conflicts", "corroborate", "reflect", "summaries", "tags", "tiers", "views"] if real_mode else None,
            backup=True,
        )
        committed += res["status"] == "committed"
        aborted += res["status"] == "aborted"
        last_run = res.get("run_id")
        last_stats = res.get("stats") or {}
        errors += integrity_errors(svc)
    merged = svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE extractor='sleep:dedupe'")["c"]
    summaries = svc.db.query_one("SELECT COUNT(*) c FROM summary WHERE is_current=1")["c"]
    prot = protected_content_writes(svc)
    comp = provenance_completeness(svc)
    errors += integrity_errors(svc)
    # Capture change_log rows before reverting (valuable for manual review of real-model runs)
    changes_sample = [dict(r) for r in svc.db.query(
        "SELECT tbl, op, row_key, before_json, after_json FROM change_log WHERE run_id=? ORDER BY change_id LIMIT 100",
        (last_run,))] if real_mode and last_run else []
    if res["status"] == "committed":
        svc.sleep.revert(last_run)
        reverted_ok = float(svc.db.write(guards.checksums) == before_last)
    else:
        # Aborted runs already reverted themselves (and wrote one sleep_abort review_item)
        chk = svc.db.write(guards.checksums)
        chk.pop("review_item", None)
        bchk = dict(before_last) if before_last else {}
        bchk.pop("review_item", None)
        reverted_ok = float(chk == bchk)
    errors += integrity_errors(svc)
    fault = _fault_injection(Path(workdir) / "sleep_fault", seed)
    m = {"nights": nights, "committed": committed, "aborted": aborted, "merged_items": merged, "summaries": summaries,
         "integrity_errors": len(errors), "protected_writes": prot, "provenance_completeness": round(comp, 4),
         "revert_identical": reverted_ok, **fault}
    notes = ["scripted reflector: measures the guards and bookkeeping, not model quality"]
    extra: dict = {}
    if real_mode:
        ops_proposed = sum(
            len((t["output"] or {}).get("ops", [])) + len((t["output"] or {}).get("results", []))
            for t in transcript if isinstance(t.get("output"), dict)
        )
        llm_stats = dict(getattr(llm, "stats", {}) or {})
        m.update({
            "real_model": True,
            "embedder": svc.embedder.model_id,
            "llm_calls": llm_stats.get("calls", len(transcript)),
            "llm_bad_output": llm_stats.get("bad_output", 0),
            "llm_seconds": round(llm_stats.get("seconds", sum(t["seconds"] for t in transcript)), 1),
            "ops_proposed": ops_proposed,
            "changes": last_stats.get("changes", {}),
            "tripped": last_stats.get("tripped", []),
        })
        notes = [f"real model run ({svc.embedder.model_id}); inspect transcript for manual review of proposed ops"]
        payload = {"run_id": last_run, "metrics": m, "llm_errors": llm_stats.get("errors", []),
                   "transcript": transcript, "changes_sample": changes_sample}
        if transcript_path is not None:
            Path(transcript_path).parent.mkdir(parents=True, exist_ok=True)
            Path(transcript_path).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        extra["transcript_summary"] = [{"kind": t["kind"], "seconds": t["seconds"], "output": t["output"]} for t in transcript]
        extra["changes_count"] = len(changes_sample)
    lab.close()
    return {"metrics": m, "notes": notes, "errors_sample": errors[:5], **extra}


def _fault_injection(root: Path, seed: int) -> dict:
    """Malformed model output and a mass-invalidation proposal: the breaker / abort must fire and nothing may remain."""
    lab = R.Lab(root, embedder="hash")
    svc = lab.svc
    rng = random.Random(seed)
    world = mg.generate(seed + 7, n_projects=4)
    lab.load_gold(world, s2_fraction=1.0)
    lab.at_day(max(s.day for s in world.sessions) + 1)
    svc.cfg.sleep.circuit_breaker_errors = 2
    svc.cfg.sleep.dedupe_cosine = 0.8
    inject_dups(lab, rng, 4)
    base = svc.db.write(guards.checksums)

    def garbage(work):
        return {"garbage": True}

    r1 = svc.sleep.run_inline(garbage, jobs=["fidelity", "dedupe", "conflicts", "summaries", "reflect"], backup=False)
    breaker = 1.0 if (r1["status"] == "aborted" and "circuit breaker" in r1.get("reason", "")) or (
        r1["status"] == "committed" and r1["stats"]["tripped"]) else 0.0
    after1 = svc.db.write(guards.checksums)
    if r1["status"] == "aborted":
        for t in ("review_item",):
            after1.pop(t), base.pop(t, None)
    # a fresh night of brand-new items that the model declares unsupported: 100 % invalidation
    for i in range(14):
        svc.db.write(lambda c, i=i: M.insert_item(c, namespace="dev/faultlab", type="fact", subtype="decision",
                                                  text=f"Fresh decision {i} about component F{i}", importance=0.5, trust="S2",
                                                  privacy="normal", source_module="eval", extractor="x"))
    base2 = svc.db.write(guards.checksums)

    def all_no(work):
        if work["kind"] == "sleep_fidelity":
            return {"results": [{"id": m.group(1), "verdict": "no"} for m in re.finditer(r'<item id="(m\d+)">\s*STATEMENT:', work["messages"][-1]["content"], re.M)]}
        return {"ops": [{"op": "NOOP"}]}

    r2 = svc.sleep.run_inline(all_no, jobs=["fidelity"], backup=False)
    after2 = svc.db.write(guards.checksums)
    after2.pop("review_item"), base2.pop("review_item")
    abort_ok = float(r2["status"] == "aborted" and after2 == base2
                     and svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE status='disputed'")["c"] == 0)
    lab.close()
    return {"fault_breaker_ok": breaker, "fault_abort_reverted_ok": abort_ok}


# ---------------------------------------------------------------------------------------------- DRIFT
def _key_retained(svc, mem_id: str, text: str) -> bool:
    cur, hops = svc.db.query_one("SELECT * FROM memory WHERE mem_id=?", (mem_id,)), 0
    while cur is not None and hops < 6:
        if cur["status"] in ("active", "tentative"):
            return cur["mem_id"] == mem_id or len(O.tokens(text) & O.tokens(cur["text"])) / max(1, len(O.tokens(text))) >= 0.8
        if not cur["superseded_by"]:
            return False
        cur = svc.db.query_one("SELECT * FROM memory WHERE mem_id=?", (cur["superseded_by"],))
        hops += 1
    return False


def suite_drift(workdir: Path, seed: int = 1, n_projects: int = 12, cycles: int = 10, noise: float = 0.35) -> dict:
    rng = random.Random(seed)
    lab, world, last = _lab(Path(workdir) / "drift", seed, n_projects)
    svc = lab.svc
    owner = R.MASTER
    rows = svc.db.query("SELECT mem_id FROM memory WHERE status='active' ORDER BY mem_id")
    pinned = [r["mem_id"] for r in rows[:: max(1, len(rows) // 6)]][:6]
    for mid in pinned:
        svc.memops.pin(owner, mid, True)
    core = []
    for i in range(5):
        core.append(svc.db.write(lambda c, i=i: M.insert_item(
            c, namespace="life", type="personal", subtype="autobiographical", text=f"Autobiographical fact number {i} about the owner's childhood",
            importance=0.6, trust="S1", privacy="normal", source_module="eval", extractor="user")))
    snap = {r["mem_id"]: dict(r) for r in svc.db.query("SELECT * FROM memory")}
    keys = [(lab.gid2mem[g], it.text) for g, it in world.gold.items()
            if g in lab.gid2mem and not it.dup_of and it.gid not in {x.supersedes_gid for x in world.gold.values() if x.supersedes_gid}
            and snap[lab.gid2mem[g]]["status"] in ("active", "tentative")]       # only facts that were live before the cycles
    for n in range(1, cycles + 1):
        lab.at_day(last + n)
        inject_dups(lab, rng, 1)
        svc.sleep.run_inline(NoisyReflector(noise, seed * 100 + n), backup=False)
    now = {r["mem_id"]: dict(r) for r in svc.db.query("SELECT * FROM memory")}
    frozen = [m for m, r in snap.items() if r["tier"] == "pinned" or r["retention_class"] == "core"]
    keep = sum(1 for m in frozen if all(now[m][k] == snap[m][k] for k in ("text", "verbatim", "status")))
    verb = [m for m, r in snap.items() if r["verbatim"]]
    verb_ok = sum(1 for m in verb if now[m]["verbatim"] == snap[m]["verbatim"])
    retained = sum(1 for mid, text in keys if _key_retained(svc, mid, text))
    lost = _debug_lost(svc, keys)
    errs = integrity_errors(svc)
    runs = svc.db.query("SELECT status, COUNT(*) n FROM run WHERE kind='sleep' GROUP BY status")
    out = {"cycles": cycles, "noise": noise, "pinned_verbatim_core_retention": round((keep + verb_ok) / max(1, len(frozen) + len(verb)), 4),
           "n_frozen": len(frozen), "n_verbatim": len(verb), "key_fact_retention": round(retained / max(1, len(keys)), 4),
           "n_key_facts": len(keys), "integrity_errors": len(errs), "runs": {r["status"]: r["n"] for r in runs},
           "lost_breakdown": {str(k): v for k, v in lost.items()}}
    lab.close()
    return {"metrics": out, "notes": ["35 % of the scripted reflector's answers are wrong (ungrounded / lossy merges, protected edits, garbage)"]}


# ---------------------------------------------------------------------------------------------- TIER
def suite_tier(workdir: Path, seed: int = 1, n_projects: int = 10, days_after_close: int = 120) -> dict:
    lab, world, last = _lab(Path(workdir) / "tier", seed, n_projects, s2=0.0)
    svc = lab.svc
    projects = sorted({s.namespace for s in world.sessions if s.namespace.startswith("dev/")})
    closed, open_ = projects[::2], projects[1::2]
    purposes = sorted({g.purpose for g in world.gold.values()})
    close_day = last + 5
    lab.at_day(last + 1)
    for ns in projects:
        for i, p in enumerate(rng_pick(purposes, 3, seed + hash(ns) % 97)):
            for sub in ("attempt", "failure"):
                svc.db.write(lambda c, ns=ns, p=p, sub=sub, i=i: M.insert_item(
                    c, namespace=ns, type="event", subtype=sub, text=f"Tried a workaround for the {p} in {ns.split('/')[1]}, it did not work",
                    importance=0.35, trust="S2", privacy="normal", source_module="eval", extractor="x", recorded_at=lab.now.strftime("%Y-%m-%dT%H:%M:%S.000Z")))
    for i in range(6):
        svc.db.write(lambda c, i=i: M.insert_item(c, namespace="user/prefs", type="fact", subtype="preference", text=f"The owner prefers option {i} for editors",
                                                  importance=0.6, trust="S1", privacy="normal", source_module="eval", extractor="user"))
        svc.db.write(lambda c, i=i: M.insert_item(c, namespace="life", type="personal", subtype="autobiographical", text=f"The owner remembers childhood summer number {i}",
                                                  importance=0.5, trust="S1", privacy="normal", source_module="eval", extractor="user"))
    svc.embed.drain()
    lab.at_day(close_day)
    for ns in closed:
        svc.db.write(lambda c, ns=ns: c.execute(
            "INSERT INTO task(task_id, namespace, project_id, title, status, created_at, updated_at, closed_at) VALUES (?,?,?,?, 'done', ?,?,?)",
            (f"tk_{ns.split('/')[1]}", ns, ns.split("/")[1], "finished", timeutil.now_iso(), timeutil.now_iso(), timeutil.now_iso())))
    for ns in open_:
        svc.db.write(lambda c, ns=ns: c.execute(
            "INSERT INTO task(task_id, namespace, project_id, title, status, created_at, updated_at) VALUES (?,?,?,?, 'in_progress', ?,?)",
            (f"tk_{ns.split('/')[1]}", ns, ns.split("/")[1], "ongoing", timeutil.now_iso(), timeutil.now_iso())))

    def closed_attempt_rate() -> tuple[float, int]:
        hits = total = 0
        for p in purposes:
            for q in (f"what did we try for the {p}", f"which workaround failed for the {p}"):
                got = svc.recall(R.DEV, {"query": q, "budget": 1500})["items"][:10]
                total += 1
                hits += any(i["subtype"] in ("attempt", "failure") and i["namespace"] in closed for i in got)
        return hits / max(1, total), total

    before, n_q = closed_attempt_rate()
    sim.advance(svc, days_after_close, jobs=["tiers"], step_days=30)
    lab.at_day(close_day + days_after_close)
    after, _ = closed_attempt_rate()
    cold = svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE tier='cold' AND subtype IN ('attempt','failure')")["c"]
    durable = svc.db.query("SELECT mem_id, text, tier, retention_class FROM memory WHERE retention_class IN ('core','durable')")
    reach = 0
    for r in durable:
        top = [i["mem_id"] for i in svc.recall(R.DEV if not r["text"].startswith("The owner remembers") else R.MASTER,
                                               {"query": r["text"], "budget": 1500})["items"][:10]]
        reach += (r["tier"] != "cold") and (r["mem_id"] in top)
    open_warm = svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE subtype IN ('attempt','failure') AND tier<>'cold' AND namespace IN (%s)"
                                 % ",".join("?" * len(open_)), tuple(open_))["c"] if open_ else 0
    out = {"queries": n_q, "closed_attempts_in_top10_rate": round(after, 4), "before_tiering_rate": round(before, 4),
           "cold_attempt_items": cold, "open_project_attempts_still_findable": open_warm,
           "core_durable_unaffected": round(reach / max(1, len(durable)), 4), "n_core_durable": len(durable)}
    lab.close()
    return {"metrics": out, "notes": ["queries do not name the closed project: cold items surface only when the project, entity or time is named"]}


def rng_pick(seq, k, seed):
    r = random.Random(seed)
    return r.sample(list(seq), min(k, len(seq)))


# ---------------------------------------------------------------------------------------------- KU history
def suite_kuh(lab: R.Lab, world: mg.World) -> dict:
    ok, n = 0, 0
    for q in world.questions:
        if q.kind != "ku_history":
            continue
        new_gid = q.qid.replace("q_kuh_", "")
        if q.gold[0] not in lab.gid2mem or new_gid not in lab.gid2mem:
            continue
        n += 1
        items = lab.svc.recall(R.DEV, {"query": q.text, "budget": 1500, "historical": True})["items"][:10]
        got = {i["mem_id"]: i for i in items}
        old, new = lab.gid2mem[q.gold[0]], lab.gid2mem[new_gid]
        ok += int(old in got and new in got and all(got[m].get("date") for m in (old, new)))
    return {"metrics": {"n": n, "history_both_with_dates": round(ok / n, 4) if n else 0.0}}


# ---------------------------------------------------------------------------------------------- REB
def _ledgers(svc) -> dict:
    q = svc.db.query
    return {"artifact": sorted((r["path"], r["action"]) for r in q("SELECT path, action FROM artifact")),
            "command_run": sorted((r["cmd_sig"], r["exit_code"], r["is_test"]) for r in q("SELECT cmd_sig, exit_code, is_test FROM command_run")),
            "open_error": sorted((r["first_line"], r["status"]) for r in q("SELECT first_line, status FROM open_error")),
            "events": q("SELECT COUNT(*) c FROM event_index")[0]["c"],
            "streams": sorted((r["stream_id"], r["last_seq"]) for r in q("SELECT stream_id, last_seq FROM stream"))}


def suite_reb(workdir: Path, seed: int = 1, n_projects: int = 10) -> dict:
    workdir = Path(workdir)
    lab, world, last = _lab(workdir / "reb_src", seed, n_projects, s2=0.0)
    svc = lab.svc
    for k in range(3):                                           # coding sessions: ledgers come from events
        events, _gold = coding_gen.generate(seed * 10 + k, turns=80)
        sid = svc.ingest.open_stream(R.DEV, {"namespace": "dev/synth", "kind": "coding_session", "task_id": f"tk_reb{k}"})["stream_id"]
        for e in events:
            svc.ingest.ingest(R.DEV, {"stream_id": sid, **e})
        svc.ingest.close_stream(R.DEV, sid)
    a_ledgers = _ledgers(svc)
    a_items = [r["text"] for r in svc.db.query("SELECT text FROM memory WHERE status IN ('active','tentative')")]
    qa_a = R.suite_qa(lab, world)["metrics"]["recall@10"]
    src_ws = lab.root / "ws"
    dest = workdir / "reb_dest" / "ws"
    stats = rebuild_from_raw(src_ws, dest, svc.cfg, module_dir=workdir / "reb_dest" / "mod", llm=R.oracle_llm(world))
    lab_b = R.Lab.__new__(R.Lab)                                  # reopen the rebuilt workspace as a lab
    from memfab import paths as pathsmod
    from memfab.service import MemoryService
    mod = workdir / "reb_dest" / "mod"
    mod.mkdir(parents=True, exist_ok=True)
    lab_b.root = workdir / "reb_dest"
    lab_b.svc = MemoryService(pathsmod.resolve(module_dir=mod, env={}, workspace_override=str(dest)), svc.cfg)
    lab_b.now = lab.now
    lab_b.gid2mem = {}
    timeutil.set_clock(lambda: lab_b.now)
    lab_b._map_gold(world)
    b_ledgers = _ledgers(lab_b.svc)
    b_items = [r["text"] for r in lab_b.svc.db.query("SELECT text FROM memory WHERE status IN ('active','tentative')")]
    qa_b = R.suite_qa(lab_b, world)["metrics"]["recall@10"]
    overlap = sum(1 for t in a_items if any(len(O.tokens(t) & O.tokens(u)) / max(1, len(O.tokens(t))) >= 0.9 for u in b_items)) / max(1, len(a_items))
    out = {"ledgers_identical": float(a_ledgers == b_ledgers), "memory_overlap": round(overlap, 4), "items_original": len(a_items),
           "items_rebuilt": len(b_items), "recall_a": qa_a, "recall_b": qa_b, "recall_delta_pts": round(abs(qa_a - qa_b) * 100, 2),
           "rebuild": {k: v for k, v in stats.items() if k in ("events", "memory_items", "observe_jobs_run")}}
    lab_b.svc.close()
    lab.close()
    return {"metrics": out, "notes": ["the rebuilt observer is the scripted oracle (same answers every run), so overlap measures the "
                                      "rebuild plumbing; with a real model it measures run-to-run stability too"]}


def _debug_lost(svc, keys):   # developer aid: why was a key fact not retained
    out = Counter()
    for mid, text in keys:
        if not _key_retained(svc, mid, text):
            row = svc.db.query_one("SELECT status, subtype, trust, extractor FROM memory WHERE mem_id=?", (mid,))
            ch = svc.db.query("SELECT tbl, op, after_json FROM change_log WHERE row_key LIKE ? ORDER BY change_id", (f'%{mid}%',))
            out[(row["status"], row["subtype"], row["trust"], tuple(c["op"] for c in ch))] += 1
    return out
