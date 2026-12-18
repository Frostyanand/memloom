"""Embedding pipeline: embeds new memory items, indexes them, then runs the cosine-based gate checks
(plan 12.6 steps 9-10, 13.2, 13.3)."""
from __future__ import annotations

import logging
import re
import sqlite3
import threading

import numpy as np

from memfab import timeutil
from memfab.embed.base import Embedder, doc_text
from memfab.embed.index import SqliteVecIndex, bucket_of
from memfab.store import memory as M

log = logging.getLogger("memfab.embed")
TOMBSTONE_COS = 0.90          # defaults; the embedder may override (Embedder.tomb_cos / dup_cos)
NEARDUP_COS = 0.92
_WORD = re.compile(r"[a-z0-9]+")
_FILL = frozenset("a an the and or of to in on for is it was were are be been with at by from as that this because "
                  "decided use used using project we lets let s go".split())


def _content(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _FILL and len(w) > 1}


def restates(dup: str, canon: str) -> bool:
    """Lexical guard for non-semantic embedders: `dup` adds nothing to `canon` (every content word of the newer text is
    already in the older one) and they are of comparable size (Jaccard >= 0.45). A text that differs in any word of
    its own - another number, tool or name - is a *different* statement (an update!), never a duplicate, and a more
    specific newer text is never swallowed by a vaguer older one."""
    x, y = _content(dup), _content(canon)
    return bool(x) and x <= y and len(x & y) / len(x | y) >= 0.45


