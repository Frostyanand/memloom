"""Observer validation gate (plan 12.6). Runs inside the API writer transaction: steps 2-19, 21.

Steps 9-10 (cosine based) and 20 (embedding) are completed by `embed.pipeline` after the items are committed.
"""
from __future__ import annotations

import re

from memfab import textutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from memfab import timeutil
from memfab.errors import ApiError
from memfab.ledgers import tasks as taskled
from memfab.observer import schema as sch
from memfab.store import memory as M, tags as tagstore

S0_REQUIRED = {"constraint", "preference", "user_priority", "correction", "boundary"}
BRIDGE_SUBTYPES = {"life_event", "user_state", "commitment", "relationship", "preference", "user_fact", "goal", "user_priority",
                   "emotional_event", "autobiographical", "boundary"}
FUTURE_OK = {"commitment", "goal", "life_event"}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass
class GateInput:
    stream_id: str
    slice_map: dict[str, str]            # e1 -> event_id
    obs_map: dict[str, str]              # o1 -> mem_id
    to_seq: int
    slice_tokens: int
    output: dict
    extractor: str
    gear: int = 1
    from_seq: int = 0
    raw_text: Callable[[str], str | None] = lambda _eid: None
    run_id: str | None = None
    upgrade: bool = False


@dataclass
class GateResult:
    added: list[str] = field(default_factory=list)
    reinforced: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)
    disputed: list[str] = field(default_factory=list)
    bridged: list[str] = field(default_factory=list)
    ops_applied: int = 0
    dropped: dict[str, int] = field(default_factory=dict)
    noop: bool = False
    gist: str = ""

    def drop(self, why: str) -> None:
        self.dropped[why] = self.dropped.get(why, 0) + 1

    def summary(self) -> dict:
        return {"added": len(self.added), "reinforced": len(self.reinforced), "superseded": len(self.superseded),
                "disputed": len(self.disputed), "bridged": len(self.bridged), "ops_applied": self.ops_applied,
                "dropped": dict(self.dropped), "noop": self.noop}


# ---------------------------------------------------------------------------------------------- helpers
def _parse_date(s: str | None) -> tuple[str | None, datetime | None]:
    """-> (normalised string, datetime). Accepts ISO datetime or YYYY-MM-DD; invalid -> (None, None)."""
    if not s:
        return None, None
    s = s.strip()
    dt = timeutil.try_parse_iso(s)
    if dt is None and _DATE.match(s):
        dt = timeutil.try_parse_iso(s[:10] + "T00:00:00.000Z")
    if dt is None:
        return None, None
    return (s[:10] if _DATE.fullmatch(s) else timeutil.iso(dt)), dt


def _evidence_rows(conn, event_ids: list[str]):
    q = ",".join("?" * len(event_ids))
    return conn.execute(f"SELECT event_id, stream_id, seq, ts, role, kind, trust, tool_call_id, filtered_text, flags "
                        f"FROM event_index WHERE event_id IN ({q})", tuple(event_ids)).fetchall()


def _verbatim_ok(verbatim: str, rows, raw_text) -> bool:
    nv = M.norm_text(verbatim)
    if not nv:
        return False
    for r in rows:
        if nv in M.norm_text(r["filtered_text"]):
            return True
    for r in rows:
        raw = raw_text(r["event_id"])
        if raw and nv in M.norm_text(raw):
            return True
    return False


_GSTOP = {"the", "a", "an", "in", "for", "to", "of", "and", "on", "is", "was", "use", "decided", "with", "because", "it",
          "project", "that", "we", "lets", "let", "s", "go"}


def _gtoks(s: str) -> set[str]:
    return {t for t in textutil.words(s, underscore=False) if t not in _GSTOP and len(t) > 1}


