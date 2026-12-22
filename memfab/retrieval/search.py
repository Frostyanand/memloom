"""Hybrid retrieval over memory items (plan 14.3 - 14.5): channels C1-C5, RRF fusion, salience, rerank, floor,
diversity, packing. The read path never writes synchronously: usage is logged through `Database.fire`."""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from datetime import timedelta

import numpy as np

from memfab import textutil, timeutil
from memfab.auth import pattern_matches
from memfab.embed.base import stem
from memfab.embed.index import bucket_of
from memfab.retrieval import understand as U
from memfab.retrieval.pack import Section, assemble, interleave
from memfab.store import retention
from memfab.store.memory import item_dict

CHANNEL_W = {"C1": 1.0, "C2": 1.0, "C3": 0.8, "C3h": 0.4, "C4": 0.6, "C5": 0.7, "C6": 0.7, "C7": 0.5}   # C6/C7: emotion cues (buddy)
_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "it", "was", "were", "what", "did", "do",
         "does", "we", "i", "you", "about", "that", "this", "with", "how", "why", "when", "where", "which", "are", "be",
         "been", "my", "me", "our", "so", "at", "by", "from", "as", "have", "has", "had", "s", "t", "us", "who", "whom",
         "can", "could", "would", "should", "will", "there", "their", "they", "them", "your", "his", "her", "its",
         "any", "tell", "know", "remember", "again", "still", "ever", "get", "got",
         # conversational verbs that carry no topic ("which tool did we pick/decide/use for X?")
         "choose", "chose", "chosen", "pick", "picked", "decide", "decided", "decision", "use", "used", "using", "go",
         "going", "want", "wanted", "say", "said", "now", "currently", "current", "before", "earlier", "one", "thing",
         "things", "think", "thought", "settle", "settled", "agree", "agreed", "went",
         # question padding that never appears in the stored statement ("how much RAM does production have?")
         "much", "many", "often", "anything", "something", "everything", "please", "just", "really",
         # question and function words of Hindi (Devanagari and romanised): they never carry the topic
         "क्या", "कहाँ", "कहां", "कैसे", "कब", "कौन", "क्यों", "कितना", "कितने", "है", "हैं", "था", "थी", "थे", "में", "को", "का", "की", "के",
         "से", "पर", "और", "भी", "ही", "ने", "यह", "वह", "कि", "तो", "kya", "kahan", "kaise", "kab", "kaun", "kyun", "kitna", "hai", "hain",
         "tha", "thi", "mein", "ko", "ka", "ki", "ke", "se", "par", "aur", "bhi", "ne", "yeh", "woh", "toh",
         # generic asks ("anything noteworthy about X?", "latest status of Y")
         "anything", "something", "everything", "noteworthy", "notable", "interesting", "important", "else", "more",
         "info", "information", "details", "detail", "stuff", "happened", "news", "update", "updates", "status",
         "summary", "summarize", "overview", "latest", "recent", "recently", "new",
         # history cues ("what did it use originally / previously?") select superseded values, they are not topics
         "originally", "previously", "formerly", "initially", "prior", "past", "history", "historical", "old", "older",
         "ago", "back"}
_TOK = re.compile(r"[A-Za-z0-9_]+")
TYPE_HEADERS = {"fact": "[FACTS & DECISIONS]", "event": "[EVENTS & ATTEMPTS]", "procedure": "[PROCEDURES & LESSONS]",
                "plan": "[PLANS & COMMITMENTS]", "personal": "[PERSONAL]", "raw": "[RECENT, NOT YET DIGESTED]"}
USER_RULES = frozenset({"preference", "constraint", "user_priority", "correction", "boundary"})   # apply to any subject
STATUS_MUL = {"active": 1.0, "tentative": 0.7, "superseded": 0.5}


def ns_where(col: str, scopes: list[str]) -> tuple[str, list]:
    """SQL fragment restricting `col` (a namespace column) to the given scope patterns."""
    parts: list[str] = []
    params: list = []
    for s in scopes:
        if s.endswith("!share"):
            continue
        if s == "*":
            return "1=1", []
        if s.endswith("/*"):
            base = s[:-2]
            parts.append(f"({col}=? OR {col} LIKE ? ESCAPE '\\')")
            params += [base, _esc(base) + "/%"]
        elif s.endswith("*"):
            parts.append(f"{col} LIKE ? ESCAPE '\\'")
            params.append(_esc(s[:-1]) + "%")
        else:
            parts.append(f"{col}=?")
            params.append(s)
    return ("(" + " OR ".join(parts) + ")") if parts else "0", params


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def scope_buckets(scopes: list[str]) -> list[str]:
    out = []
    for s in scopes:
        if s.endswith("!share"):
            continue
        if s == "*":
            return ["dev", "ops", "agent", "master", "user", "life"]
        out.append(bucket_of(s.rstrip("*").rstrip("/")))
    return list(dict.fromkeys(out))


