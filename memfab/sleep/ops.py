"""Delta ops (plan 16.3): the only thing a sleep model may emit. Code validates and applies them under the guards.

The model sees short local ids (`m1`, `e1`); anything it names that is not in the prompt is dropped. Every op is checked
against rules the model cannot argue with: protected items become review items, merged text must be grounded in the
children's text, trust never rises above what the evidence supports, and nothing a sleep job writes is ever S0.
"""
from __future__ import annotations

import json
import re

from memfab import ids, timeutil
from memfab.observer.schema import SUBTYPE_TYPE
from memfab.sleep.guards import PRIVACY_RANK, Protected, RunCtx, is_protected
from memfab.store import memory as M

ALL_OPS = ("MERGE", "SUPERSEDE", "FLAG_CONFLICT", "PROMOTE", "LINK", "EDGE", "SUMMARY", "ENTITY_DESC", "BLOCK_SUGGEST",
           "CONFIRM", "NOOP")
PROMOTE_TO = ("procedure", "preference", "user_fact")
SUMMARY_LEVELS = ("task", "project", "routine", "period", "entity", "life_chapter")
_STOP = set("the a an and or of to in on for with is are was were be been it this that these those at by from as we our "
            "they their you your i my not no but if then than so do did does has have had will would should can could "
            "use used using".split())
_WORD = re.compile(r"[a-z0-9][a-z0-9_\-\.]{1,}")


def json_schema(allowed: tuple[str, ...] | list[str]) -> dict:
    """One flat object per op (works with Ollama structured outputs and the cloud router alike)."""
    s = {"type": "string"}
    arr = {"type": "array", "items": {"type": "string"}}
    props = {"op": {"enum": list(allowed)}, "ids": arr, "id": s, "old_id": s, "new_id": s, "text": s, "new_text": s,
             "reason": s, "importance": {"type": "number"}, "to_subtype": {"enum": list(PROMOTE_TO)},
             "mem_id": s, "entity": s, "kind": s, "role": {"enum": ["subject", "object", "mention"]},
             "src": s, "rel": s, "dst": s, "fact_text": s, "valid_from": s, "level": {"enum": list(SUMMARY_LEVELS)},
             "scope_id": s, "child_ids": arr, "entity_id": s, "description": s, "label": s, "explanation": s}
    return {"type": "object", "properties": {"ops": {"type": "array", "items": {
        "type": "object", "properties": props, "required": ["op"]}}}, "required": ["ops"]}


def tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP and len(w) > 2}


def grounded(text: str, sources: list[str], min_ratio: float) -> bool:
    """Share of the new text's content words that appear somewhere in the sources (guards against invention)."""
    t = tokens(text)
    if not t:
        return False
    pool: set[str] = set()
    for s in sources:
        pool |= tokens(s)
    return len(t & pool) / len(t) >= min_ratio


class IdMap:
    """m1.. -> mem_id, e1.. -> entity_id for one prompt."""

    def __init__(self):
        self.mem: dict[str, str] = {}
        self.ent: dict[str, str] = {}
        self.rmem: dict[str, str] = {}

    def add_mem(self, mem_id: str) -> str:
        if mem_id in self.rmem:
            return self.rmem[mem_id]
        short = f"m{len(self.mem) + 1}"
        self.mem[short], self.rmem[mem_id] = mem_id, short
        return short

    def add_ent(self, entity_id: str) -> str:
        for k, v in self.ent.items():
            if v == entity_id:
                return k
        short = f"e{len(self.ent) + 1}"
        self.ent[short] = entity_id
        return short

    def m(self, short) -> str | None:
        return self.mem.get(str(short or "").strip().lower())

    def e(self, short) -> str | None:
        return self.ent.get(str(short or "").strip().lower())

    def dump(self) -> dict:
        return {"mem": self.mem, "ent": self.ent}

    @classmethod
    def load(cls, d: dict) -> "IdMap":
        x = cls()
        x.mem, x.ent = dict(d.get("mem", {})), dict(d.get("ent", {}))
        x.rmem = {v: k for k, v in x.mem.items()}
        return x