class EmbedPipeline:
    def __init__(self, db, embedder: Embedder):
        self.db, self.embedder = db, embedder
        self.index = SqliteVecIndex(embedder.dim)
        self._tomb_vecs: dict[str, np.ndarray] = {}
        self._lock = threading.Lock()
        self.ensure_model()

    # ------------------------------------------------------------------ model switch (plan 13.3 re-embedding)
    def ensure_model(self) -> bool:
        """Create the vector table; if the active model changed, drop it and queue everything for re-embedding."""
        def _w(conn):
            row = conn.execute("SELECT v FROM kv WHERE k='active_embed_model'").fetchone()
            changed = row is None or row["v"] != self.embedder.model_id
            if changed and row is not None:
                self.index.drop(conn)
                conn.execute("DELETE FROM embedding_meta")
                conn.execute("DELETE FROM memory_vec_cold")
            self.index.ensure(conn)
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('active_embed_model', ?)", (self.embedder.model_id,))
            return changed and row is not None
        return self.db.write(_w)

    # ------------------------------------------------------------------ queue
    def pending(self, conn: sqlite3.Connection, limit: int = 64) -> list[sqlite3.Row]:
        return conn.execute("SELECT m.rowid AS rid, m.* FROM memory m LEFT JOIN embedding_meta e ON e.mem_id=m.mem_id "
                            "WHERE e.mem_id IS NULL AND m.status <> 'erased' ORDER BY m.recorded_at LIMIT ?",
                            (limit,)).fetchall()

    def pending_count(self) -> int:
        return self.db.query_one("SELECT COUNT(*) c FROM memory m LEFT JOIN embedding_meta e ON e.mem_id=m.mem_id "
                                 "WHERE e.mem_id IS NULL AND m.status <> 'erased'")["c"]

    def embed_query(self, text: str) -> np.ndarray:
        return self.embedder.embed([text], "query")[0]

    # ------------------------------------------------------------------ main step
    def run_once(self, batch: int = 64) -> dict:
        with self._lock:
            rows = self.pending(self.db.read(), batch)
            if not rows:
                return {"embedded": 0, "tombstoned": 0, "merged": 0}
            texts = [doc_text(r["text"], r["verbatim"], r["cues_json"]) for r in rows]
            vecs = self.embedder.embed(texts, "doc")
            stats = {"embedded": 0, "tombstoned": 0, "merged": 0}

            def _w(conn):
                for r, v in zip(rows, vecs):
                    cur = conn.execute("SELECT status, tier FROM memory WHERE mem_id=?", (r["mem_id"],)).fetchone()
                    if cur is None or cur["status"] == "erased":
                        continue
                    self._store_vec(conn, r, v, cur["tier"])
                    stats["embedded"] += 1
                    if r["extractor"].startswith(("observer", "sleep")) and cur["status"] in ("active", "tentative"):
                        if self._tombstone_check(conn, r, v):
                            stats["tombstoned"] += 1
                        elif self._neardup_check(conn, r, v):
                            stats["merged"] += 1
                return stats

            return self.db.write(_w)

    def drain(self, batch: int = 64, max_rounds: int = 1000) -> dict:
        tot = {"embedded": 0, "tombstoned": 0, "merged": 0}
        for _ in range(max_rounds):
            s = self.run_once(batch)
            if not s["embedded"]:
                break
            for k in tot:
                tot[k] += s[k]
        return tot

    # ------------------------------------------------------------------ storage
    def _store_vec(self, conn, r, v: np.ndarray, tier: str) -> None:
        in_index = 1
        if tier == "cold":
            conn.execute("INSERT OR REPLACE INTO memory_vec_cold(mem_id, dim, vec) VALUES (?,?,?)",
                         (r["mem_id"], self.embedder.dim, np.asarray(v, dtype=np.float32).tobytes()))
            in_index = 0
        else:
            self.index.add(conn, r["rid"], bucket_of(r["namespace"]), v)
        conn.execute("INSERT OR REPLACE INTO embedding_meta(mem_id, model_id, dim, in_index, created_at) "
                     "VALUES (?,?,?,?,?)", (r["mem_id"], self.embedder.model_id, self.embedder.dim, in_index,
                                            timeutil.now_iso()))

    def vector_of(self, conn: sqlite3.Connection, mem_id: str) -> np.ndarray | None:
        row = conn.execute("SELECT rowid AS rid FROM memory WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None:
            return None
        v = conn.execute("SELECT embedding FROM memory_vec WHERE mem_rowid=?", (row["rid"],)).fetchone()
        if v is not None:
            return np.frombuffer(v["embedding"], dtype=np.float32)
        c = conn.execute("SELECT vec FROM memory_vec_cold WHERE mem_id=?", (mem_id,)).fetchone()
        return np.frombuffer(c["vec"], dtype=np.float32) if c else None

    def demote(self, conn, mem_id: str) -> None:
        """hot/warm -> cold: keep the vector in the cold table, drop it from the index."""
        row = conn.execute("SELECT rowid AS rid FROM memory WHERE mem_id=?", (mem_id,)).fetchone()
        v = self.vector_of(conn, mem_id)
        if row is None or v is None:
            return
        conn.execute("INSERT OR REPLACE INTO memory_vec_cold(mem_id, dim, vec) VALUES (?,?,?)",
                     (mem_id, self.embedder.dim, v.tobytes()))
        self.index.remove(conn, row["rid"])
        conn.execute("UPDATE embedding_meta SET in_index=0 WHERE mem_id=?", (mem_id,))

    def promote(self, conn, mem_id: str) -> None:
        """cold -> warm: re-add to the index (instant, no re-embedding)."""
        row = conn.execute("SELECT rowid AS rid, namespace FROM memory WHERE mem_id=?", (mem_id,)).fetchone()
        c = conn.execute("SELECT vec FROM memory_vec_cold WHERE mem_id=?", (mem_id,)).fetchone()
        if row is None or c is None:
            return
        self.index.add(conn, row["rid"], bucket_of(row["namespace"]), np.frombuffer(c["vec"], dtype=np.float32))
        conn.execute("DELETE FROM memory_vec_cold WHERE mem_id=?", (mem_id,))
        conn.execute("UPDATE embedding_meta SET in_index=1 WHERE mem_id=?", (mem_id,))

    def remove(self, conn, mem_id: str) -> None:
        row = conn.execute("SELECT rowid AS rid FROM memory WHERE mem_id=?", (mem_id,)).fetchone()
        if row:
            self.index.remove(conn, row["rid"])
        conn.execute("DELETE FROM memory_vec_cold WHERE mem_id=?", (mem_id,))
        conn.execute("DELETE FROM embedding_meta WHERE mem_id=?", (mem_id,))

    # ------------------------------------------------------------------ gate checks that need vectors
    def _tomb_vec(self, t) -> np.ndarray:
        v = self._tomb_vecs.get(t["tomb_id"])
        if v is None:
            v = self.embedder.embed([t["rejected_text"]], "doc")[0]
            self._tomb_vecs[t["tomb_id"]] = v
        return v

    def _tombstone_check(self, conn, r, v) -> bool:
        for t in conn.execute("SELECT * FROM tombstone WHERE namespace=?", (r["namespace"],)).fetchall():
            if float(np.dot(v, self._tomb_vec(t))) >= self.embedder.tomb_cos and (
                    not self.embedder.lexical_guard or restates(r["text"], t["rejected_text"])
                    or restates(t["rejected_text"], r["text"])):
                M.set_status(conn, r["mem_id"], "tombstoned")
                self.index.remove(conn, r["rid"])
                conn.execute("UPDATE embedding_meta SET in_index=0 WHERE mem_id=?", (r["mem_id"],))
                return True
        return False

    def _neardup_check(self, conn, r, v) -> bool:
        hits = self.index.search(conn, v, 48, [bucket_of(r["namespace"])])   # bucket = namespace root: look wide, filter below
        mine = {x["entity_id"] for x in conn.execute("SELECT entity_id FROM mem_entity WHERE mem_id=?", (r["mem_id"],))}
        for rid, cos in hits:
            if rid == r["rid"] or cos < self.embedder.dup_cos:
                continue
            o = conn.execute("SELECT * FROM memory WHERE rowid=?", (rid,)).fetchone()
            if (o is None or o["namespace"] != r["namespace"] or o["subtype"] != r["subtype"]
                    or o["status"] not in ("active", "tentative")):
                continue
            theirs = {x["entity_id"] for x in conn.execute("SELECT entity_id FROM mem_entity WHERE mem_id=?",
                                                           (o["mem_id"],))}
            if (mine or theirs) and not (mine & theirs) and cos < 0.97:
                continue
            o_is_canon = (o["recorded_at"], o["mem_id"]) <= (r["recorded_at"], r["mem_id"])
            canon, dup = (o, r) if o_is_canon else (r, o)
            if self.embedder.lexical_guard and not restates(dup["text"], canon["text"]):
                continue                                  # sibling fact / update with the same sentence shape
            dup_rowid = r["rid"] if o_is_canon else rid
            evs = [x["event_id"] for x in conn.execute("SELECT event_id FROM provenance WHERE mem_id=?", (dup["mem_id"],))]
            M.reinforce(conn, canon["mem_id"], evs)
            if (canon["extractor"] or "") != (dup["extractor"] or "") and (dup["extractor"] or "").startswith("observer"):
                conn.execute("UPDATE memory SET confidence=MAX(confidence, 0.85) WHERE mem_id=?", (canon["mem_id"],))
            M.supersede(conn, dup["mem_id"], canon["mem_id"])
            self.index.remove(conn, dup_rowid)
            conn.execute("UPDATE embedding_meta SET in_index=0 WHERE mem_id=?", (dup["mem_id"],))
            return True
        return False
