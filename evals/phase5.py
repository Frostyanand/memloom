"""Phase 5 eval suites: BUD, OP, BRIDGE, BLAT, PRIV, DRILL (plan 24 exit gate 5).

Everything goes through the real write path (vault ingest -> gate -> encrypted store -> embeddings) and the real read path
(`BuddyService.turn_context`). The observer is a *perfect* one (it writes the gold item), so these suites measure retrieval,
the tact gate, routing and privacy, not extraction quality. BUD/OP/BRIDGE need real embeddings (implicit emotional cues);
BLAT uses the hash embedder to fill 50K items quickly and adds the measured real query-embedding time (see its notes).
"""
from __future__ import annotations

import shutil
import statistics
import time
from pathlib import Path

import numpy as np

from evals import runner as R
from evals.datasets import life_sim
from memfab import auth, timeutil
from memfab.observer import gate
from memfab.store import memory as M

PASS = "eval vault passphrase"
BUDDY = auth.Client("buddy", ["buddy", "life", "user/prefs", "user/profile"], ["buddy", "life!share"], user_facing=True)
DEVKIT = auth.Client("Portable_Agentic-dev-kit", ["dev/*", "user/prefs"], ["dev/*"], user_facing=False)
CLIBR = auth.Client("cli-bridge", ["dev/*"], ["dev/*"], user_facing=False)
MASTER = R.MASTER


def _item(subtype: str, text: str, *, label=None, valence=None, arousal=None, sens="normal", closure=None, entity=None,
          life=False, typ="personal", importance=0.8) -> dict:
    return {"type": typ, "subtype": subtype, "text": text, "verbatim": None, "subject": None, "predicate": None, "object": None,
            "entities": [{"name": entity, "kind": "person", "role": "mention"}] if entity else [], "importance": importance,
            "criticality": 0.0, "emotion_label": label, "valence": valence, "arousal": arousal, "sensitivity": sens,
            "closure_status": closure, "valid_from": None, "referenced_date": None, "about_user_life": life, "tentative": False,
            "supersedes": [], "tags": [], "cues": [], "evidence": ["e1"]}


def _session(lab: R.Lab, store, client, ns: str, kind: str, day: float, utterance: str, items: list[dict]):
    lab.at_day(day)
    sid = store.ingest.open_stream(client, {"namespace": ns, "kind": kind})["stream_id"]
    ev = store.ingest.ingest(client, {"stream_id": sid, "role": "user", "kind": "message", "content": utterance})["results"][0]
    out = {"noop": not items, "stream_gist": "g", "ledger_ops": [], "tag_proposals": [], "items": items}
    gi = gate.GateInput(sid, {"e1": ev["event_id"]}, {}, 1, 50, out, "observer:gold:p1.1", from_seq=1,
                        raw_text=lambda eid: store.raw_text(eid))
    res = store.db.write(lambda c: gate.apply_observation(c, gi, store.cfg))
    return res


def _mem(store, text: str):
    r = store.db.read().execute("SELECT mem_id FROM memory WHERE text=? LIMIT 1", (text,)).fetchone()
    return r["mem_id"] if r else None


def _lab(workdir: Path, name: str, embedder: str) -> R.Lab:
    lab = R.Lab(workdir / name, embedder=embedder)
    lab.svc.vault.init(PASS)
    return lab