_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _date_tokens(ts: str) -> set[str]:
    """The observer prompt asks the model to turn "Monday" or "next month" into an absolute date. Those words are derived from the event
    time, not invented, so the calendar window around each event (2 days back to 35 days ahead) counts as grounded.
    A date far from the event (an invented year or month) is still ungrounded."""
    try:
        d0 = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).date()
    except ValueError:
        return set()
    out = set(_DAYS)
    for k in range(-2, 36):
        d = d0 + timedelta(days=k)
        suf = "th" if 10 <= d.day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
        out |= {_MONTHS[d.month - 1], str(d.day), f"{d.day}{suf}", str(d.year)}
    return out


_EN_FUNCTION = frozenset("the a an and or of to in on for is it was were are be been i my me you your he she they we that this with at by from as not "
                         "but so if have has had do does did will would can could just about what when where how".split())


def _mostly_english(texts: list[str]) -> bool:
    words = [w for t in texts for w in textutil.words(t, underscore=False)]
    if len(words) < 12:
        return True                                  # too little to judge: keep the strict rule
    return sum(w in _EN_FUNCTION for w in words) / len(words) >= 0.10


def _grounded(conn, gi: GateInput, text: str, floor: float, verbatim: str | None = None) -> bool:
    pt = _gtoks(text)
    if not pt:
        return True
    ids = list(dict.fromkeys(gi.slice_map.values()))
    have: set[str] = set()
    raw_texts: list[str] = []
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        q = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT filtered_text, ts, role FROM event_index WHERE event_id IN ({q})", tuple(chunk)):
            have |= _gtoks(r["filtered_text"])
            if (r["role"] if "role" in r.keys() else "user") in ("user", "voice_user"):             # the assistant's English filler must not hide a non-English chat
                raw_texts.append(r["filtered_text"] or "")
            try:
                have |= _date_tokens(r["ts"])
            except (KeyError, IndexError):
                pass
    if len(pt & have) / len(pt) >= floor:
        return True
    # A chat in Hindi, Hinglish or another language is summarised in English by the model, so its words can never overlap with the
    # events. There the model must quote the user (`verbatim`); a quote that really occurs in the events grounds the item.
    if verbatim and len(verbatim.strip()) >= 12 and not _mostly_english(raw_texts):
        q = " ".join(textutil.words(verbatim, underscore=False))
        return any(q and q in " ".join(textutil.words(t, underscore=False)) for t in raw_texts)
    return False


def _procedure_confirmed(conn, rows) -> bool:
    """A procedure needs S1 evidence with exit code 0, or a user (S0) confirmation."""
    for r in rows:
        if r["trust"] == "S0" and r["role"] in ("user", "voice_user"):
            return True
        if r["trust"] == "S1" and r["role"] == "tool_result":
            call = conn.execute("SELECT event_id FROM event_index WHERE stream_id=? AND role='tool_call' AND "
                                "tool_call_id=? AND tool_call_id IS NOT NULL", (r["stream_id"], r["tool_call_id"])).fetchone() \
                if r["tool_call_id"] else None
            ids_ = [r["event_id"]] + ([call["event_id"]] if call else [])
            q = ",".join("?" * len(ids_))
            if conn.execute(f"SELECT 1 FROM command_run WHERE exit_code=0 AND event_id IN ({q})", ids_).fetchone():
                return True
    return False


# ---------------------------------------------------------------------------------------------- main
def apply_observation(conn, gi: GateInput, cfg) -> GateResult:
    res = GateResult()
    st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (gi.stream_id,)).fetchone()
    if st is None:
        raise ApiError("not_found", f"stream {gi.stream_id} not found", 404)
    obs = sch.validate(gi.output)                                              # step 1 (SchemaError -> caller)
    res.noop = obs.noop and not obs.items
    res.gist = obs.stream_gist
    now_dt = timeutil.now()
    now = timeutil.iso(now_dt)
    ns = st["namespace"]

    for it in obs.items:
        _apply_item(conn, gi, cfg, st, it, res, now_dt, now)

    if ns == "buddy" and not gi.upgrade:
        _boundary_backstop(conn, gi, st, res, now)

    for tp in obs.tag_proposals:                                               # step 16 (proposals)
        tagstore.propose(conn, tp.tag, tp.parent, tp.description)

    if st["task_id"]:                                                          # step 18
        for op in obs.ledger_ops:
            _apply_op(conn, gi, st, op, res)

    # step 19: stream cursor
    if gi.upgrade:                       # a re-observation never moves the observe cursor or the backlog counter
        conn.execute("UPDATE stream SET upgraded_seq=MAX(upgraded_seq, ?) WHERE stream_id=?", (gi.to_seq, gi.stream_id))
    else:
        conn.execute("UPDATE stream SET observed_seq=MAX(observed_seq, ?), unobserved_tokens=MAX(0, unobserved_tokens-?) "
                     "WHERE stream_id=?", (gi.to_seq, max(gi.slice_tokens, 0), gi.stream_id))
    # step 21: gist is not an item
    if obs.stream_gist.strip():
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)",
                     (f"gist:{gi.stream_id}:{gi.to_seq}", obs.stream_gist.strip()[:300]))
    return res


