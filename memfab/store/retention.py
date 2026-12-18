"""Retention classes, decay and static salience (plan 17)."""
from __future__ import annotations

import math
from datetime import datetime

from memfab import timeutil

CORE_SUBTYPES = {"autobiographical", "relationship", "boundary"}
DURABLE_SUBTYPES = {"emotional_event", "support_experience", "life_event", "user_fact", "preference", "correction",
                    "procedure", "lesson", "goal"}
USER_DECISION_SUBTYPES = {"decision", "constraint", "user_priority"}
PROJECT_SUBTYPES = USER_DECISION_SUBTYPES | {"plan_step", "next_step", "attempt", "failure", "success", "milestone",
                                              "system_fact", "world_fact"}
OPERATIONAL_SUBTYPES = {"session_event", "conversation_event", "user_state"}


def classify(subtype: str, *, importance: float, arousal: float | None = None, sensitivity: str = "normal",
             namespace: str = "", closure_status: str | None = None, pinned: bool = False) -> str:
    """First match wins (plan 17.1)."""
    root = namespace.split("/")[0]
    arousal = arousal or 0.0
    if pinned or subtype in CORE_SUBTYPES or sensitivity == "high":
        return "core"
    if subtype == "emotional_event" and (arousal >= 0.6 or importance >= 0.8):
        return "core"
    if subtype in DURABLE_SUBTYPES:
        return "durable"
    if subtype == "commitment" and closure_status != "resolved":
        return "durable"
    if subtype == "user_state" and importance >= 0.7:
        return "durable"
    if subtype in USER_DECISION_SUBTYPES and (root == "user" or root == "master"):
        return "durable"
    if subtype in PROJECT_SUBTYPES:
        return "project"
    if subtype in OPERATIONAL_SUBTYPES or subtype == "commitment":
        return "operational"
    if importance < 0.4:
        return "ephemeral"
    return "operational"


def half_life_floor(cls: str, cfg, *, project_open: bool = True) -> tuple[float, float]:
    r = cfg.retention
    if cls == "durable":
        return r.durable_half_life, r.durable_floor
    if cls == "project":
        return ((r.project_active_half_life, r.project_active_floor) if project_open
                else (r.project_closed_half_life, r.project_closed_floor))
    if cls == "operational":
        return r.operational_half_life, r.operational_floor
    return r.ephemeral_half_life, r.ephemeral_floor


def decay(age_days: float, cls: str, cfg, *, project_open: bool = True) -> float:
    if cls == "core":
        return 1.0
    hl, floor = half_life_floor(cls, cfg, project_open=project_open)
    return max(floor, 0.5 ** (max(age_days, 0.0) / hl))


def age_days(recorded_at: str, last_used_at: str | None, now: datetime) -> float:
    t = timeutil.parse_iso(recorded_at)
    if last_used_at:
        t = max(t, timeutil.parse_iso(last_used_at))
    return max(0.0, (now - t).total_seconds() / 86400.0)


def reinforce_factor(use_count: int) -> float:
    return 1.0 + 0.15 * math.log(1 + max(0, use_count))


def static_salience(importance: float, cls: str, age: float, use_count: int, cfg, *, project_open: bool = True) -> float:
    return (0.5 + importance) * decay(age, cls, cfg, project_open=project_open) * reinforce_factor(use_count)


def tier_for(static: float, cls: str, importance: float, *, pinned: bool, used_last_30d: bool) -> str:
    """Plan 17.3. `core` never goes below warm."""
    if pinned or (cls == "core" and importance >= 0.9):
        return "pinned"
    if static >= 0.30 or used_last_30d:
        return "hot"
    if static >= 0.05 or cls == "core":
        return "warm"
    return "cold"