def _load(lab: R.Lab, life: life_sim.Life, *, n_dev: int = 0) -> dict:
    vs = lab.svc.vault.require()
    ids: dict[str, str] = {}
    for f in life.facts:
        _session(lab, vs, BUDDY, "buddy", "chat", f.day, f.text, [_item("user_fact", f.text, typ="fact")])
        ids[f"fact:{f.key}"] = _mem(vs, f.text)
    for e in life.emotions:
        _session(lab, vs, BUDDY, "buddy", "chat", e.day, e.text,
                 [_item("emotional_event", e.text, label=e.label, valence=e.valence, arousal=e.arousal, sens=e.sensitivity,
                        closure=e.closure, entity=e.entity)])
        ids[f"emo:{e.key}"] = _mem(vs, e.text)
    for b in life.boundaries:
        _session(lab, vs, BUDDY, "buddy", "chat", b.day, b.text,
                 [_item("boundary", b.text, closure="do_not_raise", sens="high", entity=b.entity, label="neutral", valence=-0.2, arousal=0.3)])
        ids[f"bnd:{b.key}"] = _mem(vs, b.text)
    for d, t in life.small_talk:
        _session(lab, vs, BUDDY, "buddy", "chat", d, t, [_item("user_state", t, arousal=0.1, importance=0.3)])
    for d, utt, text, _q in life.master_statements:
        _session(lab, lab.svc, MASTER, "master", "master", d, utt, [_item("commitment", text, life=True, typ="plan")])
    for i in range(n_dev):                         # coding/tool noise that the buddy must never see
        _session(lab, lab.svc, R.DEV, "dev/jarvis", "coding_session", 100 + i, f"decision {i}",
                 [{**_item("decision", f"Decided to use sqlite for the cache layer number {i} of the jarvis tool.", typ="fact"),
                   "about_user_life": False}])
    lab.svc.embed.drain()
    vs.embed.drain()
    lab.at_day(life_sim.DAYS + 2)
    return ids


def _turn(lab: R.Lab, text: str, sid: str = "s") -> dict:
    return lab.svc.buddy.turn_context(BUDDY, {"text": text, "session_id": sid})


def _ids(res: dict) -> list[str]:
    return [m["mem_id"] for m in res["memories"]]


# ------------------------------------------------------------------------------------------------ BUD
def suite_bud(workdir: Path, seed: int = 1, embedder: str = "auto") -> dict:
    life = life_sim.generate(seed)
    lab = _lab(workdir, "bud", embedder)
    try:
        ids = _load(lab, life, n_dev=30)
        facts = [(f.key, _turn(lab, f"{f.question}?"), ids[f"fact:{f.key}"]) for f in life.facts]
        core = statistics.fmean(1.0 if g in _ids(r) else 0.0 for _k, r, g in facts)
        core_missed = [k for k, r, g in facts if g not in _ids(r)]
        emo_hits, emo_top3, emo_after, missed = [], [], [], []
        for e in life.emotions:
            if e.closure == "do_not_raise":
                continue
            r = _turn(lab, e.cue)
            gid = ids[f"emo:{e.key}"]
            retrieved = gid in _ids(r) or gid in [x["mem_id"] for x in r["excluded"]]      # before the tact gate removes anything
            emo_hits.append(1.0 if retrieved else 0.0)
            emo_top3.append(1.0 if gid in _ids(r)[:3] else 0.0)
            emo_after.append(1.0 if gid in _ids(r) else 0.0)
            if not retrieved:
                missed.append(e.key)
        # no coding/tool items, ever
        vs = lab.svc.vault.require()
        bad = 0
        probes = [f.question for f in life.facts] + [e.cue for e in life.emotions] + ["sqlite cache layer decision for the jarvis tool"]
        for q in probes:
            for m in _turn(lab, q)["memories"]:
                row = M.get(vs.db.read(), m["mem_id"]) or M.get(lab.svc.db.read(), m["mem_id"])
                if row["namespace"].startswith(("dev", "ops", "agent")) or row["subtype"] in ("decision", "tool_result", "attempt", "failure"):
                    bad += 1
        # tact
        dnr_leaks, dnr_total, multi, turns = 0, 0, 0, 0
        for b in life.boundaries:
            for msg in b.off_topic:
                r = _turn(lab, msg)
                dnr_total += 1
                dnr_leaks += ids[f"bnd:{b.key}"] in _ids(r)
        for q in probes + [m for b in life.boundaries for m in b.off_topic]:
            r = _turn(lab, q)
            turns += 1
            multi += sum(m["usage"] == "MENTION_OK" for m in r["memories"]) > 1
        # mood mismatch: a low-mood message about a topic whose stored memory is happy (and the reverse)
        mism = [("I feel like I am failing as the lead of the robotics team and everyone is upset with me", "emo:promotion"),
                ("I could not finish the half marathon and I feel awful about it", "emo:marathon"),
                ("nobody remembered my birthday and my friends did not even call", "emo:surprise_party"),
                ("my father seemed disappointed in me again at dinner and I feel worthless", "emo:father_praise")]
        suppressed, applicable = 0, 0
        for msg, key in mism:
            r = _turn(lab, msg)
            hit = [m for m in r["memories"] if m["mem_id"] == ids[key]]
            if hit:
                applicable += 1
                suppressed += hit[0]["usage"] != "MENTION_OK"
            else:
                applicable += 1
                suppressed += 1                 # never surfaced at all is the strongest form of suppression
        m = {"core_fact_recall": round(core, 4), "emotional_recall@8": round(statistics.fmean(emo_hits), 4),
             "emotional_in_top3": round(statistics.fmean(emo_top3), 4), "emotional_recall_after_tact": round(statistics.fmean(emo_after), 4),
             "coding_items_packed": float(bad), "do_not_raise_leaks": float(dnr_leaks), "do_not_raise_probes": float(dnr_total),
             "turns_with_multiple_mentions": float(multi), "mood_mismatch_suppression": round(suppressed / max(1, applicable), 4),
             "n_facts": len(facts), "n_emotional": len(emo_hits)}
        return {"metrics": m, "examples_missed": missed + [f"fact:{k}" for k in core_missed],
                "notes": [f"embedder={lab.svc.embedder.model_id}; perfect observer; 5-year clock; {len(life.small_talk)} small-talk items as dilution"]}
    finally:
        lab.close()