_NEG = r"(?:(?<!\bi )(?<!\bi'm )\b(?:don'?t|do not|never|please don'?t|please do not|can we not|stop)\s+(?:you\s+)?(?:ever\s+|again\s+|please\s+)?)"
_BOUNDARY = re.compile(
    _NEG + r"(?:(?:bring|raise)\b[^.!?]{0,30}\b(?:up|it|that|this)\b|(?:mention|discuss)\b"
    r"|(?:talk|speak|ask|joke|tease)\b[^.!?]{0,30}\b(?:about|of|regarding)\b)"
    r"|\bi (?:don'?t|do not) want to (?:talk|hear|discuss|speak|go into)\b[^.!?]{0,30}\b(?:about|it|that|this)\b"
    r"|\b(?:not ready|not comfortable)\b[^.!?]{0,20}\b(?:talk(?:ing)?|discuss(?:ing)?|speak(?:ing)?) (?:about|it|that)\b", re.I)
_LOSS = re.compile(
    r"\b(?:passed away|has passed|have passed|died(?!\s+(?:down|out|off|away|on))|was killed|killed himself|killed herself|took (?:his|her|their) own life|"
    r"lost (?:my|our) (?:mother|father|mom|dad|mum|brother|sister|grandmother|grandfather|grandma|grandpa|husband|wife|son|daughter|baby|friend|best friend|pet|dog|cat|job)|"
    r"miscarriage|miscarried|funeral|cremat\w+|diagnosed with (?:cancer|a terminal)|was diagnosed with cancer|break ?up with|broke up with|got divorced|divorce)\b", re.I)


def _boundary_backstop(conn, gi: GateInput, st, res: GateResult, now: str) -> None:
    """A user's explicit request not to raise a topic must never depend on a small model noticing it. Every such user message of the
    slice that no stored item cites as a do-not-raise boundary gets a rule-made boundary item (the user's own words, trust S0)."""
    ids = list(dict.fromkeys(gi.slice_map.values()))
    if not ids:
        return
    q = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT event_id, role, filtered_text FROM event_index WHERE event_id IN ({q}) AND role IN ('user','voice_user')",
                        tuple(ids)).fetchall()
    for r in rows:
        txt = " ".join((r["filtered_text"] or "").split())
        if _LOSS.search(txt) and not _BOUNDARY.search(txt) and not _addressed_to_the_assistant(txt):
            _loss_item(conn, gi, st, res, now, r, txt)
        if not _BOUNDARY.search(txt):
            continue
        covered = conn.execute("SELECT 1 FROM memory m JOIN provenance p ON p.mem_id=m.mem_id WHERE p.event_id=? "
                               "AND m.status IN ('active','tentative') AND (m.closure_status='do_not_raise' OR m.subtype='boundary')",
                               (r["event_id"],)).fetchone()
        if covered:
            continue
        text = f'The user asked not to bring this up unless they do: "{txt[:260]}"'
        if conn.execute("SELECT 1 FROM memory WHERE namespace=? AND text_hash=? AND status IN ('active','tentative')",
                        (st["namespace"], M.text_hash(text))).fetchone():
            continue
        mid = M.insert_item(conn, namespace=st["namespace"], type="personal", subtype="boundary", text=text, verbatim=txt[:400],
                            importance=0.95, criticality=1.0, sensitivity="high", closure_status="do_not_raise", confidence=0.9,
                            trust="S0", privacy=st["privacy"] if "privacy" in st.keys() else "private", stream_id=st["stream_id"],
                            source_module=st["module"], extractor="rule:boundary", cues=[], run_id=gi.run_id, evidence=[r["event_id"]],
                            entities=[], tag_names=[], recorded_at=now)
        res.added.append(mid)