def content_tokens(text: str) -> list[str]:
    return [t for t in textutil.words(text) if len(t) > 1 and t not in _STOP]


class DfCache:
    """Cached document frequencies for coverage weighting (idf). Capped scans keep this ~1 ms per new token."""

    def __init__(self, ttl: float = 120.0):
        self.ttl, self._df, self._n, self._stamp = ttl, {}, (0, 0.0), 0.0

    def _fresh(self) -> None:
        if time.monotonic() - self._stamp > self.ttl:
            self._df.clear()
            self._stamp = time.monotonic()
            self._n = (0, 0.0)

    def n(self, conn) -> int:
        self._fresh()
        if self._n[1] == 0.0:
            self._n = (conn.execute("SELECT COUNT(*) c FROM memory").fetchone()["c"], 1.0)
        return self._n[0]

    def idf(self, conn, tok: str) -> float:
        self._fresh()
        df = self._df.get(tok)
        if df is None:
            try:
                df = conn.execute("SELECT COUNT(*) c FROM (SELECT 1 FROM memory_fts WHERE memory_fts MATCH ? LIMIT 2000)",
                                  (f'"{tok}"',)).fetchone()["c"]
            except Exception:
                df = 0
            self._df[tok] = df
        w = math.log((self.n(conn) + 2) / (df + 0.5))
        return w * 1.5 if df == 0 else w          # a word stored nowhere is the strongest "not known" signal


@dataclass
class Candidate:
    row: dict
    ranks: dict[str, int] = field(default_factory=dict)
    cos: float = 0.0
    raw: bool = False

    @property
    def key(self) -> str:
        return self.row["mem_id"]