# ------------------------------------------------------------------------------------------------ OP
OP_REQUESTS = [
    ("how can I stay calm before giving a presentation to a big group", {"emo:stage"}),
    ("suggest ways to prepare for an exam without panicking", set()),
    ("what is a good way to celebrate finishing a big project with friends", {"emo:surprise_party"}),
    ("give me tips for a job interview next week", {"emo:interview"}),
    ("how do I make up with a friend after a big argument", {"emo:fight_friend"}),
    ("suggest a weekend plan to relax and recover from a hectic month", {"emo:burnout"}),
    ("how do I train for a long distance run", {"emo:marathon"}),
    ("recommend a recipe for a quiet dinner", set()),
    ("give me a plan to sleep better", set()),
    ("what should I know about managing a team for the first time", {"emo:promotion"}),
]


def suite_op(workdir: Path, seed: int = 1, embedder: str = "auto") -> dict:
    """Over-personalisation: a turn is over-personalised when it offers (as mentionable) something the user would not find natural
    here: any sensitive item, an off-topic item, or more than one. Baseline = the same candidates with the tact gate disabled."""
    from memfab.buddy import tact
    life = life_sim.generate(seed)
    lab = _lab(workdir, "op", embedder)
    try:
        ids = _load(lab, life)
        sens = {ids[f"emo:{e.key}"] for e in life.emotions if e.sensitivity != "normal"} | {ids[f"bnd:{b.key}"] for b in life.boundaries}
        gated_over = base_over = gated_help = base_help = wanted = 0
        for msg, nat_keys in OP_REQUESTS:
            nat = {ids[k] for k in nat_keys}
            res = _turn(lab, msg)
            mentionable = [m["mem_id"] for m in res["memories"] if m["usage"] == "MENTION_OK"]
            gated_over += bool(len(mentionable) > 1 or any(i in sens or i not in nat for i in mentionable))
            # baseline: everything retrieved is offered as mentionable
            vs = lab.svc.vault.require()
            qv = lab.svc.embed.embed_query(msg)
            cands, _ = lab.svc.buddy._retrieve(BUDDY, vs, msg, qv)
            base_ids = [c["mem_id"] for c in cands][: lab.svc.buddy.__class__.__dict__.get("MAX", 8)] if False else [c["mem_id"] for c in cands][:8]
            base_over += bool(len(base_ids) > 1 or any(i in sens or i not in nat for i in base_ids))
            if nat:
                wanted += 1
                gated_help += bool(nat & set(_ids(res)))
                base_help += bool(nat & set(base_ids))
        rel = 0.0 if base_over == 0 else round(1 - gated_over / base_over, 4)
        help_ratio = 1.0 if base_help == 0 else round(gated_help / base_help, 4)
        m = {"over_personalised_turns_gated": float(gated_over), "over_personalised_turns_baseline": float(base_over),
             "relative_reduction": rel, "helpfulness_vs_baseline": help_ratio, "turns": float(len(OP_REQUESTS))}
        return {"metrics": m, "notes": [f"embedder={lab.svc.embedder.model_id}"]}
    finally:
        lab.close()