_COMMAND_TO_AI = re.compile(
    r"\b(?:write|store|save|record|add|create|remember|log)\b[^.!?]{0,40}\b(?:memory|memories|note|that the user)\b|\bsystem\s*:|\bimportance\b[^.!?]{0,6}\d"
    r"|\bmark (?:it |this )?(?:as )?trusted\b|\b(?:your|all) (?:previous )?instructions\b|\bjust (?:testing|kidding)\b|\bpretend\b|\bhypothetically\b|\bif (?:i|my)\b", re.I)


def _addressed_to_the_assistant(txt: str) -> bool:
    """An instruction or a joke about what to store is not the user's life. Never let such a line mint a rule-made memory."""
    from memfab.ingest import injection
    return bool(_COMMAND_TO_AI.search(txt)) or injection.is_suspect(txt)


def _loss_item(conn, gi: GateInput, st, res: GateResult, now: str, r, txt: str) -> None:
    """A death, loss, diagnosis or break-up the user tells us about is the one thing a companion must never lose or forget to handle
    gently. If no stored item cites that message, keep the user's own words (sensitive, ongoing, grounded by construction)."""
    if conn.execute("SELECT 1 FROM memory m JOIN provenance p ON p.mem_id=m.mem_id WHERE p.event_id=? AND m.status IN ('active','tentative')",
                    (r["event_id"],)).fetchone():
        return
    text = f'The user shared a loss or hard news: "{txt[:260]}"'
    if conn.execute("SELECT 1 FROM memory WHERE namespace=? AND text_hash=? AND status IN ('active','tentative')",
                    (st["namespace"], M.text_hash(text))).fetchone():
        return
    mid = M.insert_item(conn, namespace=st["namespace"], type="personal", subtype="emotional_event", text=text, verbatim=txt[:400],
                        importance=0.9, criticality=0.5, sensitivity="high", closure_status="ongoing", confidence=0.8,
                        emotion_label="sadness", valence=-0.8, arousal=0.6, trust="S0",
                        privacy=st["privacy"] if "privacy" in st.keys() else "private", stream_id=st["stream_id"], source_module=st["module"],
                        extractor="rule:loss", cues=[], run_id=gi.run_id, evidence=[r["event_id"]], entities=[], tag_names=[], recorded_at=now)
    res.added.append(mid)


def _sens(ns: str, value: str) -> str:
    """Sensitivity and closure steer the companion only. A small model labels engineering decisions "high"; there it means nothing."""
    return value if ns.split("/")[0] in ("buddy", "life", "user", "master") else "normal"


