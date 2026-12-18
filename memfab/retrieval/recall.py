"""Recall v0: raw FTS channel over readable streams (plan 24 task 1.9) + id resolution for expand."""
from __future__ import annotations

import re
import sqlite3

from memfab.errors import ApiError, not_found
from memfab.retrieval.pack import Section, assemble

_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "it", "was", "were", "what", "did",
         "do", "does", "we", "i", "you", "about", "that", "this", "with", "how", "why", "when", "where", "which",
         "are", "be", "been", "my", "me", "our", "so", "at", "by", "from", "as", "have", "has", "had"}


def fts_query(text: str) -> str:
    toks = [t for t in re.findall(r"\w+", text.lower()) if len(t) > 1 and t not in _STOP]
    seen, out = set(), []
    for t in toks:
        if t not in seen:
            seen.add(t)
            out.append(f'"{t}"')
    return " OR ".join(out[:24])


def _ns_clause(namespaces: list[str]) -> tuple[str, list[str]]:
    exact = [n for n in namespaces if not n.endswith("*")]
    pref = [n[:-1] for n in namespaces if n.endswith("*")]
    parts, params = [], []
    if exact:
        parts.append("s.namespace IN (%s)" % ",".join("?" * len(exact)))
        params += exact
    for p in pref:
        parts.append("s.namespace LIKE ? ESCAPE '\\'")
        params.append(p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    return ("(" + " OR ".join(parts) + ")") if parts else "0", params


def raw_search(conn: sqlite3.Connection, query: str, scopes: list[str], *, limit: int = 20) -> list[dict]:
    q = fts_query(query)
    if not q or not scopes:
        return []
    clause, params = _ns_clause(_expand_scopes(scopes))
    sql = ("SELECT e.event_id, e.stream_id, e.ts, e.role, e.trust, e.filtered_text, s.namespace, s.task_id, "
           "bm25(event_fts) AS rank FROM event_fts f JOIN event_index e ON e.event_id=f.event_id "
           "JOIN stream s ON s.stream_id=e.stream_id "
           f"WHERE event_fts MATCH ? AND {clause} AND s.privacy <> 'private' ORDER BY rank LIMIT ?")
    rows = conn.execute(sql, (q, *params, limit)).fetchall()
    return [dict(r) for r in rows]


def _expand_scopes(scopes: list[str]) -> list[str]:
    out = []
    for s in scopes:
        if s == "*":
            out.append("*")
        elif s.endswith("/*"):
            out += [s[:-2], s[:-1] + "*"]
        else:
            out.append(s)
    return out


def recall_v0(conn, query: str, scopes: list[str], budget: int, margin: float) -> dict:
    hits = raw_search(conn, query, scopes)
    lines = [f"- [{h['ts'][:10]}] {h['role']}: {' '.join(h['filtered_text'].split())[:240]} (ev:{h['event_id'][-8:]})"
             for h in hits]
    text, info = assemble([Section("raw", lines, priority=1, header="[ANSWER-RELEVANT MEMORIES]")], budget, margin)
    return {"packet_text": text, "items": [{"mem_id": h["event_id"], "text": h["filtered_text"][:400],
                                            "date": h["ts"][:10], "type": "event", "subtype": h["role"],
                                            "namespace": h["namespace"], "score": -h["rank"]} for h in hits],
            "info": info}


def resolve_event(conn, ident: str, readable) -> sqlite3.Row:
    ident = ident[3:] if ident.startswith("ev:") else ident
    if ident.startswith("ev_"):
        rows = conn.execute("SELECT e.*, s.namespace, s.raw_path FROM event_index e JOIN stream s USING(stream_id) "
                            "WHERE e.event_id=?", (ident,)).fetchall()
    else:
        rows = conn.execute("SELECT e.*, s.namespace, s.raw_path FROM event_index e JOIN stream s USING(stream_id) "
                            "WHERE e.event_id LIKE ?", (f"%{ident}",)).fetchall()
    rows = [r for r in rows if readable(r["namespace"])]
    if not rows:
        raise not_found("event", id=ident)
    if len(rows) > 1:
        raise ApiError("ambiguous_id", "short id matches several items", 409,
                       {"candidates": [r["event_id"] for r in rows[:5]]})
    return rows[0]