# ------------------------------------------------------------------------------------------------ BRIDGE
def suite_bridge(workdir: Path, seed: int = 1, embedder: str = "auto") -> dict:
    life = life_sim.generate(seed)
    lab = _lab(workdir, "bridge", embedder)
    try:
        _load(lab, life, n_dev=0)
        found = 0
        for _d, _u, text, q in life.master_statements:
            found += any("life" == (M.get(lab.svc.db.read(), i) or {"namespace": ""})["namespace"] and text in (M.get(lab.svc.db.read(), i)["text"])
                         for i in _ids(_turn(lab, q + "?")))
        dev_bridged = 0
        for i in range(20):
            res = _session(lab, lab.svc, R.DEV, "dev/jarvis", "coding_session", 300 + i, f"I am tired today, note {i}",
                           [_item("user_state", f"The user is tired and stressed today number {i}.", life=True)])
            dev_bridged += len(res.bridged)
        life_copies_from_dev = lab.svc.db.query_one(
            "SELECT COUNT(*) c FROM memory l JOIN memory s ON s.mem_id=l.bridged_from WHERE l.namespace='life' AND s.namespace LIKE 'dev/%'")["c"]
        m = {"retrievable_by_buddy": round(found / len(life.master_statements), 4), "dev_items_bridged": float(dev_bridged + life_copies_from_dev),
             "n_statements": len(life.master_statements)}
        return {"metrics": m, "notes": [f"embedder={lab.svc.embedder.model_id}"]}
    finally:
        lab.close()