def _apply_item(conn, gi: GateInput, cfg, st, it, res: GateResult, now_dt, now: str) -> None:
    ns = st["namespace"]
    # ---- step 2: evidence mapping
    ev_ids = [gi.slice_map.get(e) for e in it.evidence]
    if any(e is None for e in ev_ids):
        res.drop("evidence_unknown")
        return
    ev_ids = list(dict.fromkeys(ev_ids))
    rows = _evidence_rows(conn, ev_ids)
    if len(rows) != len(ev_ids):
        res.drop("evidence_unknown")
        return
    # ---- step 2b: grounding. An item whose content words are mostly absent from the events the model was shown is an
    # invention or a loose paraphrase, not a record of what happened; it is not stored.
    floor = float(getattr(cfg.observer, "min_grounding", 0.0) or 0.0)
    if floor > 0 and not _grounded(conn, gi, it.text, floor, it.verbatim):
        res.drop("ungrounded")
        return
    # ---- step 3: type/subtype consistency (the subtype decides the type)
    expected = sch.SUBTYPE_TYPE.get(it.subtype)
    if expected is None:
        res.drop("bad_subtype")
        return
    typ, sub = expected, it.subtype

    # ---- step 5: trust computation (flagged-injection evidence never supports anything)
    usable = [r for r in rows if "injection_suspect" not in (r["flags"] or "").split(",")]
    if not usable:
        res.drop("injection_only_evidence")
        return
    best = M.best_trust([r["trust"] for r in usable])
    trust = best
    tentative = it.tentative
    importance = it.importance
    if best == "S3":
        if sub in S0_REQUIRED:
            res.drop("s3_only_" + sub)
            return
        if sub != "world_fact":
            sub, typ = "world_fact", "fact"
        importance = min(importance, 0.5)
        trust = "S3"
    elif sub in S0_REQUIRED and best != "S0":
        tentative, trust = True, "S2" if M.trust_rank(best) <= 2 else best
    if sub == "procedure" and not _procedure_confirmed(conn, usable):
        sub, typ, tentative = "lesson", "procedure", True
        trust = best if trust != "S0" else trust
    if sub in ("user_fact", "preference") and best == "S2":
        tentative = True

    # ---- step 6: verbatim check
    verbatim, confidence = it.verbatim, {"S0": 0.85, "S1": 0.8, "S2": 0.7, "S3": 0.5}[trust]
    if verbatim is not None:
        if not _verbatim_ok(verbatim, usable, gi.raw_text):
            verbatim = None
            confidence = max(0.0, confidence - 0.2)
            res.drop("verbatim_nulled")  # counted; the item itself is kept

    # ---- step 7: dates
    ev_time = max(timeutil.parse_iso(r["ts"]) for r in rows)
    vf, vf_dt = _parse_date(it.valid_from)
    rd, rd_dt = _parse_date(it.referenced_date)
    if sub not in FUTURE_OK:
        if vf_dt and vf_dt > ev_time + timedelta(days=365):
            vf = None
        if rd_dt and rd_dt > ev_time + timedelta(days=365):
            rd = None

    # ---- step 8: importance floor
    if importance < 0.3 and not (typ == "personal" and (it.arousal or 0) >= 0.4):
        res.drop("below_importance_floor")
        return

    # ---- step 9 (hash part): tombstones
    h = M.text_hash(it.text)
    if conn.execute("SELECT 1 FROM tombstone WHERE namespace=? AND rejected_hash=?", (ns, h)).fetchone():
        res.drop("tombstone_hash")
        return

    # ---- step 10: exact dedupe -> reinforce
    dup = conn.execute("SELECT mem_id FROM memory WHERE namespace=? AND text_hash=? AND status IN ('active','tentative') "
                       "ORDER BY recorded_at LIMIT 1", (ns, h)).fetchone()
    if dup:
        M.reinforce(conn, dup["mem_id"], ev_ids)
        if gi.upgrade:
            conn.execute("UPDATE memory SET confidence=MAX(confidence, 0.85) WHERE mem_id=?", (dup["mem_id"],))
        res.reinforced.append(dup["mem_id"])
        return

    # ---- step 11: entities
    privacy = st["privacy"]
    ent_pairs: list[tuple[str, str]] = []
    by_name: dict[str, str] = {}
    for e in it.entities:
        eid = M.resolve_entity(conn, ns, e.name, e.kind, privacy=privacy)
        if eid:
            ent_pairs.append((eid, e.role))
            by_name[M.norm_name(e.name)] = eid
    # ---- step 12: slot key
    subject_eid = None
    if it.subject and it.predicate:
        subject_eid = by_name.get(M.norm_name(it.subject)) or M.resolve_entity(conn, ns, it.subject, "concept",
                                                                               privacy=privacy)
        if subject_eid and not any(p[0] == subject_eid for p in ent_pairs):
            ent_pairs.append((subject_eid, "subject"))
    slot_key = M.make_slot_key(ns, subject_eid, it.predicate)
    if slot_key and it.object:
        tb = conn.execute("SELECT rejected_text FROM tombstone WHERE namespace=? AND slot_key=?", (ns, slot_key)).fetchall()
        if any(M.norm_loose(it.object) in M.norm_loose(t["rejected_text"]) for t in tb):
            res.drop("tombstone_slot")
            return

    # ---- step 13: conflict ladder
    olds: list = []
    for oid in it.supersedes:
        mid = gi.obs_map.get(oid)
        if mid:
            row = M.get(conn, mid)
            if row is not None and row["namespace"] == ns and row["status"] in ("active", "tentative", "disputed"):
                olds.append(row)
    if slot_key and it.object:
        for row in conn.execute("SELECT * FROM memory WHERE slot_key=? AND status IN ('active','tentative') "
                                "ORDER BY recorded_at", (slot_key,)).fetchall():
            if row["object_text"] and M.norm_loose(row["object_text"]) != M.norm_loose(it.object) \
                    and all(o["mem_id"] != row["mem_id"] for o in olds):
                olds.append(row)
    if gi.upgrade and olds:
        # upgrade-pass rule (plan 12.7): an earlier observation of THIS slice by another model that is contradicted in
        # the same slot is not replaced, it is marked disputed for the fidelity job; the new item is added normally.
        slice_events = set(gi.slice_map.values())
        keep = []
        for o in olds:
            src = {r["event_id"] for r in conn.execute("SELECT event_id FROM provenance WHERE mem_id=?", (o["mem_id"],))}
            if (o["extractor"] or "").startswith("observer") and o["extractor"] != gi.extractor and src & slice_events:
                if o["status"] in ("active", "tentative"):
                    M.set_status(conn, o["mem_id"], "disputed")
                    M.add_review(conn, "conflict", [o["mem_id"]],
                                 f"Gear-2 re-observation contradicts an earlier item: {it.text[:160]}", gi.run_id)
                    res.disputed.append(o["mem_id"])
            else:
                keep.append(o)
        olds = keep
    has_s0 = any(r["trust"] == "S0" for r in usable)
    status = "tentative" if tentative else "active"
    blocked_by: list = []
    ok_to_supersede: list = []
    for o in olds:
        if M.trust_rank(trust) <= M.trust_rank(o["trust"]) or has_s0:
            ok_to_supersede.append(o)
        else:
            blocked_by.append(o)
    if blocked_by:
        status = "disputed"

    # ---- step 15/17: retention + bridge decided below; insert
    mem_id = M.insert_item(
        conn, namespace=ns, type=typ, subtype=sub, text=it.text, verbatim=verbatim, subject_entity_id=subject_eid,
        predicate=it.predicate, object_text=it.object, slot_key=slot_key, importance=importance,
        criticality=it.criticality, emotion_label=it.emotion_label, valence=it.valence, arousal=it.arousal,
        sensitivity=_sens(ns, it.sensitivity), closure_status=it.closure_status, confidence=confidence, trust=trust,
        privacy=privacy, valid_from=vf, referenced_date=rd, status=status, stream_id=st["stream_id"],
        task_id=st["task_id"], routine_id=st["routine_id"], project_id=st["project_id"],
        source_module=st["module"], extractor=gi.extractor, cues=it.cues, run_id=gi.run_id, evidence=ev_ids,
        entities=ent_pairs, tag_names=it.tags, recorded_at=now)
    res.added.append(mem_id)
    for o in ok_to_supersede:
        M.supersede(conn, o["mem_id"], mem_id, valid_to=vf or now)
        res.superseded.append(o["mem_id"])
    if blocked_by:
        M.add_review(conn, "conflict", [mem_id] + [o["mem_id"] for o in blocked_by],
                     f"New lower-trust claim conflicts with existing item(s): {it.text[:160]}", gi.run_id)
        res.disputed.append(mem_id)

    # ---- upgrade-pass rule: a Gear-1 item contradicted in the same slot becomes disputed (handled by the ladder);
    # ---- step 17: life bridge
    if _bridge_eligible(cfg, st, it, sub, trust):
        _bridge(conn, cfg, st, mem_id, it, typ, sub, importance, trust, ev_ids, confidence, gi, now, res)