# ---------------------------------------------------------------------- applying
def apply_ops(svc, conn, ctx: RunCtx, ops: list[dict], idm: IdMap, allowed: tuple[str, ...], *,
              unit: dict | None = None) -> dict:
    """Apply one model answer. Returns counters; never raises for a bad op (it is dropped and counted)."""
    out = {"applied": 0, "dropped": 0, "review": 0}
    for raw in ops or []:
        op = str(raw.get("op", "")).upper() if isinstance(raw, dict) else ""
        if op not in allowed or op == "NOOP":
            if op and op != "NOOP":
                ctx.stats["drop:op_not_allowed"] += 1
                out["dropped"] += 1
            continue
        try:
            fn = _HANDLERS[op]
            res = fn(svc, conn, ctx, raw, idm, unit or {})
        except Protected as e:
            ctx.stats["blocked:protected"] += 1
            ctx.review(conn, "sleep_suggestion", [str(e)], f"sleep job {ctx.job} wanted to change a protected item ({op})")
            out["review"] += 1
            continue
        if res is True:
            ctx.stats[f"op:{op}"] += 1
            out["applied"] += 1
        elif res:
            ctx.stats[f"drop:{res}"] += 1
            out["dropped"] += 1
    return out


def _items(conn, idm: IdMap, shorts) -> list | None:
    rows = []
    for s in shorts or []:
        mid = idm.m(s)
        r = M.get(conn, mid) if mid else None
        if r is None:
            return None
        rows.append(r)
    return rows


def _majority(vals: list[str]) -> str:
    return max(set(vals), key=lambda v: (vals.count(v), v))


def _evidence(conn, mem_ids: list[str]) -> list[str]:
    out: list[str] = []
    for m in mem_ids:
        out += [r["event_id"] for r in conn.execute("SELECT event_id FROM provenance WHERE mem_id=? ORDER BY event_id", (m,))]
    return list(dict.fromkeys(out))