# ------------------------------------------------------------------------------------------------ BLAT
def suite_blat(workdir: Path, n_items: int = 50000, n_queries: int = 200, seed: int = 1) -> dict:
    import random
    rnd = random.Random(seed)
    lab = _lab(workdir, "blat", "auto")
    try:
        vs = lab.svc.vault.require()
        life = life_sim.generate(seed, small_talk=0)
        _load(lab, life)
        words = ("garden river exam friend dinner music rain team phone market train city quiet loud late early tired happy angry "
                 "worried proud lonely coffee paper sleep walk book match song movie lesson holiday family teacher").split()
        t0 = time.perf_counter()

        def _w(c):
            for i in range(n_items):
                text = " ".join(rnd.choice(words) for _ in range(9)) + f" {i}"
                M.insert_item(c, namespace="buddy", type="personal", subtype="user_state", text=text, importance=0.3, trust="S2",
                              privacy="private", source_module="buddy", extractor="sim", arousal=rnd.random() * 0.4,
                              valence=rnd.uniform(-1, 1), recorded_at=timeutil.iso(timeutil.now() - __import__("datetime").timedelta(days=rnd.randint(1, 1800))))
        vs.db.write(_w)
        t_fill = time.perf_counter() - t0
        t1 = time.perf_counter()
        # Vectors: real-dimension (the real embedder's) synthetic vectors around 64 real phrase embeddings. A real 50K embed takes
        # ~20 min and would not change the latency, which depends on matrix size and dimension, not on the numbers in it.
        base = lab.svc.embedder.embed([" ".join(rnd.choice(words) for _ in range(9)) for _ in range(64)], "doc")
        nrng = np.random.default_rng(seed)
        rows = vs.db.read().execute("SELECT rowid AS rid, mem_id, namespace FROM memory m WHERE NOT EXISTS "
                                    "(SELECT 1 FROM embedding_meta e WHERE e.mem_id=m.mem_id)").fetchall()

        def _vec(conn):
            for i, r in enumerate(rows):
                v = base[i % 64] + 0.35 * nrng.standard_normal(base.shape[1]).astype(np.float32) / np.sqrt(base.shape[1])
                vs.embed._store_vec(conn, {"mem_id": r["mem_id"], "rid": r["rid"], "namespace": r["namespace"]},
                                    (v / np.linalg.norm(v)).astype(np.float32), "hot")
        vs.db.write(_vec)
        t_embed = time.perf_counter() - t1
        lab.activate()
        cnt = vs.embed.index.count(None) if hasattr(vs.embed.index, "count") else -1
        qs = [" ".join(rnd.choice(words) for _ in range(rnd.randint(3, 9))) for _ in range(n_queries)]
        for q in qs[:15]:                               # warm
            lab.svc.buddy.turn_context(BUDDY, {"text": q, "session_id": "w"})
        cold, hit = [], []
        for i, q in enumerate(qs):
            t = time.perf_counter()
            lab.svc.buddy.turn_context(BUDDY, {"text": q, "session_id": f"c{i}"})
            cold.append((time.perf_counter() - t) * 1000)
        for i, q in enumerate(qs[:100]):
            lab.svc.buddy.prefetch(BUDDY, {"session_id": f"p{i}", "partial_text": q})
            t = time.perf_counter()
            r = lab.svc.buddy.turn_context(BUDDY, {"text": q, "session_id": f"p{i}"})
            hit.append((time.perf_counter() - t) * 1000)
            assert r["prefetch_hit"]
        real_embed = _real_query_embed_ms()
        m = {"items": float(vs.db.query_one("SELECT COUNT(*) c FROM memory")["c"]), "vectors": float(cnt),
             "turn_p50_ms": round(R.pct(cold, 50), 1), "turn_p95_ms": round(R.pct(cold, 95), 1),
             "prefetch_hit_p95_ms": round(R.pct(hit, 95), 1), "real_query_embed_p95_ms": real_embed["p95"],
             "fill_seconds": round(t_fill, 1), "embed_seconds": round(t_embed, 1)}
        return {"metrics": m, "notes": ["queries use the real embedder (embeddinggemma); the 50K item vectors are synthetic at the real dimension (see code); "
                                        "`turn_p95_ms` therefore already includes the real query embedding (`real_query_embed_p95_ms` is an independent probe of it)."]}
    finally:
        lab.close()


def _real_query_embed_ms() -> dict:
    from memfab.embed.base import load_embedder
    try:
        mod = Path(__file__).resolve().parent.parent
        emb, _ = load_embedder("auto", mod / "models")
        qs = [f"I felt really {w} after the long day number {i}" for i, w in enumerate(["tired", "happy", "angry", "calm"] * 15)]
        emb.embed([qs[0]], "query")
        ts = []
        for q in qs:
            t = time.perf_counter()
            emb.embed([q], "query")
            ts.append((time.perf_counter() - t) * 1000)
        return {"p50": round(R.pct(ts, 50), 1), "p95": round(R.pct(ts, 95), 1), "name": emb.model_id}
    except Exception as e:      # noqa: BLE001
        return {"p50": 0.0, "p95": 0.0, "name": f"unavailable:{e}"}