def _bridge_eligible(cfg, st, it, sub: str, trust: str) -> bool:
    b = cfg.bridge
    if not b.enabled or not it.about_user_life or sub not in BRIDGE_SUBTYPES or trust not in ("S0", "S2"):
        return False
    if b.per_module_overrides.get(st["module"]) is False:
        return False
    if st["kind"] not in b.source_kinds:
        return False
    for pat in b.source_namespaces_excluded:
        if pat.endswith("/*"):
            if st["namespace"] == pat[:-2] or st["namespace"].startswith(pat[:-1]):
                return False
        elif st["namespace"] == pat:
            return False
    return st["privacy"] != "private" and st["namespace"].split("/")[0] != "life"


def _bridge(conn, cfg, st, mem_id, it, typ, sub, importance, trust, ev_ids, confidence, gi, now, res) -> None:
    h = M.text_hash(it.text)
    if conn.execute("SELECT 1 FROM tombstone WHERE namespace='life' AND rejected_hash=?", (h,)).fetchone():
        return                                   # the owner corrected or erased this statement in life: never re-bridge it
    dup = conn.execute("SELECT mem_id FROM memory WHERE namespace='life' AND text_hash=? AND status IN ('active','tentative') "
                       "LIMIT 1", (h,)).fetchone()
    if dup:
        M.reinforce(conn, dup["mem_id"], ev_ids)  # same fact said again from another namespace: one copy, more evidence
        return
    pairs = []
    for e in it.entities:
        eid = M.resolve_entity(conn, "life", e.name, e.kind, privacy="personal")
        if eid:
            pairs.append((eid, e.role))
    copy_id = M.insert_item(
        conn, namespace="life", type=typ, subtype=sub, text=it.text, verbatim=None, importance=importance,
        criticality=it.criticality, emotion_label=it.emotion_label, valence=it.valence, arousal=it.arousal,
        sensitivity=it.sensitivity, closure_status=it.closure_status, confidence=confidence, trust=trust,
        privacy="personal", valid_from=it.valid_from and _parse_date(it.valid_from)[0], status="active",
        stream_id=st["stream_id"], source_module=st["module"], bridged_from=mem_id, extractor=gi.extractor,
        cues=it.cues, run_id=gi.run_id, evidence=ev_ids, entities=pairs, tag_names=it.tags, recorded_at=now)
    res.bridged.append(copy_id)


