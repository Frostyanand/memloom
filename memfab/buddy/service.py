"""Buddy turn-context pipeline, prefetch, hot cache and feedback (plan 18.3 - 18.4, 18.6).

Read path only: nothing here writes synchronously. Retrieval runs on the vault stack (buddy namespace) and on the normal
store (life, user/prefs, user/profile), the results are fused by score, labelled by the tact gate, and packed.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from difflib import SequenceMatcher

import numpy as np

from memfab import timeutil, tokens
from memfab.buddy import tact
from memfab.store import memory as M

GUIDANCE = ["Do not recite dates or say 'I remember'.", "Use SILENT items only to shape tone and questions.",
            "If unsure whether a memory fits the mood, leave it out."]
CARD_BLOCKS = (("user/profile", "user_card", 250), ("buddy", "persona", 100), ("buddy", "relationship_state", 80),
               ("buddy", "ongoing_threads", 70))
MAX_ITEMS = 8


def clip(text: str, n_tokens: int) -> str:
    text = (text or "").strip()
    if tokens.count(text) <= n_tokens:
        return text
    words = text.split()
    while words and tokens.count(" ".join(words)) > n_tokens:
        words = words[: max(1, int(len(words) * 0.85)) - 1]
    return " ".join(words)


class BuddyService:
    def __init__(self, svc):
        self.svc = svc
        self._lock = threading.Lock()
        self._card: tuple | None = None                        # (fingerprint, text)
        self._pre: dict[str, dict] = {}                        # session_id -> prefetch entry
        self._sess: dict[str, dict] = {}                       # session_id -> {"turn": n, "mentions": deque[(turn, mem_id)]}
        svc.vault.listeners.append(self._on_vault)

    def invalidate(self) -> None:
        """Drop everything cached from memory (after an erase): the card, prefetched candidates and session mentions."""
        with self._lock:
            self._card = None
            self._pre.clear()

    def _on_vault(self, ev: str) -> None:
        with self._lock:
            self._card = None
            self._pre.clear()
            if ev == "lock":
                self._sess.clear()

    # ------------------------------------------------------------------ hot set
    def _card_text(self, vs) -> str:
        db = vs.db
        fp = db.query_one("SELECT COALESCE(MAX(updated_at),'') u, COUNT(*) n FROM block")
        key = (fp["u"], fp["n"])
        c = self._card
        if c is not None and c[0] == key:
            return c[1]
        parts = []
        for scope, label, limit in CARD_BLOCKS:
            row = db.query_one("SELECT text FROM block WHERE scope=? AND label=?", (scope, label))
            if row and row["text"].strip():
                parts.append(f"{label.replace('_', ' ')}: {clip(row['text'], limit)}")
        text = "\n".join(parts)
        self._card = (key, text)
        return text

    # ------------------------------------------------------------------ retrieval
    def _scopes(self, client) -> tuple[list[str], list[str]]:
        reads = client.narrow(None)
        vault = [s for s in reads if s == "buddy" or s.startswith("buddy/")]
        main = [s for s in reads if s not in vault and not s.endswith("!share")]
        return vault, main

    def _retrieve(self, client, vs, text: str, qvec: np.ndarray, *, include_cold: bool = False) -> tuple[list[dict], dict]:
        vault_scopes, main_scopes = self._scopes(client)
        got: list[dict] = []
        und: dict = {}
        for store, scopes in ((vs, vault_scopes), (self.svc, main_scopes)):
            if not scopes:
                continue
            res = store.retriever.search(query=text, scopes=scopes, intent="buddy", budget=100000, buddy=True, qvec=qvec,
                                         log_access=False, rerank=False, include_cold=include_cold, client_id=client.client_id)
            und = und or res["understanding"]
            for it in res["items"]:
                if client.can_read(it["namespace"]) and not it["mem_id"].startswith("ev:"):
                    got.append({"mem_id": it["mem_id"], "score": it["score"], "channels": it["channels"],
                                "store": store})
        # lexical, entity and semantic hits come before the affect-only pool (a feeling is a hint, not an answer to a question)
        got.sort(key=lambda d: (set(d["channels"]) <= {"C6", "C7"}, -d["score"]))
        return got[: MAX_ITEMS * 2], und

    def _enrich(self, vs, cands: list[dict], qvec: np.ndarray) -> list[tuple[dict, float, float | None, set[str], dict]]:
        out = []
        for c in cands:
            conn = c["store"].db.read()
            row = M.get(conn, c["mem_id"])
            if row is None:
                continue
            row = dict(row)
            v = c["store"].embed.vector_of(conn, c["mem_id"])
            cos = float(np.dot(qvec, v)) if v is not None and v.shape == qvec.shape else None
            ents = {r["name"].lower() for r in conn.execute(
                "SELECT e.name FROM mem_entity me JOIN entity e ON e.entity_id=me.entity_id WHERE me.mem_id=?", (c["mem_id"],))}
            out.append((row, c["score"], cos, ents, c))
        return out

    # ------------------------------------------------------------------ session state
    def _turn(self, session_id: str) -> dict:
        s = self._sess.get(session_id)
        if s is None:
            s = self._sess[session_id] = {"turn": 0, "mentions": deque(maxlen=64)}
        return s

    def note_mentions(self, session_id: str | None, mem_ids: list[str]) -> None:
        if session_id and mem_ids:
            s = self._turn(session_id)
            for m in mem_ids:
                s["mentions"].append((s["turn"], m))

    # ------------------------------------------------------------------ prefetch
    def prefetch(self, client, body: dict) -> dict:
        vs = self.svc.vault.require()
        sid, text = body.get("session_id") or "default", (body.get("partial_text") or body.get("text") or "").strip()
        if not text:
            return {"ok": True, "cached": False}
        t0 = time.perf_counter()
        qvec = self.svc.embed.embed_query(text)
        cands, und = self._retrieve(client, vs, text, qvec)
        with self._lock:
            self._pre[sid] = {"text": text, "vec": qvec, "cands": cands, "und": und, "at": time.monotonic()}
        return {"ok": True, "cached": True, "candidates": len(cands), "ms": round((time.perf_counter() - t0) * 1000, 1)}

    def _prefetch_hit(self, sid: str, text: str) -> dict | None:
        e = self._pre.get(sid)
        if e is None or time.monotonic() - e["at"] > self.svc.cfg.buddy.prefetch_ttl_sec:
            return None
        if SequenceMatcher(None, e["text"].lower(), text.lower()).ratio() >= 0.9:        # no embedding on the hit path
            return e
        return None

    # ------------------------------------------------------------------ turn context
    def turn_context(self, client, body: dict) -> dict:
        t0 = time.perf_counter()
        vs = self.svc.vault.require()
        text = (body.get("text") or "").strip()
        sid = body.get("session_id") or "default"
        sess = self._turn(sid)
        sess["turn"] += 1
        turn = sess["turn"]
        hit = self._prefetch_hit(sid, text) if text else None
        t_emb = time.perf_counter()
        if text:
            if hit is not None:
                qvec, cands, und = hit["vec"], hit["cands"], hit["und"]
            else:
                qvec = self.svc.embed.embed_query(text)
                t_emb = time.perf_counter()
                cands, und = self._retrieve(client, vs, text, qvec, include_cold=bool(body.get("include_cold")))
        else:
            qvec, cands, und = None, [], {}
        t_search = time.perf_counter()

        verdicts: list[tact.Verdict] = []
        excluded: list[tact.Verdict] = []
        rows: dict[str, dict] = {}
        if qvec is not None and cands:
            enriched = self._enrich(vs, cands, qvec)
            emo = vs.retriever.emotion().classify(qvec, min_cos=0.35 if self.svc.embedder.semantic else 0.25)
            ents = {n.lower() for n in (und.get("entities") or [])}
            recent = {m for t, m in sess["mentions"] if turn - t <= tact.RECENT_MENTION_TURNS}
            ctx = tact.Ctx(text=text, vec=qvec, valence=emo.get("valence") if emo else None, entity_names=ents,
                           recent_mention_ids=recent, now_iso=timeutil.now_iso())
            verdicts, excluded = tact.apply_all(ctx, [(r, s, c, e) for r, s, c, e, _ in enriched])
            verdicts = verdicts[:MAX_ITEMS]
            rows = {r["mem_id"]: r for r, *_ in enriched}
        t_gate = time.perf_counter()

        card = self._card_text(vs)
        memories = [{"mem_id": v.mem_id, "usage": v.usage, "text": rows[v.mem_id]["text"],
                     "date": (rows[v.mem_id]["valid_from"] or rows[v.mem_id]["recorded_at"])[:10],
                     "why": "; ".join(v.why + [f"channels:{','.join(next((c['channels'] for c in cands if c['mem_id'] == v.mem_id), []))}"])}
                    for v in verdicts]
        threads = [rows[v.mem_id]["text"] for v in verdicts if rows[v.mem_id].get("closure_status") in ("open", "ongoing")]
        packed = self._pack(card, memories, threads, int(body.get("budget") or self.svc.cfg.retrieval.budget_buddy))
        total = (time.perf_counter() - t0) * 1000
        self.svc.metrics.record("buddy_turn", total)
        return {"card": card, "memories": memories, "guidance": GUIDANCE, "packed_text": packed,
                "excluded": [{"mem_id": v.mem_id, "why": "; ".join(v.why)} for v in excluded],
                "timing_ms": {"total": round(total, 1), "embed": round((t_emb - t0) * 1000, 1),
                              "search": round((t_search - t_emb) * 1000, 1), "gate": round((t_gate - t_search) * 1000, 1)},
                "prefetch_hit": hit is not None}

    @staticmethod
    def _pack(card: str, memories: list[dict], threads: list[str], budget: int) -> str:
        may = [m for m in memories if m["usage"] == tact.MENTION_OK][:1]
        silent = [m for m in memories if m["usage"] == tact.SILENT]
        sections = [("[CARD]", [card] if card else [], 1), ("[MAY MENTION] (max 1)", [m["text"] for m in may], 2),
                    ("[USE SILENTLY]", [m["text"] for m in silent], 3), ("[OPEN THREADS]", threads[:3], 4),
                    ("[GUIDANCE]", GUIDANCE, 5)]
        lines: list[str] = []
        used = 0
        for head, items, _ in sections:
            if not items:
                continue
            block = [head]
            for it in items:
                cost = tokens.count(it) + 2
                if used + cost > budget and head != "[GUIDANCE]":
                    break
                block.append(("- " + it) if head != "[CARD]" else it)
                used += cost
            if len(block) > 1:
                lines.extend(block + [""])
        return "\n".join(lines).strip()