def _entity_links(conn, mem_ids: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in mem_ids:
        out += [(r["entity_id"], r["role"]) for r in conn.execute(
            "SELECT entity_id, role FROM mem_entity WHERE mem_id=? ORDER BY entity_id, role", (m,))]
    return list(dict.fromkeys(out))


def _not_sleep_s0(trust: str) -> str:
    return "S1" if trust == "S0" else trust


def op_merge(svc, conn, ctx, raw, idm, unit):
    rows = _items(conn, idm, raw.get("ids"))
    if rows is None or len({r["mem_id"] for r in rows}) < 2:
        return "unknown_or_short_ids"
    if len({r["namespace"] for r in rows}) != 1:
        return "cross_namespace"
    if any(r["status"] not in ("active", "tentative") for r in rows):
        return "inactive_item"
    prot = [r["mem_id"] for r in rows if is_protected(r)]
    if prot:
        raise Protected(",".join(prot))
    text = (raw.get("text") or "").strip()
    if not 8 <= len(text) <= 400:
        return "bad_text"
    if not grounded(text, [r["text"] + " " + (r["verbatim"] or "") for r in rows], 0.6):
        return "ungrounded_text"
    # "merge only items that say the same thing": the merged text must still carry each child's content
    # (a merge that silently drops one fact is the drift this guard exists to stop)
    if any(not grounded(r["text"], [text], 0.8) for r in rows):
        return "merge_loses_content"
    mids = [r["mem_id"] for r in rows]
    sub = _majority([r["subtype"] for r in rows])
    imp = max(r["importance"] for r in rows)
    slots = {r["slot_key"] for r in rows}
    best = min(rows, key=lambda r: (M.trust_rank(r["trust"]), -r["importance"]))
    status = "active" if any(r["status"] == "active" for r in rows) else "tentative"
    new_id = ctx.new_item(
        conn, namespace=rows[0]["namespace"], type=SUBTYPE_TYPE.get(sub, rows[0]["type"]), subtype=sub, text=text,
        verbatim=best["verbatim"], importance=imp, criticality=max(r["criticality"] for r in rows),
        trust=_not_sleep_s0(M.best_trust([r["trust"] for r in rows])),
        privacy=max((r["privacy"] for r in rows), key=lambda p: PRIVACY_RANK[p]),
        source_module=best["source_module"], subject_entity_id=best["subject_entity_id"],
        predicate=best["predicate"], object_text=best["object_text"],
        slot_key=slots.pop() if len(slots) == 1 else None, sensitivity=best["sensitivity"],
        closure_status=best["closure_status"], confidence=max(r["confidence"] for r in rows), status=status,
        valid_from=min((r["valid_from"] for r in rows if r["valid_from"]), default=None),
        stream_id=best["stream_id"], task_id=best["task_id"], routine_id=best["routine_id"],
        project_id=best["project_id"], evidence=_evidence(conn, mids), entities=_entity_links(conn, mids),
        emotion_label=best["emotion_label"], valence=best["valence"], arousal=best["arousal"])
    for r in rows:
        ctx.set_status(conn, r["mem_id"], "superseded", superseded_by=new_id)
    return True


def _trust_ok(new, old) -> bool:
    return M.trust_rank(new["trust"]) <= M.trust_rank(old["trust"]) and new["recorded_at"] >= old["recorded_at"]


def op_supersede(svc, conn, ctx, raw, idm, unit):
    old_id, new_short = idm.m(raw.get("old_id")), raw.get("new_id")
    old = M.get(conn, old_id) if old_id else None
    if old is None or old["status"] not in ("active", "tentative"):
        return "unknown_or_inactive_old"
    if is_protected(old):
        raise Protected(old["mem_id"])
    new_id = idm.m(new_short) if new_short else None
    if new_id:
        new = M.get(conn, new_id)
        if new is None or new["status"] not in ("active", "tentative") or new_id == old_id:
            return "bad_new_id"
        if not _trust_ok(new, old):
            # a lower-trust or older item may not overwrite the other: the owner decides
            return _flag(ctx, conn, [old, new], "sleep wanted to supersede by a lower-trust or older item")
        ctx.set_status(conn, old_id, "superseded", superseded_by=new_id, valid_to=new["valid_from"] or new["recorded_at"])
        return True
    text = (raw.get("new_text") or "").strip()
    if not 8 <= len(text) <= 400 or not raw.get("reason"):
        return "bad_text_or_reason"
    pool = [old["text"], old["verbatim"] or ""] + [svc.raw_text(e) or "" for e in _evidence(conn, [old_id])[:3]]
    if not grounded(text, pool, 0.6):
        return "ungrounded_text"          # a rewrite must be supported by the item or its own evidence
    nid = ctx.new_item(
        conn, namespace=old["namespace"], type=old["type"], subtype=old["subtype"], text=text, verbatim=None,
        importance=old["importance"], criticality=old["criticality"], trust=_not_sleep_s0(old["trust"]),
        privacy=old["privacy"], source_module=old["source_module"], subject_entity_id=old["subject_entity_id"],
        predicate=old["predicate"], slot_key=old["slot_key"], sensitivity=old["sensitivity"],
        closure_status=old["closure_status"], confidence=min(old["confidence"], 0.7), status="tentative",
        valid_from=timeutil.now_iso(), stream_id=old["stream_id"], task_id=old["task_id"], project_id=old["project_id"],
        evidence=_evidence(conn, [old_id]), entities=_entity_links(conn, [old_id]))
    ctx.set_status(conn, old_id, "superseded", superseded_by=nid)
    return True


def _flag(ctx, conn, rows, why: str):
    for r in rows:
        if not is_protected(r) and r["status"] in ("active", "tentative"):
            ctx.set_status(conn, r["mem_id"], "disputed")
    ctx.review(conn, "conflict", [r["mem_id"] for r in rows], why)
    return True


def op_flag_conflict(svc, conn, ctx, raw, idm, unit):
    rows = _items(conn, idm, raw.get("ids"))
    if rows is None or len({r["mem_id"] for r in rows}) < 2:
        return "unknown_or_short_ids"
    if any(r["status"] not in ("active", "tentative", "disputed") for r in rows):
        return "inactive_item"
    return _flag(ctx, conn, rows, (raw.get("explanation") or "contradicting items")[:400])


def op_confirm(svc, conn, ctx, raw, idm, unit):
    mid = idm.m(raw.get("id"))
    r = M.get(conn, mid) if mid else None
    if r is None or r["status"] != "tentative":
        return "not_tentative"
    if is_protected(r):
        raise Protected(mid)
    n = conn.execute("SELECT COUNT(DISTINCT e.stream_id) n FROM provenance p JOIN event_index e ON e.event_id=p.event_id "
                     "WHERE p.mem_id=?", (mid,)).fetchone()["n"]
    if n < svc.cfg.sleep.corroboration_sessions:
        return "not_corroborated"          # the model cannot confirm what the evidence does not corroborate
    ctx.update(conn, "memory", {"mem_id": mid}, {"status": "active", "confidence": min(1.0, r["confidence"] + 0.15)})
    return True


def op_promote(svc, conn, ctx, raw, idm, unit):
    to = raw.get("to_subtype")
    if to not in PROMOTE_TO:
        return "bad_subtype"
    rows = _items(conn, idm, [raw.get("id"), *(raw.get("ids") or [])])
    if rows is None:
        return "unknown_ids"
    rows = list({r["mem_id"]: r for r in rows}.values())
    if any(r["status"] not in ("active", "tentative") for r in rows) or len({r["namespace"] for r in rows}) != 1:
        return "inactive_or_mixed"
    support = _evidence(conn, [r["mem_id"] for r in rows])
    streams = {x["stream_id"] for x in conn.execute(
        "SELECT DISTINCT stream_id FROM event_index WHERE event_id IN (%s)" % ",".join("?" * len(support)), support)} if support else set()
    if len(rows) < 2 or len(streams) < 2 and len(rows) < 3:
        return "not_enough_support"        # >= 2 independent uses before a lesson becomes a procedure
    text = (raw.get("text") or raw.get("fact_text") or "").strip()
    if not 8 <= len(text) <= 400 or not grounded(text, [r["text"] for r in rows], 0.5):
        return "bad_or_ungrounded_text"
    first = rows[0]
    worst = max((r["trust"] for r in rows), key=M.trust_rank)
    nid = ctx.new_item(
        conn, namespace=first["namespace"], type=SUBTYPE_TYPE[to], subtype=to, text=text, importance=max(r["importance"] for r in rows),
        trust=_not_sleep_s0(worst) if M.trust_rank(worst) >= 1 else "S1", privacy=max((r["privacy"] for r in rows), key=lambda p: PRIVACY_RANK[p]),
        source_module=first["source_module"], status="active" if to == "procedure" else "tentative",
        confidence=0.6, valid_from=timeutil.now_iso(), task_id=first["task_id"], project_id=first["project_id"],
        routine_id=first["routine_id"], evidence=support, entities=_entity_links(conn, [r["mem_id"] for r in rows]))
    ctx.stats[f"promoted:{to}"] += 1
    return nid is not None


def _entity(conn, ctx, namespace: str, name: str, kind: str, privacy: str) -> str | None:
    """Exact-name lookup or tracked creation (no fuzzy aliasing: that would write untracked rows)."""
    name = (name or "").strip()
    if not name:
        return None
    norm = M.norm_name(name)
    root = M.ns_root(namespace)
    hit = M._entity_candidates(conn, [root], norm, kind if kind in ENT_KINDS else None)
    if hit:
        return hit
    kind = kind if kind in ENT_KINDS else "concept"
    eid = ids.new_id("en")
    now = timeutil.now_iso()
    ctx.insert(conn, "entity", {"entity_id": eid, "namespace": root, "name": name[:80], "norm_name": norm, "kind": kind,
                                "aliases_json": "[]", "description": None, "privacy": privacy, "merged_into": None,
                                "created_at": now, "updated_at": now})
    return eid


ENT_KINDS = ("person", "project", "module", "file", "concept", "place", "service", "org", "routine", "site", "tool",
             "event", "other")


def op_link(svc, conn, ctx, raw, idm, unit):
    mid = idm.m(raw.get("mem_id"))
    r = M.get(conn, mid) if mid else None
    if r is None or r["status"] not in ("active", "tentative"):
        return "unknown_item"
    if is_protected(r):
        raise Protected(mid)
    role = raw.get("role") if raw.get("role") in ("subject", "object", "mention") else "mention"
    eid = _entity(conn, ctx, r["namespace"], raw.get("entity"), raw.get("kind") or "concept", r["privacy"])
    if eid is None:
        return "no_entity"
    ctx.link(conn, "mem_entity", {"mem_id": mid, "entity_id": eid, "role": role})
    return True


def op_edge(svc, conn, ctx, raw, idm, unit):
    mid = idm.m(raw.get("mem_id")) if raw.get("mem_id") else None
    src_item = M.get(conn, mid) if mid else None
    ns = (src_item["namespace"] if src_item else unit.get("namespace")) or ""
    if not ns or not (raw.get("rel") or "").strip() or not (raw.get("fact_text") or "").strip():
        return "bad_edge"
    if src_item is not None and is_protected(src_item):
        raise Protected(mid)
    priv = src_item["privacy"] if src_item else "normal"
    a = idm.e(raw.get("src")) or _entity(conn, ctx, ns, raw.get("src"), "concept", priv)
    b = idm.e(raw.get("dst")) or _entity(conn, ctx, ns, raw.get("dst"), "concept", priv)
    if not a or not b or a == b:
        return "bad_edge"
    rel = re.sub(r"\s+", "_", raw["rel"].strip().lower())[:40]
    if conn.execute("SELECT 1 FROM edge WHERE src_entity_id=? AND rel=? AND dst_entity_id=? AND invalidated_at IS NULL",
                    (a, rel, b)).fetchone():
        return "duplicate_edge"
    eid = ids.new_id("ed")
    ctx.insert(conn, "edge", {"edge_id": eid, "namespace": M.ns_root(ns), "src_entity_id": a, "rel": rel,
                              "dst_entity_id": b, "fact_text": raw["fact_text"].strip()[:300],
                              "valid_from": raw.get("valid_from") or None, "valid_to": None,
                              "recorded_at": timeutil.now_iso(), "invalidated_at": None,
                              "source_mem_id": mid, "confidence": 0.6, "run_id": ctx.run_id})
    return True


def op_entity_desc(svc, conn, ctx, raw, idm, unit):
    eid = idm.e(raw.get("entity_id"))
    desc = (raw.get("description") or "").strip()
    if eid is None or not 8 <= len(desc) <= 400:
        return "bad_entity_or_text"
    ent = conn.execute("SELECT * FROM entity WHERE entity_id=?", (eid,)).fetchone()
    pool = [r["text"] for r in conn.execute(
        "SELECT m.text FROM memory m JOIN mem_entity x ON x.mem_id=m.mem_id WHERE x.entity_id=? AND m.status IN ('active','tentative')",
        (eid,))] + [ent["name"]]
    if not grounded(desc, pool, 0.5):
        return "ungrounded_text"
    ctx.update(conn, "entity", {"entity_id": eid}, {"description": desc})
    return True


def op_block_suggest(svc, conn, ctx, raw, idm, unit):
    txt = (raw.get("text") or "").strip()
    if not (raw.get("label") or "").strip() or not txt:
        return "bad_block"
    ctx.review(conn, "block_suggestion", [raw.get("scope_id") or unit.get("namespace") or "", raw["label"]],
               f"{raw['label']}: {txt[:300]} ({(raw.get('reason') or '')[:100]})")
    return True


def op_summary(svc, conn, ctx, raw, idm, unit):
    level = raw.get("level")
    if level not in SUMMARY_LEVELS or not raw.get("scope_id"):
        return "bad_level_or_scope"
    kids = _items(conn, idm, raw.get("child_ids"))
    if not kids:
        return "unknown_children"
    text = (raw.get("text") or raw.get("description") or "").strip()
    if not 20 <= len(text) <= 1500 or not grounded(text, [r["text"] for r in kids], 0.5):
        return "bad_or_ungrounded_text"
    ns = unit.get("namespace") or kids[0]["namespace"]
    scope = str(raw["scope_id"])
    prev = conn.execute("SELECT * FROM summary WHERE level=? AND scope_id=? AND is_current=1", (level, scope)).fetchone()
    if prev is not None:
        ctx.update(conn, "summary", {"sum_id": prev["sum_id"]}, {"is_current": 0})
    times = sorted(r["valid_from"] or r["recorded_at"] for r in kids)
    ctx.insert(conn, "summary", {
        "sum_id": ids.new_id("sum"), "namespace": ns, "level": level, "scope_id": scope,
        "period_start": times[0][:10], "period_end": times[-1][:10], "text": text,
        "child_ids_json": json.dumps(sorted(r["mem_id"] for r in kids)), "version": (prev["version"] + 1) if prev else 1,
        "is_current": 1, "extractor": ctx.extractor, "run_id": ctx.run_id, "created_at": timeutil.now_iso()})
    return True


_HANDLERS = {"MERGE": op_merge, "SUPERSEDE": op_supersede, "FLAG_CONFLICT": op_flag_conflict, "PROMOTE": op_promote,
             "LINK": op_link, "EDGE": op_edge, "SUMMARY": op_summary, "ENTITY_DESC": op_entity_desc,
             "BLOCK_SUGGEST": op_block_suggest, "CONFIRM": op_confirm}

__all__ = ["ALL_OPS", "IdMap", "apply_ops", "json_schema", "grounded"]