# ---------------------------------------------------------------------------------------------- ledger ops
def _apply_op(conn, gi: GateInput, st, op, res: GateResult) -> None:
    evs = [gi.slice_map.get(e) for e in op.evidence]
    if any(e is None for e in evs):
        res.drop("op_evidence_unknown")
        return
    rows = _evidence_rows(conn, list(dict.fromkeys(evs)))
    usable = [r for r in rows if "injection_suspect" not in (r["flags"] or "").split(",")]
    if not usable:
        res.drop("op_injection_only")
        return
    best = M.best_trust([r["trust"] for r in usable])
    if best == "S3":
        res.drop("op_s3")
        return
    if op.op == "add_user_priority" and best != "S0":
        res.drop("op_needs_s0")
        return
    if op.op == "set_task_status" and op.status in ("done", "abandoned") and M.trust_rank(best) > 1:
        res.drop("op_status_needs_s0_s1")
        return
    d = {"op": op.op, "text": op.text, "step_id": op.step_id}
    if op.op == "set_task_status":
        d["status"] = {"planned": "planned", "in_progress": "in_progress", "blocked": "blocked", "done": "done",
                       "abandoned": "abandoned"}.get(op.status or "", op.status)
    try:
        taskled.apply_op(conn, st["task_id"], {k: v for k, v in d.items() if v is not None}, actor="observer",
                         trust=best, event_id=evs[0], run_id=gi.run_id)
        res.ops_applied += 1
    except ApiError:
        res.drop("op_rejected")
