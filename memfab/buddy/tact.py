"""Deterministic tact gate (plan 18.4 step 5, v1). Decides, for every retrieved memory, whether the companion may bring it
up (MENTION_OK), may only let it shape tone (SILENT), or must not see it at all (EXCLUDE). No model is involved."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

EXCLUDE, SILENT, MENTION_OK = "EXCLUDE", "SILENT", "MENTION_OK"

DO_NOT_RAISE_COS = 0.6        # the user touched a do_not_raise topic themselves
HIGH_SENS_COS = 0.55          # the user opened a high-sensitivity topic themselves
RECENT_MENTION_TURNS = 3
RECENT_MENTION_HOURS = 24
MENTION_MIN_COS = 0.45        # below this, and with no named entity, a memory may colour tone but is never brought up
MOOD_NEG = -0.2
MOOD_POS = 0.3


@dataclass
class Ctx:
    text: str
    vec: np.ndarray | None
    valence: float | None                      # the user's current mood (classified), None when unknown
    entity_names: set[str] = field(default_factory=set)       # lower-cased entities named in the message
    recent_mention_ids: set[str] = field(default_factory=set)  # mentioned in this session within the last 3 turns
    now_iso: str = ""


@dataclass
class Verdict:
    mem_id: str
    usage: str
    why: list[str]
    score: float


def _entity_hit(ctx: Ctx, item_entities: set[str], text: str) -> bool:
    if not ctx.entity_names:
        return False
    low = (text or "").lower()
    return bool(ctx.entity_names & item_entities) or any(n in low for n in ctx.entity_names)


def _hours_since(a_iso: str, b_iso: str) -> float | None:
    from memfab import timeutil

    try:
        return (timeutil.parse_iso(b_iso) - timeutil.parse_iso(a_iso)).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001
        return None


def judge(ctx: Ctx, row: dict, score: float, cos: float | None, item_entities: set[str]) -> Verdict:
    """One item. `cos` is cosine(message, item) or None when no vectors exist."""
    why: list[str] = []
    c = cos if cos is not None else 0.0
    hit = _entity_hit(ctx, item_entities, row.get("text") or "")
    if hit:
        why.append("entity:" + ",".join(sorted(ctx.entity_names & item_entities)) if ctx.entity_names & item_entities else "entity")
    closure, sens = row.get("closure_status"), row.get("sensitivity") or "normal"

    if closure == "do_not_raise" and not hit and c < DO_NOT_RAISE_COS:
        return Verdict(row["mem_id"], EXCLUDE, ["do_not_raise"], score)
    if sens == "high" and not hit and c < HIGH_SENS_COS:
        return Verdict(row["mem_id"], EXCLUDE, ["high_sensitivity_not_opened"], score)

    silent: list[str] = []
    if sens in ("sensitive", "high"):
        silent.append("sensitive")
    if row["mem_id"] in ctx.recent_mention_ids:
        silent.append("mentioned_last_3_turns")
    elif row.get("last_mentioned_at") and ctx.now_iso:
        h = _hours_since(row["last_mentioned_at"], ctx.now_iso)
        if h is not None and 0 <= h < RECENT_MENTION_HOURS:
            silent.append("mentioned_within_24h")
    iv, mv = row.get("valence"), ctx.valence
    if iv is not None and mv is not None and ((mv < MOOD_NEG and iv > MOOD_POS) or (mv > 0.2 and iv < -MOOD_POS)):
        silent.append("mood_mismatch")
    if not hit and c < MENTION_MIN_COS:
        silent.append("low_relevance")
    if silent:
        return Verdict(row["mem_id"], SILENT, why + silent, score)
    return Verdict(row["mem_id"], MENTION_OK, why, score)


def apply(ctx: Ctx, items: list[tuple[dict, float, float | None, set[str]]]) -> list[Verdict]:
    return apply_all(ctx, items)[0]


def apply_all(ctx: Ctx, items: list[tuple[dict, float, float | None, set[str]]]) -> tuple[list[Verdict], list[Verdict]]:
    """items: (row, score, cos, entity_names). Returns (kept, excluded): kept are best first with at most one MENTION_OK (the
    highest score), every other would-be mention becomes SILENT; excluded carry only ids and reasons, never text."""
    out = [judge(ctx, r, s, c, e) for r, s, c, e in items]
    excluded = [v for v in out if v.usage == EXCLUDE]
    kept = sorted((v for v in out if v.usage != EXCLUDE), key=lambda v: -v.score)
    seen = False
    for v in kept:
        if v.usage == MENTION_OK:
            if seen:
                v.usage, v.why = SILENT, v.why + ["one_mention_per_turn"]
            seen = True
    return kept, excluded
