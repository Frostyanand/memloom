"""Work-unit planners for the model-driven sleep jobs (plan 16.4 jobs 3-8): read-only, they build prompts and id maps.

One unit = one queue job (`sleep_<job>`), so pre-emption, retries, gear escalation and the egress guard are the ones the
observer already uses. A unit is identified by a hash of the items it covers; once answered, the hash is remembered
(`kv sleep_seen:...`) so a quiet night does not re-ask the same question.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from memfab import timeutil
from memfab.sleep import ops as O
from memfab.sleep.guards import PRIVACY_RANK, is_protected

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
CONFLICT_SUBTYPES = ("decision", "preference", "user_fact", "constraint", "system_fact", "procedure", "user_priority",
                     "world_fact", "goal")
LESSON_SUBTYPES = ("success", "failure", "attempt", "lesson", "decision", "milestone")
ELIGIBLE = ("m.status IN ('active','tentative') AND m.tier<>'pinned' AND m.trust<>'S0' AND m.retention_class<>'core'")

# job -> (allowed ops, may go to the cloud (Gear 3) when every item is normal privacy)
JOB_OPS = {
    "dedupe": (("MERGE", "NOOP"), False),
    "conflicts": (("SUPERSEDE", "FLAG_CONFLICT", "NOOP"), True),
    "corroborate": (("CONFIRM", "NOOP"), False),
    "reflect": (("PROMOTE", "LINK", "EDGE", "ENTITY_DESC", "NOOP"), True),
    "summaries": (("SUMMARY", "NOOP"), False),
}
INSTRUCTIONS = {
    "dedupe": 'Merge only items that state the SAME fact. {"op":"MERGE","ids":["m1","m2"],"text":"<one self-contained statement using only words from the merged items>"}. Otherwise NOOP.',
    "conflicts": ('If two items contradict each other: when the newer one clearly replaces the older one use '
                  '{"op":"SUPERSEDE","old_id":"m1","new_id":"m2"}; when you cannot tell which is right use '
                  '{"op":"FLAG_CONFLICT","ids":["m1","m2"],"explanation":"..."}. Items that merely differ are not conflicts: NOOP.'),
    "corroborate": 'Each tentative item comes with evidence from different sessions. If the evidence supports it use {"op":"CONFIRM","id":"m1"}, otherwise NOOP.',
    "reflect": ('Look for (a) a lesson that worked at least twice: {"op":"PROMOTE","id":"m1","ids":["m2"],"to_subtype":"procedure","text":"..."}; '
                '(b) a preference shown by repeated behaviour: PROMOTE with to_subtype "preference"; (c) a relation: '
                '{"op":"EDGE","mem_id":"m1","src":"e1","rel":"uses","dst":"<name>","fact_text":"..."}; (d) a missing entity link: '
                '{"op":"LINK","mem_id":"m1","entity":"<name>","kind":"tool","role":"object"}; (e) for an entity unit: '
                '{"op":"ENTITY_DESC","entity_id":"e1","description":"<= 300 chars built only from the items"}.'),
    "summaries": ('Write ONE summary of the scope from the given items only: {"op":"SUMMARY","level":"<level>","scope_id":"<scope_id>",'
                  '"text":"<3-6 sentences>","child_ids":["m1","m2",...]} citing every item you used.'),
}


@dataclass
class Unit:
    job: str
    key: str
    namespace: str
    privacy: str
    mem_ids: list[str]
    idm: O.IdMap
    messages: list[dict]
    allowed: tuple[str, ...]
    schema: dict
    max_gear: int = 2
    extra: dict = field(default_factory=dict)

    def payload(self, run_id: str) -> dict:
        return {"run_id": run_id, "job": self.job, "key": self.key, "namespace": self.namespace, "mem_ids": self.mem_ids,
                "idmap": self.idm.dump(), "allowed": list(self.allowed), "extra": self.extra}


def _h(*parts) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:16]


def seen(conn, job: str, key: str) -> bool:
    return conn.execute("SELECT 1 FROM kv WHERE k=?", (f"sleep_seen:{job}:{key}",)).fetchone() is not None


def mark_seen(conn, job: str, key: str) -> None:
    conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)", (f"sleep_seen:{job}:{key}", timeutil.now_iso()))


def _line(idm: O.IdMap, r, *, ents: list[str] | None = None) -> str:
    short = idm.add_mem(r["mem_id"])
    flag = " [PROTECTED]" if is_protected(r) else ""
    e = f" entities={','.join(ents)}" if ents else ""
    return (f"{short} [{(r['valid_from'] or r['recorded_at'])[:10]} {r['subtype']} {r['trust']} status={r['status']} "
            f"evidence={r['evidence_count']}{e}]{flag} {r['text'][:300]}")


def _ents(conn, mem_id: str) -> list[str]:
    return [x["name"] for x in conn.execute(
        "SELECT e.name FROM mem_entity x JOIN entity e ON e.entity_id=x.entity_id WHERE x.mem_id=? ORDER BY e.name LIMIT 5",
        (mem_id,))]


def _system(job: str) -> str:
    base = (PROMPTS / "reflector_base.md").read_text(encoding="utf-8").strip()
    allowed = ", ".join(JOB_OPS[job][0])
    return f"{base}\nALLOWED OPS FOR THIS TASK: {allowed}.\n{INSTRUCTIONS[job]}"


def _privacy(rows) -> str:
    return max((r["privacy"] for r in rows), key=lambda p: PRIVACY_RANK.get(p, 3), default="normal")


def _make(job: str, rows: list, scope: str, key: str, *, ns: str, extra_lines: list[str] | None = None,
          idm: O.IdMap | None = None, conn=None, ents: bool = False, extra: dict | None = None) -> Unit:
    idm = idm or O.IdMap()
    lines = [(_line(idm, r, ents=_ents(conn, r["mem_id"]) if (ents and conn is not None) else None)) for r in rows]
    body = f"SCOPE: {scope}\nITEMS:\n" + "\n".join(lines) + ("\n" + "\n".join(extra_lines) if extra_lines else "")
    priv = _privacy(rows)
    allowed, cloud = JOB_OPS[job]
    return Unit(job=job, key=key, namespace=ns, privacy=priv, mem_ids=[r["mem_id"] for r in rows], idm=idm,
                messages=[{"role": "system", "content": _system(job)}, {"role": "user", "content": body}],
                allowed=allowed, schema=O.json_schema(allowed), max_gear=3 if (cloud and priv == "normal" and ns.split("/")[0] == "dev") else 2,
                extra=extra or {})


def _eligible_rows(conn, where: str = "", params: tuple = ()):
    return conn.execute(f"SELECT m.* FROM memory m WHERE {ELIGIBLE} {where}", params).fetchall()


# ---------------------------------------------------------------------- dedupe / conflicts
def _cos(a: np.ndarray, b: np.ndarray) -> float:
    d = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b) / d if d else 0.0


def _entity_groups(conn, subtypes: tuple | None, need_no_slot: bool):
    q = ("SELECT m.*, x.entity_id AS ent FROM memory m JOIN mem_entity x ON x.mem_id=m.mem_id AND x.role IN ('subject','object') "
         f"WHERE {ELIGIBLE}")
    p: list = []
    if subtypes:
        q += " AND m.subtype IN (%s)" % ",".join("?" * len(subtypes))
        p += list(subtypes)
    if need_no_slot:
        q += " AND m.slot_key IS NULL"
    q += " ORDER BY m.namespace, x.entity_id, m.recorded_at"
    groups: dict[tuple, dict] = {}
    for r in conn.execute(q, p):
        groups.setdefault((r["namespace"], r["ent"]), {})[r["mem_id"]] = r
    return groups


def plan_dedupe(svc, conn, run_id: str, cap: int) -> list[Unit]:
    thr = svc.cfg.sleep.dedupe_cosine
    out: list[Unit] = []
    claimed: set[str] = set()
    for (ns, _ent), g in _entity_groups(conn, None, False).items():
        if len(g) < 2:
            continue
        vec = {m: svc.embed.vector_of(conn, m) for m in g}
        ids_ = [m for m in g if vec[m] is not None and m not in claimed]
        parent = {m: m for m in ids_}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i, a in enumerate(ids_):
            for b in ids_[i + 1:]:
                if g[a]["type"] == g[b]["type"] and _cos(vec[a], vec[b]) >= thr:
                    parent[find(a)] = find(b)
        clusters: dict[str, list[str]] = {}
        for m in ids_:
            clusters.setdefault(find(m), []).append(m)
        for members in clusters.values():
            if len(members) < 2:
                continue
            members = sorted(members, key=lambda m: -g[m]["importance"])[:8]
            key = _h(*sorted(members))
            if seen(conn, "dedupe", key):
                continue
            claimed.update(members)
            out.append(_make("dedupe", [g[m] for m in sorted(members, key=lambda m: g[m]["recorded_at"])],
                             f"{ns} (near-duplicates)", key, ns=ns, conn=conn))
            if len(out) >= cap:
                return out
    return out


def plan_conflicts(svc, conn, run_id: str, cap: int) -> list[Unit]:
    out: list[Unit] = []
    for (ns, ent), g in _entity_groups(conn, CONFLICT_SUBTYPES, True).items():
        by_sub: dict[str, list] = {}
        for r in g.values():
            by_sub.setdefault(r["subtype"], []).append(r)
        for sub, rows in by_sub.items():
            if len(rows) < 2:
                continue
            rows = sorted(rows, key=lambda r: r["recorded_at"])[-8:]
            key = _h(*sorted(r["mem_id"] for r in rows))
            if seen(conn, "conflicts", key):
                continue
            out.append(_make("conflicts", rows, f"{ns} / {sub} items about one entity", key, ns=ns, conn=conn, ents=True))
            if len(out) >= cap:
                return out
    return out


# ---------------------------------------------------------------------- corroborate
def _streams(conn, mem_id: str) -> list[str]:
    return [r["stream_id"] for r in conn.execute(
        "SELECT DISTINCT e.stream_id FROM provenance p JOIN event_index e ON e.event_id=p.event_id WHERE p.mem_id=? "
        "ORDER BY e.stream_id", (mem_id,))]


def plan_corroborate(svc, conn, run_id: str, cap: int) -> list[Unit]:
    need = svc.cfg.sleep.corroboration_sessions
    rows = [r for r in _eligible_rows(conn, "AND m.status='tentative' AND m.subtype IN ('preference','user_fact','procedure','goal')")
            if len(_streams(conn, r["mem_id"])) >= need]
    out: list[Unit] = []
    for i in range(0, len(rows), 6):
        chunk = rows[i:i + 6]
        key = _h(*sorted(r["mem_id"] for r in chunk))
        if seen(conn, "corroborate", key):
            continue
        extra = []
        idm = O.IdMap()
        for r in chunk:
            short = idm.add_mem(r["mem_id"])
            for sid in _streams(conn, r["mem_id"])[:3]:
                ev = conn.execute("SELECT e.event_id FROM provenance p JOIN event_index e ON e.event_id=p.event_id "
                                  "WHERE p.mem_id=? AND e.stream_id=? LIMIT 1", (r["mem_id"], sid)).fetchone()
                txt = (svc.raw_text(ev["event_id"]) or "")[:240].replace("\n", " ")
                extra.append(f"EVIDENCE for {short} (session {sid[-6:]}): {txt}")
        out.append(_make("corroborate", chunk, "tentative items with evidence from several sessions", key,
                         ns=chunk[0]["namespace"], idm=idm, extra_lines=extra, conn=conn))
        if len(out) >= cap:
            break
    return out


# ---------------------------------------------------------------------- reflect
def plan_reflect(svc, conn, run_id: str, cap: int) -> list[Unit]:
    out: list[Unit] = []
    for col in ("task_id", "routine_id"):
        q = (f"SELECT m.* FROM memory m WHERE {ELIGIBLE} AND m.{col} IS NOT NULL AND m.status='active' "
             f"AND m.subtype IN ({','.join('?' * len(LESSON_SUBTYPES))}) ORDER BY m.{col}, m.recorded_at")
        groups: dict[str, list] = {}
        for r in conn.execute(q, LESSON_SUBTYPES):
            groups.setdefault(r[col], []).append(r)
        for gid, rows in groups.items():
            if len(rows) < 3:
                continue
            rows = rows[-12:]
            key = _h(col, *sorted(r["mem_id"] for r in rows))
            if seen(conn, "reflect", key):
                continue
            out.append(_make("reflect", rows, f"{col.replace('_id', '')} {gid}", key, ns=rows[0]["namespace"], conn=conn, ents=True,
                             extra={"scope": gid}))
            if len(out) >= cap:
                return out
    # entities with enough evidence and a stale or missing description
    for ent in conn.execute(
            "SELECT e.* FROM entity e WHERE e.merged_into IS NULL AND (SELECT COUNT(*) FROM mem_entity x JOIN memory m ON m.mem_id=x.mem_id "
            "WHERE x.entity_id=e.entity_id AND m.status='active') >= 5 ORDER BY e.entity_id"):
        rows = conn.execute(f"SELECT m.* FROM memory m JOIN mem_entity x ON x.mem_id=m.mem_id WHERE x.entity_id=? AND {ELIGIBLE} "
                            "AND m.status='active' ORDER BY m.importance DESC, m.recorded_at DESC LIMIT 12", (ent["entity_id"],)).fetchall()
        if len(rows) < 4:
            continue
        key = _h("ent", ent["entity_id"], *sorted(r["mem_id"] for r in rows))
        if seen(conn, "reflect", key):
            continue
        idm = O.IdMap()
        e1 = idm.add_ent(ent["entity_id"])
        out.append(_make("reflect", rows, f"entity {e1}: {ent['name']} ({ent['kind']})", key, ns=ent["namespace"], idm=idm, conn=conn,
                         extra_lines=[f"CURRENT DESCRIPTION of {e1}: {ent['description'] or '(none)'}"]))
        if len(out) >= cap:
            break
    return out


# ---------------------------------------------------------------------- summaries
def _scopes(conn, now_iso: str):
    """(level, scope_id, namespace, rows) for every summarisable scope, items from active memory only."""
    top = "ORDER BY m.importance DESC, m.recorded_at DESC LIMIT 40"
    for r in conn.execute("SELECT DISTINCT namespace FROM memory WHERE status='active' AND namespace LIKE 'dev/%'"):
        rows = conn.execute(f"SELECT m.* FROM memory m WHERE m.namespace=? AND m.status='active' AND m.subtype IN "
                            f"('decision','constraint','system_fact','success','failure','milestone','lesson','procedure','user_priority') {top}",
                            (r["namespace"],)).fetchall()
        if len(rows) >= 4:
            yield "project", r["namespace"], r["namespace"], rows
    for t in conn.execute("SELECT task_id, namespace FROM task"):
        rows = conn.execute(f"SELECT m.* FROM memory m WHERE m.task_id=? AND m.status='active' {top}", (t["task_id"],)).fetchall()
        if len(rows) >= 4:
            yield "task", t["task_id"], t["namespace"], rows
    cur_month = now_iso[:7]
    for r in conn.execute("SELECT namespace, substr(COALESCE(valid_from, recorded_at),1,7) AS mo, COUNT(*) n FROM memory "
                          "WHERE status='active' GROUP BY namespace, mo HAVING n >= 6 ORDER BY namespace, mo"):
        if r["mo"] >= cur_month:
            continue                       # only closed months
        rows = conn.execute(f"SELECT m.* FROM memory m WHERE m.namespace=? AND m.status='active' AND "
                            f"substr(COALESCE(m.valid_from, m.recorded_at),1,7)=? {top}", (r["namespace"], r["mo"])).fetchall()
        yield "period", f"{r['namespace']}@{r['mo']}", r["namespace"], rows


def plan_summaries(svc, conn, run_id: str, cap: int) -> list[Unit]:
    out: list[Unit] = []
    for level, scope, ns, rows in _scopes(conn, timeutil.now_iso()):
        if any(r["privacy"] in ("private", "secret") for r in rows):
            rows = [r for r in rows if r["privacy"] not in ("private", "secret")]
        if len(rows) < 4:
            continue
        child = sorted(r["mem_id"] for r in rows)
        cur = conn.execute("SELECT child_ids_json FROM summary WHERE level=? AND scope_id=? AND is_current=1", (level, scope)).fetchone()
        if cur is not None and set(json.loads(cur["child_ids_json"])) == set(child):
            continue                       # nothing changed since the current summary was built
        key = _h(level, scope, *child)
        if seen(conn, "summaries", key):
            continue
        out.append(_make("summaries", rows, f"{level} {scope}", key, ns=ns, conn=conn,
                         extra_lines=[f'Use level "{level}" and scope_id "{scope}".']))
        if len(out) >= cap:
            break
    return out


# ---------------------------------------------------------------------- fidelity (own output format)
def fidelity_schema() -> dict:
    return {"type": "object", "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "verdict": {"enum": ["yes", "partial", "no"]}, "note": {"type": "string"}},
        "required": ["id", "verdict"]}}}, "required": ["results"]}


def plan_fidelity(svc, conn, run_id: str, cap: int) -> list[Unit]:
    since = timeutil.iso(timeutil.now() - __import__("datetime").timedelta(hours=36))
    rows = _eligible_rows(conn, "AND m.created_at > ? ORDER BY m.created_at", (since,))
    day = timeutil.now_iso()[:10]
    pct = svc.cfg.sleep.fidelity_sample_pct
    sample = [r for r in _eligible_rows(conn, "AND m.created_at <= ?", (since,))
              if int(_h(r["mem_id"], day), 16) % 1000 < int(pct * 10)]
    rows = rows + sample
    out: list[Unit] = []
    for i in range(0, len(rows), 10):
        chunk = rows[i:i + 10]
        key = _h(day, *sorted(r["mem_id"] for r in chunk))
        if seen(conn, "fidelity", key):
            continue
        idm = O.IdMap()
        parts = []
        for r in chunk:
            short = idm.add_mem(r["mem_id"])
            ev = [e["event_id"] for e in conn.execute("SELECT event_id FROM provenance WHERE mem_id=? ORDER BY event_id LIMIT 2",
                                                       (r["mem_id"],))]
            quotes = " | ".join((svc.raw_text(e) or "")[:300].replace("\n", " ") for e in ev) or "(no evidence stored)"
            parts.append(f'<item id="{short}">\nSTATEMENT: {r["text"][:300]}\nEVENTS: {quotes}\n</item>')
        sysmsg = (PROMPTS / "fidelity.md").read_text(encoding="utf-8").strip()
        out.append(Unit(job="fidelity", key=key, namespace=chunk[0]["namespace"], privacy=_privacy(chunk),
                        mem_ids=[r["mem_id"] for r in chunk], idm=idm, allowed=("verdict",), schema=fidelity_schema(),
                        messages=[{"role": "system", "content": sysmsg}, {"role": "user", "content": "\n\n".join(parts)}]))
        if len(out) >= cap:
            break
    return out


PLANNERS = {"fidelity": plan_fidelity, "dedupe": plan_dedupe, "conflicts": plan_conflicts,
            "corroborate": plan_corroborate, "reflect": plan_reflect, "summaries": plan_summaries}