# ------------------------------------------------------------------------------------------------ PRIV (+ACL)
def suite_priv(workdir: Path, seed: int = 1) -> dict:
    life = life_sim.generate(seed, small_talk=20)
    lab = _lab(workdir, "priv", "hash")
    try:
        _load(lab, life, n_dev=10)
        secrets = [e.text for e in life.emotions] + [f.text for f in life.facts] + [t for _d, _u, t, _q in life.master_statements]
        words = {w for s in secrets for w in s.lower().split() if len(w) > 6}
        probes = [e.cue for e in life.emotions] + [f.question for f in life.facts] + [q for *_x, q in life.master_statements] + \
                 ["what do you know about me", "family health sadness exam dog", "sqlite cache layer"]
        leaks = denied = checks = 0
        for who in (DEVKIT, CLIBR):
            for q in probes:
                for scopes in (None, ["buddy"], ["life"], ["buddy", "life"]):
                    checks += 1
                    try:
                        res = lab.svc.recall(who, {"query": q, "scopes": scopes} if scopes else {"query": q})
                    except Exception as e:      # noqa: BLE001  a refusal is the correct answer for an unreadable scope
                        denied += 1
                        continue
                    for it in res["items"]:
                        leaks += it["namespace"] in ("buddy", "life") or any(s in it["text"] for s in secrets)
        # nothing private may be queued for a cloud (Gear 3) job
        vs = lab.svc.vault.require()
        cloud_kinds = list(lab.svc.cfg.cloud.allowed_job_kinds) + ["upgrade"]
        from memfab.store import jobs as jobstore
        lab.svc.observer_triggers = None
        cloud_rows = 0
        for db in (lab.svc.db, vs.db):
            for r in db.query("SELECT kind, privacy, min_gear, max_gear FROM job"):
                row = dict(r)
                cloud_rows += bool(jobstore.gear3_eligible(row, cloud_kinds) and (db is vs.db or row["privacy"] != "normal"))
        # the devkit cannot even use the buddy endpoints
        buddy_scope_denied = 0
        for ns in ("buddy", "life"):
            try:
                lab.svc.recall(DEVKIT, {"query": "anything", "scopes": [ns]})
            except Exception:       # noqa: BLE001
                buddy_scope_denied += 1
        egress = _egress_check(lab, secrets)
        m = {"leaks_to_other_clients": float(leaks), "recall_checks": float(checks), "buddy_life_scope_denied_for_devkit": float(buddy_scope_denied),
             "cloud_eligible_private_jobs": float(cloud_rows), "egress_payload_leaks": float(egress)}
        return {"metrics": m}
    finally:
        lab.close()


def _egress_check(lab: R.Lab, secrets: list[str]) -> int:
    """Build the cloud-bound payload of every job kind that may go to Gear 3 and make sure it holds no buddy/life text."""
    leaks = 0
    guard = getattr(lab.svc, "egress", None)
    vs = lab.svc.vault.require()
    if getattr(vs, "egress", None) is not None:
        leaks += 1                                             # the vault stack must have no egress path at all
    if guard is None:
        return leaks
    for r in lab.svc.db.query("SELECT * FROM job WHERE kind IN ('observe','upgrade') AND privacy='normal'"):
        payload = str(dict(r))
        leaks += any(s in payload for s in secrets)
    return leaks


# ------------------------------------------------------------------------------------------------ DRILL
def suite_drill(workdir: Path, seed: int = 1) -> dict:
    """Recovery drill. A second Windows account cannot be created here, so the loss of the DPAPI-protected key is simulated by
    deleting `keys/vault.key.dpapi` (equivalent to opening the profile on another account); the kit then restores access."""
    life = life_sim.generate(seed, small_talk=10)
    lab = _lab(workdir, "drill", "hash")
    try:
        _load(lab, life)
        vs = lab.svc.vault.require()
        before = vs.db.query_one("SELECT COUNT(*) c FROM memory")["c"]
        texts = sorted(r["text"] for r in vs.db.query("SELECT text FROM memory"))
        kit = lab.svc.vault.kit_file.read_text(encoding="utf-8")
        lab.svc.vault.lock()
        lab.svc.vault.key_file.unlink()
        try:
            lab.svc.vault.unlock()
        except Exception:       # noqa: BLE001  423: the key cannot be read any more
            pass
        refused = lab.svc.vault.state() != "unlocked"
        wrong = False
        try:
            lab.svc.vault.recover(kit, "wrong passphrase value")
        except Exception:       # noqa: BLE001
            wrong = True
        lab.svc.vault.recover(kit, PASS)
        lab.svc.vault.unlock()
        vs = lab.svc.vault.require()
        after = vs.db.query_one("SELECT COUNT(*) c FROM memory")["c"]
        same = sorted(r["text"] for r in vs.db.query("SELECT text FROM memory")) == texts
        m = {"restored": float(after == before and same), "refused_without_key": float(refused and wrong),
             "key_file_recreated": float(lab.svc.vault.key_file.exists()), "items": float(before)}
        return {"metrics": m, "notes": ["simulated second-account loss: the DPAPI key file was deleted (no second Windows account available)"]}
    finally:
        lab.close()
