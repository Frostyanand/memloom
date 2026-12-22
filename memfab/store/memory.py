"""Memory item storage primitives (plan 8.2 `memory`, 12.6). All functions take a writer connection."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata

from memfab import ids, textutil, timeutil
from memfab.store import retention, tags as tagstore

TRUST_RANK = {"S0": 0, "S1": 1, "S2": 2, "S3": 3}
ACTIVE_STATUSES = ("active", "tentative")
_QUOTES = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "}


def trust_rank(t: str) -> int:
    return TRUST_RANK.get(t, 3)


def best_trust(ts: list[str]) -> str:
    return min(ts, key=trust_rank) if ts else "S3"


def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    for a, b in _QUOTES.items():
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip().casefold()


def norm_loose(s: str) -> str:
    """Normalization for slot/predicate/object comparison: alphanumerics only."""
    return " ".join(textutil.words(norm_text(s), underscore=False))


def text_hash(s: str) -> str:
    return hashlib.sha256(norm_loose(s).encode("utf-8")).hexdigest()


def ns_root(ns: str) -> str:
    """Entity namespace root (plan 8.2): dev/<project>, ops/<routine>, agent/<module>; else first segment."""
    parts = ns.split("/")
    if parts[0] in ("dev", "ops", "agent") and len(parts) >= 2:
        return "/".join(parts[:2])
    return parts[0]


def norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip().casefold()


# ----------------------------------------------------------------------------- entities
def _entity_candidates(conn, roots: list[str], norm: str, kind: str | None):
    q = ",".join("?" * len(roots))
    rows = conn.execute(f"SELECT entity_id, kind FROM entity WHERE namespace IN ({q}) AND norm_name=? "
                        "AND merged_into IS NULL", (*roots, norm)).fetchall()
    if rows:
        same = [r for r in rows if r["kind"] == kind]
        return (same or rows)[0]["entity_id"]
    row = conn.execute(f"SELECT entity_id FROM entity_alias WHERE namespace IN ({q}) AND norm_alias=?",
                       (*roots, norm)).fetchone()
    if row:
        eid = row["entity_id"]
        ent = conn.execute("SELECT merged_into FROM entity WHERE entity_id=?", (eid,)).fetchone()
        return (ent["merged_into"] or eid) if ent else None
    return None


def resolve_entity(conn: sqlite3.Connection, namespace: str, name: str, kind: str, *, privacy: str = "normal",
                   create: bool = True) -> str | None:
    """Exact name/alias match in the namespace root (people also in `user`), then fuzzy (>=92, same kind), else create."""
    name = (name or "").strip()
    if not name:
        return None
    norm = norm_name(name)
    root = ns_root(namespace)
    roots = [root] + (["user"] if kind == "person" and root != "user" else [])
    hit = _entity_candidates(conn, roots, norm, kind)
    if hit:
        return hit
    try:
        from rapidfuzz import fuzz

        best, best_score = None, 0.0
        for r in conn.execute("SELECT entity_id, norm_name FROM entity WHERE namespace=? AND kind=? AND merged_into IS NULL",
                              (root, kind)):
            sc = fuzz.ratio(norm, r["norm_name"])
            if sc > best_score:
                best, best_score = r["entity_id"], sc
        if best and best_score >= 92:
            conn.execute("INSERT OR IGNORE INTO entity_alias(namespace, norm_alias, entity_id) VALUES (?,?,?)",
                         (root, norm, best))
            row = conn.execute("SELECT aliases_json FROM entity WHERE entity_id=?", (best,)).fetchone()
            al = json.loads(row["aliases_json"] or "[]")
            if name not in al:
                al.append(name)
                conn.execute("UPDATE entity SET aliases_json=?, updated_at=? WHERE entity_id=?",
                             (json.dumps(al), timeutil.now_iso(), best))
            return best
    except ImportError:  # pragma: no cover
        pass
    if not create:
        return None
    eid = ids.new_id("en")
    now = timeutil.now_iso()
    conn.execute("INSERT INTO entity(entity_id, namespace, name, norm_name, kind, privacy, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (eid, root, name[:80], norm, kind, privacy, now, now))
    return eid


# ----------------------------------------------------------------------------- items
def insert_item(conn: sqlite3.Connection, *, namespace: str, type: str, subtype: str, text: str,
                importance: float, trust: str, privacy: str, source_module: str, extractor: str,
                verbatim: str | None = None, subject_entity_id: str | None = None, predicate: str | None = None,
                object_text: str | None = None, slot_key: str | None = None, criticality: float = 0.0,
                emotion_label: str | None = None, valence: float | None = None, arousal: float | None = None,
                sensitivity: str = "normal", closure_status: str | None = None, confidence: float = 0.7,
                valid_from: str | None = None, valid_to: str | None = None, referenced_date: str | None = None,
                status: str = "active", retention_class: str | None = None, tier: str = "hot",
                stream_id: str | None = None, task_id: str | None = None, routine_id: str | None = None,
                project_id: str | None = None, bridged_from: str | None = None, cues: list[str] | None = None,
                run_id: str | None = None, evidence: list[str] | None = None,
                entities: list[tuple[str, str]] | None = None, tag_names: list[str] | None = None,
                recorded_at: str | None = None, mem_id: str | None = None, pinned: bool = False) -> str:
    now = timeutil.now_iso()
    mem_id = mem_id or ids.new_id("mem")
    cls = retention_class or retention.classify(subtype, importance=importance, arousal=arousal,
                                                sensitivity=sensitivity, namespace=namespace,
                                                closure_status=closure_status, pinned=pinned)
    if pinned:
        tier = "pinned"
    conn.execute(
        "INSERT INTO memory(mem_id, namespace, type, subtype, text, verbatim, subject_entity_id, predicate, "
        "object_text, slot_key, importance, criticality, emotion_label, valence, arousal, sensitivity, "
        "closure_status, confidence, trust, privacy, valid_from, valid_to, referenced_date, recorded_at, status, "
        "retention_class, tier, stream_id, task_id, routine_id, project_id, source_module, bridged_from, extractor, "
        "evidence_count, text_hash, cues_json, run_id, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mem_id, namespace, type, subtype, text, verbatim, subject_entity_id, predicate, object_text, slot_key,
         importance, criticality, emotion_label, valence, arousal, sensitivity, closure_status, confidence, trust,
         privacy, valid_from, valid_to, referenced_date, recorded_at or now, status, cls, tier, stream_id, task_id,
         routine_id, project_id, source_module, bridged_from, extractor, max(1, len(evidence or [])), text_hash(text),
         json.dumps(cues or []) if cues else None, run_id, now, now))
    for ev in evidence or []:
        conn.execute("INSERT OR IGNORE INTO provenance(mem_id, event_id) VALUES (?,?)", (mem_id, ev))
    for eid, role in entities or []:
        conn.execute("INSERT OR IGNORE INTO mem_entity(mem_id, entity_id, role) VALUES (?,?,?)", (mem_id, eid, role))
    if tag_names:
        tagstore.attach(conn, mem_id, tag_names)
    conn.execute("INSERT INTO memory_fts(mem_id, namespace, text, verbatim, cues) VALUES (?,?,?,?,?)",
                 (mem_id, namespace, text, verbatim or "", " ".join(cues or [])))
    return mem_id


def reinforce(conn: sqlite3.Connection, mem_id: str, event_ids: list[str]) -> None:
    n_new = 0
    for ev in event_ids:
        n_new += conn.execute("INSERT OR IGNORE INTO provenance(mem_id, event_id) VALUES (?,?)", (mem_id, ev)).rowcount
    conn.execute("UPDATE memory SET evidence_count=evidence_count+?, updated_at=? WHERE mem_id=?",
                 (max(1, n_new), timeutil.now_iso(), mem_id))


def set_status(conn: sqlite3.Connection, mem_id: str, status: str, *, superseded_by: str | None = None,
               valid_to: str | None = None) -> None:
    now = timeutil.now_iso()
    if superseded_by:
        conn.execute("UPDATE memory SET status=?, superseded_by=?, valid_to=COALESCE(?, valid_to, ?), updated_at=? "
                     "WHERE mem_id=?", (status, superseded_by, valid_to, now, now, mem_id))
    else:
        conn.execute("UPDATE memory SET status=?, updated_at=? WHERE mem_id=?", (status, now, mem_id))


def supersede(conn: sqlite3.Connection, old_id: str, new_id: str, valid_to: str | None = None) -> None:
    set_status(conn, old_id, "superseded", superseded_by=new_id, valid_to=valid_to)


def get(conn: sqlite3.Connection, mem_id: str):
    return conn.execute("SELECT * FROM memory WHERE mem_id=?", (mem_id,)).fetchone()


def resolve_id(conn: sqlite3.Connection, ident: str) -> list[sqlite3.Row]:
    """Accepts a full mem_id, `m:<suffix>`, or a bare suffix of >= 4 chars. Returns all matches."""
    ident = ident[2:] if ident.startswith("m:") else ident
    if ident.startswith("mem_"):
        row = get(conn, ident)
        return [row] if row else []
    if len(ident) < 4:
        return []
    return conn.execute("SELECT * FROM memory WHERE mem_id LIKE ?", (f"mem_%{ident}",)).fetchall()


def chain(conn: sqlite3.Connection, mem_id: str, limit: int = 20) -> list[sqlite3.Row]:
    """Supersession chain around an item, oldest first (versions view)."""
    cur = get(conn, mem_id)
    if cur is None:
        return []
    back = []
    seen = {mem_id}
    x = cur
    while len(back) < limit:
        prev = conn.execute("SELECT * FROM memory WHERE superseded_by=? ORDER BY recorded_at DESC LIMIT 1",
                            (x["mem_id"],)).fetchone()
        if prev is None or prev["mem_id"] in seen:
            break
        back.append(prev)
        seen.add(prev["mem_id"])
        x = prev
    fwd = []
    x = cur
    while x["superseded_by"] and len(fwd) < limit:
        nxt = get(conn, x["superseded_by"])
        if nxt is None or nxt["mem_id"] in seen:
            break
        fwd.append(nxt)
        seen.add(nxt["mem_id"])
        x = nxt
    return list(reversed(back)) + [cur] + fwd


def make_slot_key(namespace: str, subject_entity_id: str | None, predicate: str | None) -> str | None:
    if not subject_entity_id or not predicate or not norm_loose(predicate):
        return None
    return f"{namespace}|{subject_entity_id}|{norm_loose(predicate)}"


def add_review(conn: sqlite3.Connection, kind: str, ref_ids: list[str], summary: str, run_id: str | None = None) -> str:
    rid = ids.new_id("rvi")
    conn.execute("INSERT INTO review_item(review_id, kind, ref_ids_json, summary, status, run_id, created_at) "
                 "VALUES (?,?,?,?, 'open', ?,?)", (rid, kind, json.dumps(ref_ids), summary[:500], run_id,
                                                    timeutil.now_iso()))
    return rid


def item_dict(row, *, entities: list[str] | None = None) -> dict:
    d = {"mem_id": row["mem_id"], "namespace": row["namespace"], "type": row["type"], "subtype": row["subtype"],
         "text": row["text"], "verbatim": row["verbatim"], "date": (row["valid_from"] or row["recorded_at"])[:10],
         "importance": row["importance"], "trust": row["trust"], "status": row["status"], "tier": row["tier"],
         "retention_class": row["retention_class"], "recorded_at": row["recorded_at"],
         "superseded_by": row["superseded_by"], "confidence": row["confidence"], "closure_status": row["closure_status"],
         "evidence_count": row["evidence_count"], "stream_id": row["stream_id"], "task_id": row["task_id"]}
    if entities is not None:
        d["entities"] = entities
    return d