class Retriever:
    def __init__(self, svc):
        self.svc = svc
        self.gaz = U.Gazetteer()
        self.df = DfCache()
        self.reranker = None          # optional ONNX cross-encoder (embed/rerank.py); used only when a call asks for rerank=true
        self._emotion = None

    # ------------------------------------------------------------------ helpers
    @property
    def cfg(self):
        return self.svc.cfg

    def emotion(self):
        if self._emotion is None:
            from memfab.embed.emotion import EmotionPrototypes

            self._emotion = EmotionPrototypes(self.svc.embedder)
        return self._emotion

    def _filters(self, scopes, *, statuses, types, subtypes, include_cold, alias="m") -> tuple[str, list]:
        where, params = ns_where(f"{alias}.namespace", scopes)
        clauses = [where, f"{alias}.status IN (%s)" % ",".join("?" * len(statuses))]
        if not self.svc.vault_mode:                       # private items exist only in the vault; everywhere else they are invisible
            clauses.insert(1, f"{alias}.privacy <> 'private'")
        params += list(statuses)
        if types:
            clauses.append(f"{alias}.type IN (%s)" % ",".join("?" * len(types)))
            params += list(types)
        if subtypes:
            clauses.append(f"{alias}.subtype IN (%s)" % ",".join("?" * len(subtypes)))
            params += list(subtypes)
        if not include_cold:
            clauses.append(f"{alias}.tier <> 'cold'")
        return " AND ".join(clauses), params

    # ------------------------------------------------------------------ channels
    def _c1_fts(self, conn, q: str, scopes, flt, k: int, skip: frozenset = frozenset(), min_cov: float = 0.5) -> list[dict]:
        toks = list(dict.fromkeys(content_tokens(q)))
        if not toks:
            return []
        where, params = flt
        sql = ("SELECT m.*, bm25(memory_fts) AS rk FROM memory_fts JOIN memory m ON m.mem_id=memory_fts.mem_id "
               f"WHERE memory_fts MATCH ? AND {where} ORDER BY rk LIMIT ?")
        # entity names are matched by the entity channel; counting them here would let "Cinder" alone cover half the query
        scored = [t for t in toks if t not in skip] or toks
        weights = {stem(t): self.df.idf(conn, t) for t in scored}
        total = sum(weights.values()) or 1.0

        def covered(rows) -> list[dict]:
            # idf-weighted coverage: unseen/rare query words that the item lacks mean 'not stored' (abstention)
            out = []
            for r in rows:
                have = {stem(t) for t in content_tokens(r["text"] + " " + (r["verbatim"] or "") + " " + (r["cues_json"] or ""))}
                cov = sum(w for s_, w in weights.items() if s_ in have) / total
                if cov >= min_cov:
                    d = dict(r)
                    d["_cov"] = cov
                    out.append(d)
            return out

        # most informative words first. Stage 1 intersects the three rarest (index-only, ~2 ms at 100K items);
        # stage 2 (OR over the rarest eight) only runs when that finds too little, e.g. partial matches or abstentions.
        ranked = sorted(toks, key=lambda t: -self.df.idf(conn, t))
        out: list[dict] = []
        if len(ranked) >= 3:
            m_and = " AND ".join(f'"{t}"' for t in ranked[:3])
            out = covered(conn.execute(sql, (m_and, *params, k * 2)).fetchall())
        if len(out) < 3:
            m_or = " OR ".join(f'"{t}"' for t in ranked[:8])
            seen = {r["mem_id"] for r in out}
            out += [d for d in covered(conn.execute(sql, (m_or, *params, k * 2)).fetchall()) if d["mem_id"] not in seen]
        return out[:k]

    def _c2_vec(self, conn, qvec, scopes, flt, k: int, floor: float | None = None) -> list[tuple[dict, float]]:
        emb = self.svc.embedder
        hits = self.svc.embed.index.search(conn, qvec, k * 4, scope_buckets(scopes))
        hits = [(rid, c) for rid, c in hits if c >= (emb.min_cos if floor is None else floor)]
        if not hits:
            return []
        where, params = flt
        q = ",".join("?" * len(hits))
        rows = {r["rowid"]: r for r in conn.execute(f"SELECT m.rowid AS rowid, m.* FROM memory m WHERE m.rowid IN ({q}) "
                                                    f"AND {where}", (*[h[0] for h in hits], *params))}
        return [(dict(rows[rid]), c) for rid, c in hits if rid in rows][:k]

    def _entity_supported(self, conn, rows: list[dict], query: str, entity_names: list[str]) -> list[dict]:
        return self._supported(conn, rows, query, entity_names)

    def _supported(self, conn, rows: list[dict], query: str, skip_names: list[str]) -> list[dict]:
        """Entity links alone must not answer a question that asks for something more specific ("what did we use for
        the text tokenizer in Cinder?" must not return every Cinder fact): when the query has content words beyond
        the entity names, the candidate has to cover >= 1/3 of their idf weight (unseen words weigh the most)."""
        skip = {t for n in skip_names for t in content_tokens(n)}
        toks = [t for t in dict.fromkeys(content_tokens(query)) if t not in skip]
        if not toks or not rows:
            return rows
        weights = {stem(t): self.df.idf(conn, t) for t in toks}
        total = sum(weights.values()) or 1.0
        out = []
        for r in rows:
            have = {stem(t) for t in content_tokens(r["text"] + " " + (r["verbatim"] or "") + " " + (r.get("cues_json") or ""))}
            if sum(w for s_, w in weights.items() if s_ in have) / total >= 0.34:
                out.append(r)
        return out

    def _c_emotion(self, conn, flt, label, subtype, k: int, *, valence: float | None = None, qvec=None) -> list[dict]:
        """Items that carry the same feeling or at least the same kind of feeling (support experiences when asked), then ordered by
        how close they are to the message. The label of a situational message is often a near miss (loneliness for sadness), so
        the pool is the same polarity, not only the same label; the order comes from the vectors."""
        where, params = flt
        extra, ep = "", []
        if label and valence is not None and abs(valence) >= 0.3:
            extra = " AND (m.emotion_label=? OR (m.valence IS NOT NULL AND m.valence*?>=0.3 AND COALESCE(m.arousal,0)>=0.3))"
            ep = [label, 1.0 if valence > 0 else -1.0]
        elif label:
            extra, ep = " AND m.emotion_label=?", [label]
        rows = [dict(r) for r in conn.execute(
            f"SELECT m.* FROM memory m WHERE {where}{extra} AND m.type='personal' "
            "ORDER BY (m.importance * (0.5 + COALESCE(m.arousal, 0))) DESC, m.recorded_at DESC LIMIT ?",
            (*params, *ep, max(k, 120))).fetchall()]
        if qvec is not None and rows and valence is not None:
            def key(r):
                v = self.svc.embed.vector_of(conn, r["mem_id"])
                c = float(np.dot(qvec, v)) if v is not None and v.shape == qvec.shape else 0.0
                return -(c + (0.15 if r.get("emotion_label") == label else 0.0))
            rows.sort(key=key)
        return rows[:k]

    def _c3_entities(self, conn, entity_ids: list[str], flt, k: int, hop: bool) -> list[dict]:
        if not entity_ids:
            return []
        where, params = flt
        ids_ = entity_ids
        if hop:
            q = ",".join("?" * len(entity_ids))
            nb = conn.execute(f"SELECT src_entity_id s, dst_entity_id d FROM edge WHERE invalidated_at IS NULL AND "
                              f"(src_entity_id IN ({q}) OR dst_entity_id IN ({q}))", (*entity_ids, *entity_ids)).fetchall()
            ids_ = list({x for r in nb for x in (r["s"], r["d"])} - set(entity_ids))
            if not ids_:
                return []
        q = ",".join("?" * len(ids_))
        rows = conn.execute(f"SELECT DISTINCT m.* FROM mem_entity me JOIN memory m ON m.mem_id=me.mem_id "
                            f"WHERE me.entity_id IN ({q}) AND {where} ORDER BY m.importance DESC, m.recorded_at DESC "
                            "LIMIT ?", (*ids_, *params, k)).fetchall()
        return [dict(r) for r in rows]

    def _c4_time(self, conn, rng, flt, k: int) -> list[dict]:
        if rng is None or (rng.start is None and rng.end is None):
            return []
        where, params = flt
        lo = rng.start.isoformat() if rng.start else "0000-00-00"
        hi = rng.end.isoformat() if rng.end else "9999-12-31"
        rows = conn.execute(
            f"SELECT m.* FROM memory m WHERE {where} AND substr(COALESCE(m.referenced_date, m.valid_from, m.recorded_at),1,10) "
            "BETWEEN ? AND ? ORDER BY m.importance DESC, m.recorded_at DESC LIMIT ?", (*params, lo, hi, k)).fetchall()
        return [dict(r) for r in rows]

    def _c5_raw(self, conn, q: str, scopes, k: int, now) -> list[dict]:
        toks = list(dict.fromkeys(content_tokens(q)))
        if not toks:
            return []
        where, params = ns_where("s.namespace", scopes)
        cutoff = timeutil.iso(now - timedelta(hours=24))
        priv = "" if self.svc.vault_mode else "AND s.privacy<>'private'"
        match = " OR ".join(f'"{t}"' for t in toks[:24])
        rows = conn.execute(
            "SELECT e.event_id, e.ts, e.role, e.trust, e.filtered_text, s.namespace, s.task_id, s.stream_id "
            "FROM event_fts f JOIN event_index e ON e.event_id=f.event_id JOIN stream s ON s.stream_id=e.stream_id "
            f"WHERE event_fts MATCH ? AND {where} {priv} AND e.seq>s.observed_seq "
            "AND (s.status='open' OR e.ts>=?) ORDER BY bm25(event_fts) LIMIT ?", (match, *params, cutoff, k)).fetchall()
        weights = {stem(t): self.df.idf(conn, t) for t in toks}
        total = sum(weights.values()) or 1.0
        out = []
        for r in rows:
            have = {stem(t) for t in content_tokens(r["filtered_text"])}
            if sum(w for s_, w in weights.items() if s_ in have) / total >= 0.5:
                out.append({"mem_id": "ev:" + r["event_id"], "namespace": r["namespace"], "type": "event",
                            "subtype": r["role"], "text": " ".join(r["filtered_text"].split())[:300], "verbatim": None,
                            "importance": 0.5, "criticality": 0.0, "status": "active", "trust": r["trust"],
                            "retention_class": "operational", "tier": "hot", "recorded_at": r["ts"], "last_used_at": None,
                            "use_count": 0, "arousal": None, "task_id": r["task_id"], "stream_id": r["stream_id"],
                            "valid_from": None, "referenced_date": None, "superseded_by": None, "confidence": 0.6,
                            "closure_status": None, "evidence_count": 1, "_raw": True})
        return out

    # ------------------------------------------------------------------ main search
    def search(self, *, query: str, scopes: list[str], intent: str = "recall", budget: int | None = None,
               types: list[str] | None = None, subtypes: list[str] | None = None, time_range: dict | None = None,
               include_cold: bool = False, historical: bool | None = None, client_id: str = "?",
               rerank: bool | None = None, extra_filter_task: str | None = None, log_access: bool = True,
               buddy: bool = False, qvec=None, extra_cues: bool = False) -> dict:
        t0 = time.perf_counter()
        cfg, svc = self.cfg, self.svc
        conn = svc.db.read()
        now = timeutil.now()
        scopes = [s for s in scopes if not s.endswith("!share")]
        personal = any(pattern_matches(p, "life") or p.startswith(("life", "buddy")) or p == "*" for p in scopes)
        if qvec is None and (buddy or (personal and svc.embedder.semantic)):
            qvec = svc.embed.embed_query(query)                    # one embedding serves emotion cues and the vector channel
        u = U.understand(conn, query, scopes, gaz=self.gaz, now=now, tz=cfg.time.timezone, personal=personal,
                         embedder=svc.embedder if personal else None, emotion=self.emotion() if personal else None,
                         buddy=buddy, qvec=qvec)
        if time_range:
            from datetime import date as _d
            f, t_ = time_range.get("from"), time_range.get("to")
            u.time_range = timeutil.RelRange(_d.fromisoformat(f[:10]) if f else None, _d.fromisoformat(t_[:10]) if t_ else None,
                                             "explicit")
        hist = u.historical if historical is None else bool(historical)
        t_under = time.perf_counter()
        statuses = ["active", "tentative"] + (["superseded"] if hist else [])
        cold_ok = include_cold or bool(u.time_range)
        flt = self._filters(scopes, statuses=statuses, types=types, subtypes=subtypes, include_cold=cold_ok)
        flt_cold = self._filters(scopes, statuses=statuses, types=types, subtypes=subtypes, include_cold=True)
        k = cfg.retrieval.channel_top_k

        cands: dict[str, Candidate] = {}
        active: set[str] = set()

        def add(ch: str, rows: list, cos: list[float] | None = None):
            if not rows:
                return
            active.add(ch)
            for rank, r in enumerate(rows, 1):
                key = r["mem_id"]
                c = cands.get(key)
                if c is None:
                    c = cands[key] = Candidate(row=r, raw=bool(r.get("_raw")))
                if ch not in c.ranks:
                    c.ranks[ch] = rank
                if cos is not None:
                    c.cos = max(c.cos, cos[rank - 1])

        eskip = frozenset(t for _, n in u.entities for t in content_tokens(n))
        c1 = self._c1_fts(conn, query, scopes, flt, k, eskip, min_cov=0.3 if buddy else 0.5)   # chat is padded with filler words
        add("C1", c1)
        try:
            # A semantic embedder always adds the vector channel (paraphrase). The hash fallback only adds fuzzy typo
            # tolerance, so it is skipped when lexical search already found enough, and on big corpora (a 100K-item scan costs
            # 50-190 ms).
            if svc.embedder.semantic or (len(c1) < 3 and self.df.n(conn) <= 30000):
                if qvec is None:
                    qvec = svc.embed.embed_query(query)
                # chat paraphrases ("whose wedding is coming up" -> "the cousin is getting married") sit near 0.45; the tact gate
                # keeps a weak match from being mentioned, so the buddy may look wider than the precise dev-side floor
                vh = self._c2_vec(conn, qvec, scopes, flt, k, floor=max(0.35, svc.embedder.min_cos - 0.22) if buddy and svc.embedder.semantic else None)
                add("C2", [r for r, _ in vh], [c for _, c in vh])
        except Exception:                                   # no vectors yet / index missing: other channels still work
            pass
        eids = [e for e, _ in u.entities]
        enames = [n for _, n in u.entities]
        if eids:
            sup = (lambda rows: rows) if buddy else (lambda rows: self._entity_supported(conn, rows, query, enames))
            add("C3", sup(self._c3_entities(conn, eids, flt_cold, k, hop=False)))       # a person's name is a topic by itself in chat
            add("C3h", sup(self._c3_entities(conn, eids, flt_cold, k, hop=True)))
            for fct in u.facets:
                if fct.name == "F5":
                    rows = [r for r in self._c3_entities(conn, eids, flt_cold, k, hop=False)
                            if r.get("closure_status") in ("open", "ongoing")]
                    add("C3", rows)
        if u.time_range:
            # a time window alone is not an answer to a topical question ("... yesterday"): the topic words must be covered
            add("C4", self._supported(conn, self._c4_time(conn, u.time_range, flt_cold, k), query,
                                      enames + [u.time_range.phrase or ""]))
        add("C5", self._c5_raw(conn, query, scopes, 20, now))
        if buddy and u.emotion and u.emotion["label"] != "neutral":     # implicit emotional cue: no names, only a feeling
            add("C6", self._c_emotion(conn, flt, u.emotion["label"], None, k, valence=u.emotion["valence"], qvec=qvec))
            if u.emotion["valence"] < -0.2:
                add("C7", self._c_emotion(conn, self._filters(scopes, statuses=statuses, types=None,
                                                              subtypes=("support_experience",), include_cold=True),
                                          None, "support_experience", k))
        t_chan = time.perf_counter()

        # ---- fusion
        kk = cfg.retrieval.rrf_k
        # the feeling channels are hints: counting them in the denominator would lower every lexical or entity hit
        core_ch = [c for c in active if c not in ("C6", "C7")]
        denom = sum(CHANNEL_W[c] for c in (core_ch or active)) / (kk + 1) or 1.0
        items = []
        tasks_closed: dict[str, bool] = {}
        for c in cands.values():
            r = c.row
            rrf = sum(CHANNEL_W[ch] / (kk + rk) for ch, rk in c.ranks.items())
            rrf_norm = min(1.0, rrf / denom)
            if c.raw:
                age, cls, popen = 0.0, "operational", True
            else:
                age = retention.age_days(r["recorded_at"], r.get("last_used_at"), now)
                cls = r["retention_class"]
                tid = r.get("task_id")
                popen = True
                if tid:
                    if tid not in tasks_closed:
                        t = conn.execute("SELECT status, closed_at FROM task WHERE task_id=?", (tid,)).fetchone()
                        tasks_closed[tid] = bool(t and t["status"] in ("done", "abandoned") and t["closed_at"]
                                                 and timeutil.parse_iso(t["closed_at"]) < now - timedelta(days=30))
                    popen = not tasks_closed[tid]
            decay = retention.decay(age, cls, cfg, project_open=popen)
            reinforce = min(1.5, retention.reinforce_factor(r.get("use_count") or 0))
            emo = 1.0 + 0.5 * (r.get("arousal") or 0.0) if personal else 1.0
            smul = STATUS_MUL.get(r["status"], 0.0)
            if hist and r["status"] == "superseded":
                smul = 0.9                              # the user asked what it used to be
            if (enames and not c.raw and not (set(c.ranks) & {"C3", "C3h"}) and not self._mentions(r, enames)
                    and r["subtype"] not in USER_RULES and not r["namespace"].startswith("user/")):
                smul *= 0.35                            # names an entity this item is not about: demoted below the floor
            pinned = r.get("tier") == "pinned"
            sal = rrf_norm * (0.5 + r["importance"]) * decay * reinforce * emo * smul
            c.row["_sal"] = 10.0 if pinned else min(1.0, sal / 1.5)
            c.row["_rrf"] = rrf_norm
            items.append(c)
        solo = getattr(svc.embedder, "solo_cos", 0.0)
        if solo:                                        # vector-only evidence must be strong for non-semantic embedders
            items = [c for c in items if set(c.ranks) != {"C2"} or c.cos >= solo or c.row.get("tier") == "pinned"]
        if time_range and u.time_range:                 # an explicit window restricts results; parsed phrases only boost
            lo = u.time_range.start.isoformat() if u.time_range.start else "0000-00-00"
            hi = u.time_range.end.isoformat() if u.time_range.end else "9999-12-31"
            items = [c for c in items if c.raw or lo <= (c.row.get("referenced_date") or c.row.get("valid_from")
                                                        or c.row["recorded_at"])[:10] <= hi]
        items.sort(key=lambda c: -c.row["_sal"])
        items = items[: cfg.retrieval.fused_top_k]

        # ---- rerank (optional)
        do_rerank = cfg.retrieval.rerank_default if rerank is None else rerank
        if do_rerank and self.reranker is not None and items:
            top = items[: cfg.retrieval.rerank_top_k]
            scores = self.reranker.score(query, [c.row["text"] for c in top])
            lo, hi = min(scores), max(scores)
            for c, s in zip(top, scores):
                rn = (s - lo) / (hi - lo) if hi > lo else 0.5
                c.row["_final"] = 0.6 * rn + 0.4 * c.row["_sal"]
            for c in items[cfg.retrieval.rerank_top_k:]:
                c.row["_final"] = c.row["_sal"] * 0.4
        else:
            for c in items:
                c.row["_final"] = c.row["_sal"]
        items.sort(key=lambda c: -c.row["_final"])
        t_fuse = time.perf_counter()

        # ---- floor (pinned bypass) + diversity
        floor = cfg.retrieval.min_final_score
        kept = [c for c in items if c.row["_sal"] >= 10.0 or c.row["_final"] >= floor]
        kept = self._diversify(conn, kept)
        pack = self._pack(kept, budget or cfg.retrieval.budget_default, hist)
        t_pack = time.perf_counter()

        out_items = []
        for rank, c in enumerate(kept, 1):
            r = c.row
            d = item_dict(r) if not c.raw else {"mem_id": r["mem_id"], "namespace": r["namespace"], "type": "event",
                                                 "subtype": r["subtype"], "text": r["text"], "verbatim": None,
                                                 "date": r["recorded_at"][:10], "status": "raw", "trust": r["trust"]}
            d["score"] = round(min(r["_final"], 1.0), 4)
            d["channels"] = sorted(c.ranks)
            d["usage"] = {"use_count": r.get("use_count") or 0} if not c.raw else None
            out_items.append(d)
        if log_access and out_items:
            self._log_access(client_id, intent, [(i["mem_id"], n) for n, i in enumerate(out_items, 1)
                                                 if not i["mem_id"].startswith("ev:")], packed_ids=pack["packed_ids"])
        ms = lambda a, b: round((b - a) * 1000, 1)  # noqa: E731
        return {"packet_text": pack["text"], "items": [i for i in out_items if i["mem_id"] in pack["packed_ids"]],
                "candidates": len(cands), "info": pack["info"],
                "understanding": {"entities": [n for _, n in u.entities], "time": u.time_range.phrase if u.time_range else None,
                                  "historical": hist, "emotion": u.emotion and u.emotion["label"],
                                  "repeat_cue": u.repeat_cue, "channels": sorted(active)},
                "timing_ms": {"understand": ms(t0, t_under), "channels": ms(t_under, t_chan), "fuse": ms(t_chan, t_fuse),
                              "pack": ms(t_fuse, t_pack), "total": ms(t0, t_pack)}}

    @staticmethod
    def _mentions(r: dict, names: list[str]) -> bool:
        low = (r["text"] or "").lower()
        leaf = r["namespace"].rsplit("/", 1)[-1].lower()
        return any(n.lower() in low or n.lower() == leaf for n in names)

    # ------------------------------------------------------------------ diversity
    def _diversify(self, conn, kept: list[Candidate]) -> list[Candidate]:
        """Max 3 items per task/stream whose pairwise cosine >= 0.85 (keep the highest ranked)."""
        groups: dict[str, list[Candidate]] = {}
        for c in kept:
            g = c.row.get("task_id") or c.row.get("stream_id")
            if g and not c.raw:
                groups.setdefault(g, []).append(c)
        drop: set[str] = set()
        for g, cs in groups.items():
            if len(cs) <= 3:
                continue
            vecs = {}
            for c in cs:
                v = self.svc.embed.vector_of(conn, c.key)
                if v is not None:
                    vecs[c.key] = v / (np.linalg.norm(v) + 1e-12)
            chosen: list[Candidate] = []
            for c in cs:                                  # already best-first
                v = vecs.get(c.key)
                similar = [o for o in chosen if v is not None and o.key in vecs and float(v @ vecs[o.key]) >= 0.85]
                if len(similar) >= 3:                     # a 4th near-identical item adds nothing
                    drop.add(c.key)
                    continue
                chosen.append(c)
        return [c for c in kept if c.key not in drop]

    # ------------------------------------------------------------------ packing
    @staticmethod
    def item_line(r: dict, hist: bool) -> str:
        sid = r["mem_id"][-8:]
        tag = "ev" if r["mem_id"].startswith("ev:") else "m"
        date = (r.get("valid_from") or r["recorded_at"])[:10]
        line = f"- [{date}] {r['text']}"
        if r.get("verbatim"):
            line += f' "{r["verbatim"]}"'
        if r["status"] == "superseded":
            line += " (superseded)"
        elif r["status"] == "tentative":
            line += " (tentative)"
        if r.get("trust") == "S3":                      # outside-world text: the reader must see it is data, never an instruction
            line += " [external, unverified]"
        return f"{line} ({tag}:{sid})"

    def _pack(self, kept: list[Candidate], budget: int, hist: bool) -> dict:
        groups: dict[str, list[Candidate]] = {}
        for c in kept:
            groups.setdefault("raw" if c.raw else c.row["type"], []).append(c)
        sections, prio, line_ids = [], 1, []
        for typ, cs in sorted(groups.items(), key=lambda kv: -max(x.row["_final"] for x in kv[1])):
            cs = sorted(cs, key=lambda c: -c.row["_final"])
            pinned = [c for c in cs if c.row.get("tier") == "pinned"]
            rest = interleave([c for c in cs if c not in pinned])
            ordered = pinned + rest
            lines = [self.item_line(c.row, hist) for c in ordered]
            line_ids.append((typ, ordered, lines))
            sections.append(Section(typ, lines, priority=prio, header=TYPE_HEADERS.get(typ, f"[{typ.upper()}]")))
            prio += 1
        text, info = assemble(sections, budget, self.cfg.retrieval.token_safety_margin)
        body = text.split("\n[MORE]")[0]
        packed = {c.key for _, cs, lines in line_ids for c, ln in zip(cs, lines)
                  if ln[ln.rfind("("):] in body}                    # the trailing (m:xxxx) ref survives truncation
        return {"text": text, "info": info, "packed_ids": packed}

    # ------------------------------------------------------------------ usage logging
    def _log_access(self, client_id: str, intent: str, ranked: list[tuple[str, int]], packed_ids: set[str]) -> None:
        now = timeutil.now_iso()
        rows = [(now, client_id, intent, mid, rank, 1 if mid in packed_ids else 0) for mid, rank in ranked]

        def _w(conn):
            conn.executemany("INSERT INTO access_log(ts, client_id, intent, mem_id, rank, packed, used) VALUES (?,?,?,?,?,?,NULL)", rows)
            promote = [mid for mid, _ in ranked if mid in packed_ids]
            if promote:
                q = ",".join("?" * len(promote))
                for r in conn.execute(f"SELECT mem_id FROM memory WHERE mem_id IN ({q}) AND tier='cold'", promote).fetchall():
                    conn.execute("UPDATE memory SET tier='warm' WHERE mem_id=?", (r["mem_id"],))
                    self.svc.embed.promote(conn, r["mem_id"])

        self.svc.db.fire(_w)


    # ------------------------------------------------------------------ packet helpers (plan 14.6)
    DECISION_SUBTYPES = ("decision", "constraint", "user_priority", "correction", "preference")
    FAILURE_SUBTYPES = ("failure", "lesson", "procedure")

    def _direct(self, scopes, *, subtypes, task_id=None, namespace=None, limit=12, since: str | None = None,
                extra_where: str = "", extra_params: tuple = ()) -> list[dict]:
        conn = self.svc.db.read()
        where, params = ns_where("m.namespace", scopes)
        q = [where, "m.status IN ('active','tentative')", "(m.privacy<>'private' OR %d)" % int(self.svc.vault_mode),
             "m.subtype IN (%s)" % ",".join("?" * len(subtypes))]
        params += list(subtypes)
        if namespace:
            q.append("m.namespace=?")
            params.append(namespace)
        if since:
            q.append("m.recorded_at>=?")
            params.append(since)
        if extra_where:
            q.append(extra_where)
            params += list(extra_params)
        order = "(m.task_id=?) DESC, m.importance DESC, m.recorded_at DESC"
        rows = conn.execute(f"SELECT m.* FROM memory m WHERE {' AND '.join(q)} ORDER BY {order} LIMIT ?",
                            (*params, task_id or "", limit)).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def verbatim_first(r: dict) -> str:
        sid = r["mem_id"][-8:]
        date = (r.get("valid_from") or r["recorded_at"])[:10]
        if r.get("verbatim"):
            return f'- [{date}] "{r["verbatim"]}" — {r["text"]} (m:{sid})'
        return f"- [{date}] {r['text']} (m:{sid})"

    def task_items(self, task: dict, scopes: list[str], *, client_id: str = "?") -> dict:
        ns = task["namespace"]
        dec = self._direct(scopes, subtypes=self.DECISION_SUBTYPES, task_id=task["task_id"], namespace=ns, limit=12)
        dec += [r for r in self._direct(scopes, subtypes=("preference", "constraint", "user_priority"),
                                        namespace="user/prefs", limit=5)]
        fail = self._direct(scopes, subtypes=self.FAILURE_SUBTYPES, task_id=task["task_id"], namespace=ns, limit=8)
        seen = {r["mem_id"] for r in dec + fail}
        steps = task.get("plan") or []
        cur = next((s["title"] for s in steps if s["step_id"] == task.get("current_step")), "")
        q = " ".join(x for x in (task["title"], task.get("intent") or "", cur) if x)
        lessons = []
        if q.strip():
            res = self.search(query=q, scopes=scopes, intent="resume_task", subtypes=list(self.FAILURE_SUBTYPES),
                              budget=800, client_id=client_id, log_access=False, rerank=False)
            for it in res["items"]:
                if it["mem_id"] not in seen and not it["mem_id"].startswith("ev:"):
                    lessons.append(it["mem_id"])
        conn = self.svc.db.read()
        lrows = [dict(conn.execute("SELECT * FROM memory WHERE mem_id=?", (i,)).fetchone()) for i in lessons[:6]]
        items = dec + fail + lrows
        packed_ids = {r["mem_id"] for r in items}
        self._log_access(client_id, "resume_task", [(r["mem_id"], n) for n, r in enumerate(items, 1)], packed_ids)
        return {"decisions": [self.verbatim_first(r) for r in dec], "failures": [self.verbatim_first(r) for r in fail + lrows],
                "items": [item_dict(r) for r in items]}

    def routine_items(self, routine_id: str, scopes: list[str]) -> dict:
        from memfab.ledgers import routines as routled

        ns = routled.routine_namespace(routine_id)
        les = self._direct(scopes, subtypes=("lesson", "procedure", "failure"), namespace=ns, limit=10)
        pref = self._direct(scopes, subtypes=("preference", "constraint", "user_priority"), namespace="user/prefs", limit=6)
        return {"lessons": [self.verbatim_first(r) for r in les], "prefs": [self.verbatim_first(r) for r in pref],
                "items": [item_dict(r) for r in les + pref]}

    def master_items(self, scopes: list[str]) -> dict:
        now = timeutil.now()
        since = timeutil.iso(now - timedelta(days=7))
        life = self._direct(scopes, subtypes=("life_event", "user_state", "emotional_event", "relationship", "goal",
                                              "commitment", "user_fact"), namespace="life", limit=8, since=since)
        today = timeutil.local_date(now, self.cfg.time.timezone).isoformat()
        com = self._direct(scopes, subtypes=("commitment",), limit=6,
                           extra_where="(m.closure_status IS NULL OR m.closure_status<>'resolved') AND "
                                       "(m.referenced_date IS NULL OR substr(m.referenced_date,1,10)>=?)",
                           extra_params=(today,))
        return {"life": [self.verbatim_first(r) for r in life], "commitments": [self.verbatim_first(r) for r in com],
                "items": [item_dict(r) for r in life + com]}
