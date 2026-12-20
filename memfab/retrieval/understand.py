"""Deterministic query understanding (plan 14.2): entities, time, repeat/historical cues, emotion, facets."""
from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import dataclass, field

from memfab import timeutil
from memfab.auth import pattern_matches
from memfab.store.memory import norm_name

HISTORICAL_RX = re.compile(r"\b(used to|back then|originally|at first|previously|earlier|in the past|"
                           r"why did we (?:choose|pick|decide|go with)|before (?:we|the) (?:switch|chang|mov)\w*|"
                           r"what was the old|what did we use before)\b", re.I)
QUESTION_WORDS = {"what", "who", "whom", "whose", "which", "when", "where", "why", "how", "is", "are", "was", "were",
                  "do", "does", "did", "can", "could", "should", "would", "will", "has", "have", "had"}


@dataclass
class Facet:
    name: str                 # F1..F5
    text: str
    channels: tuple[str, ...] = ("fts", "vec")
    boost_recent: bool = False
    subtype_filter: tuple[str, ...] = ()


@dataclass
class Understanding:
    text: str
    entities: list[tuple[str, str]] = field(default_factory=list)       # (entity_id, display name)
    time_range: timeutil.RelRange | None = None
    repeat_cue: bool = False
    historical: bool = False
    emotion: dict | None = None
    is_question: bool = True
    facets: list[Facet] = field(default_factory=list)


def readable_root(scopes: list[str], root: str) -> bool:
    return any(pattern_matches(p, root) or p.startswith(root + "/") or p == "*" for p in scopes)


class Gazetteer:
    """Entity-name matcher over readable entities; rebuilt when the entity table changes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[re.Pattern | None, dict[str, list[str]], dict[str, str]]] = {}

    def _build(self, conn: sqlite3.Connection, scopes: list[str]):
        names: dict[str, list[str]] = {}
        display: dict[str, str] = {}
        for r in conn.execute("SELECT entity_id, namespace, name, norm_name, aliases_json FROM entity "
                              "WHERE merged_into IS NULL"):
            if not readable_root(scopes, r["namespace"]):
                continue
            display[r["entity_id"]] = r["name"]
            keys = {r["norm_name"]}
            for a in re.findall(r'"((?:[^"\\]|\\.)*)"', r["aliases_json"] or ""):
                keys.add(norm_name(a))
            for k in keys:
                if len(k) >= 3:
                    names.setdefault(k, []).append(r["entity_id"])
        if not names:
            return None, names, display
        alt = "|".join(re.escape(k) for k in sorted(names, key=len, reverse=True))
        return re.compile(rf"(?<![\w])(?:{alt})(?![\w])"), names, display

    def match(self, conn: sqlite3.Connection, scopes: list[str], text: str) -> list[tuple[str, str]]:
        stamp = conn.execute("SELECT COUNT(*) c, COALESCE(MAX(updated_at),'') u FROM entity").fetchone()
        key = (tuple(sorted(scopes)), stamp["c"], stamp["u"])
        with self._lock:
            hit = self._cache.get(key)
            if hit is None:
                if len(self._cache) > 32:
                    self._cache.clear()
                hit = self._cache[key] = self._build(conn, scopes)
        rx, names, display = hit
        if rx is None:
            return []
        out, seen = [], set()
        for m in rx.finditer(norm_name(text)):
            for eid in names.get(m.group(0), []):
                if eid not in seen:
                    seen.add(eid)
                    out.append((eid, display[eid]))
        out += self._fuzzy(text, names, display, seen)
        return out

    @staticmethod
    def _fuzzy(text, names, display, seen) -> list[tuple[str, str]]:
        """Capitalised tokens fuzzy-matched against entity names (rapidfuzz >= 90)."""
        try:
            from rapidfuzz import fuzz
        except ImportError:  # pragma: no cover
            return []
        out = []
        for tok in re.findall(r"\b[A-Z][\w\-]{3,}\b", text):
            nt = norm_name(tok)
            for k, eids in names.items():
                if " " in k or abs(len(k) - len(nt)) > 2:
                    continue
                if fuzz.ratio(nt, k) >= 90:
                    for eid in eids:
                        if eid not in seen:
                            seen.add(eid)
                            out.append((eid, display[eid]))
        return out


def looks_like_question(text: str) -> bool:
    t = text.strip()
    if "?" in t:
        return True
    first = re.findall(r"[A-Za-z']+", t.lower())[:1]
    return bool(first) and first[0] in QUESTION_WORDS


def understand(conn: sqlite3.Connection, text: str, scopes: list[str], *, gaz: Gazetteer, now, tz="auto",
               personal: bool = False, embedder=None, emotion=None, buddy: bool = False, qvec=None) -> Understanding:
    u = Understanding(text=text)
    u.is_question = looks_like_question(text)
    u.entities = gaz.match(conn, scopes, text)
    u.time_range = timeutil.parse_relative(text, now, tz)
    u.repeat_cue = timeutil.has_repeat_cue(text)
    u.historical = bool(HISTORICAL_RX.search(text)) or bool(
        u.time_range and u.time_range.end and u.time_range.end < timeutil.local_date(now, tz))
    if personal and emotion is not None and embedder is not None:
        qv = qvec if qvec is not None else embedder.embed([text], "query")[0]
        if buddy and embedder.semantic:                  # a companion hears feelings in situations, not only in "I feel sad"
            u.emotion = emotion.classify(qv, min_cos=0.30, margin=0.0)
        else:
            u.emotion = emotion.classify(qv, min_cos=0.35 if embedder.semantic else 0.25)
    u.facets = [Facet("F1", text)]
    if buddy or not u.is_question:
        for eid, name in u.entities:
            u.facets.append(Facet("F2", name, channels=("entity", "fts"), boost_recent=True))
        if u.emotion and u.emotion["label"] != "neutral":
            u.facets.append(Facet("F3", f"times the user felt {u.emotion['label']} " + " ".join(n for _, n in u.entities),
                                  channels=("vec",)))
            if u.emotion["valence"] < -0.2:
                u.facets.append(Facet("F4", "what helped when feeling " + u.emotion["label"], channels=("vec",),
                                      subtype_filter=("support_experience",)))
        if u.entities:
            u.facets.append(Facet("F5", " ".join(n for _, n in u.entities), channels=("open_threads",)))
    return u
