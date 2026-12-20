"""Observer output schema (plan 12.5): hand-written flat JSON Schema + Pydantic validation + lenient normalisation."""
from __future__ import annotations

import copy
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

PROMPT_VERSION = "p1.1"

TYPES = ("fact", "event", "procedure", "plan", "personal")
SUBTYPES = ("decision", "constraint", "preference", "user_priority", "system_fact", "world_fact", "user_fact",
            "correction", "attempt", "failure", "success", "milestone", "session_event", "life_event",
            "conversation_event", "procedure", "lesson", "plan_step", "commitment", "next_step", "goal",
            "emotional_event", "relationship", "support_experience", "boundary", "user_state", "autobiographical")
SUBTYPE_TYPE = {
    **{s: "fact" for s in ("decision", "constraint", "preference", "user_priority", "system_fact", "world_fact",
                           "user_fact", "correction")},
    **{s: "event" for s in ("attempt", "failure", "success", "milestone", "session_event", "life_event",
                            "conversation_event")},
    **{s: "procedure" for s in ("procedure", "lesson")},
    **{s: "plan" for s in ("plan_step", "commitment", "next_step", "goal")},
    **{s: "personal" for s in ("emotional_event", "relationship", "support_experience", "boundary", "user_state",
                               "autobiographical")},
}
ENTITY_KINDS = ("person", "project", "module", "file", "concept", "place", "service", "org", "routine", "site",
                "tool", "event", "other")
EMOTIONS = ("joy", "sadness", "anger", "fear", "anxiety", "tiredness", "loneliness", "pride", "love", "frustration",
            "relief", "shame", "hope", "neutral")
OPS = ("set_task_status", "set_current_step", "add_plan_step", "complete_plan_step", "drop_plan_step", "add_todo",
       "complete_todo", "add_blocker", "resolve_blocker", "add_next_step", "add_user_priority", "set_intent")
STEP_STATUSES = ("planned", "in_progress", "blocked", "done", "abandoned")


class Ent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=80)
    kind: Literal[ENTITY_KINDS]  # type: ignore[valid-type]
    role: Literal["subject", "object", "mention"]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal[TYPES]  # type: ignore[valid-type]
    subtype: Literal[SUBTYPES]  # type: ignore[valid-type]
    text: str = Field(min_length=8, max_length=400)
    verbatim: Optional[str] = Field(max_length=1000)
    subject: Optional[str] = Field(max_length=80)
    predicate: Optional[str] = Field(max_length=60)
    object: Optional[str] = Field(max_length=200)
    entities: list[Ent] = Field(max_length=6)
    importance: float = Field(ge=0, le=1)
    criticality: float = Field(ge=0, le=1)
    emotion_label: Optional[Literal[EMOTIONS]]  # type: ignore[valid-type]
    valence: Optional[float] = Field(ge=-1, le=1)
    arousal: Optional[float] = Field(ge=0, le=1)
    sensitivity: Literal["normal", "sensitive", "high"]
    closure_status: Optional[Literal["open", "ongoing", "resolved", "do_not_raise"]]
    valid_from: Optional[str] = Field(max_length=30)
    referenced_date: Optional[str] = Field(max_length=30)
    about_user_life: bool
    tentative: bool
    supersedes: list[str] = Field(max_length=3)
    tags: list[str] = Field(max_length=4)
    cues: list[str] = Field(max_length=2)
    evidence: list[str] = Field(min_length=1, max_length=12)

    @field_validator("supersedes")
    @classmethod
    def _sup(cls, v):
        import re
        if any(not re.fullmatch(r"o[0-9]+", x) for x in v):
            raise ValueError("supersedes ids must look like o<digits>")
        return v

    @field_validator("evidence")
    @classmethod
    def _ev(cls, v):
        import re
        if any(not re.fullmatch(r"e[0-9]+", x) for x in v):
            raise ValueError("evidence ids must look like e<digits>")
        return v


class LedgerOp(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal[OPS]  # type: ignore[valid-type]
    text: Optional[str] = Field(max_length=300)
    step_id: Optional[str] = Field(max_length=20)
    status: Optional[Literal[STEP_STATUSES]]  # type: ignore[valid-type]
    evidence: list[str] = Field(min_length=1, max_length=8)


class TagProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str = Field(max_length=60)
    parent: str = Field(max_length=60)
    description: str = Field(max_length=160)


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    noop: bool
    stream_gist: str = Field(max_length=300)
    items: list[Item] = Field(max_length=25)
    ledger_ops: list[LedgerOp] = Field(max_length=15)
    tag_proposals: list[TagProposal] = Field(max_length=3)


# ------------------------------------------------------------------ JSON Schema sent to the model
_NULLABLE = {"verbatim": "string", "subject": "string", "predicate": "string", "object": "string",
             "valid_from": "string", "referenced_date": "string"}


def json_schema(*, nullable_enum_fallback: bool = False) -> dict:
    """Flat schema for Ollama `format` / cloud `response_format`. With the fallback, nullable enums become plain
    ["string","null"] (use if the grammar engine rejects `enum` containing null; validation stays in Pydantic)."""
    s = lambda **kw: kw  # noqa: E731
    ent = {"type": "object", "additionalProperties": False, "required": ["name", "kind", "role"],
           "properties": {"name": s(type="string", maxLength=80), "kind": s(enum=list(ENTITY_KINDS)),
                          "role": s(enum=["subject", "object", "mention"])}}
    emo = ({"type": ["string", "null"]} if nullable_enum_fallback
           else {"type": ["string", "null"], "enum": [None, *EMOTIONS]})
    clo = ({"type": ["string", "null"]} if nullable_enum_fallback
           else {"type": ["string", "null"], "enum": [None, "open", "ongoing", "resolved", "do_not_raise"]})
    sta = ({"type": ["string", "null"]} if nullable_enum_fallback
           else {"type": ["string", "null"], "enum": [None, *STEP_STATUSES]})
    item_props = {
        "type": {"enum": list(TYPES)}, "subtype": {"enum": list(SUBTYPES)},
        "text": {"type": "string", "minLength": 8, "maxLength": 400},
        "verbatim": {"type": ["string", "null"], "maxLength": 1000},
        "subject": {"type": ["string", "null"], "maxLength": 80},
        "predicate": {"type": ["string", "null"], "maxLength": 60},
        "object": {"type": ["string", "null"], "maxLength": 200},
        "entities": {"type": "array", "maxItems": 6, "items": ent},
        "importance": {"type": "number", "minimum": 0, "maximum": 1},
        "criticality": {"type": "number", "minimum": 0, "maximum": 1},
        "emotion_label": emo,
        "valence": {"type": ["number", "null"], "minimum": -1, "maximum": 1},
        "arousal": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
        "sensitivity": {"enum": ["normal", "sensitive", "high"]},
        "closure_status": clo,
        "valid_from": {"type": ["string", "null"], "maxLength": 30},
        "referenced_date": {"type": ["string", "null"], "maxLength": 30},
        "about_user_life": {"type": "boolean"}, "tentative": {"type": "boolean"},
        "supersedes": {"type": "array", "maxItems": 3, "items": {"type": "string", "pattern": "^o[0-9]+$"}},
        "tags": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 60}},
        "cues": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 80}},
        "evidence": {"type": "array", "minItems": 1, "maxItems": 12,
                     "items": {"type": "string", "pattern": "^e[0-9]+$"}},
    }
    op_props = {"op": {"enum": list(OPS)}, "text": {"type": ["string", "null"], "maxLength": 300},
                "step_id": {"type": ["string", "null"], "maxLength": 20}, "status": sta,
                "evidence": {"type": "array", "minItems": 1, "maxItems": 8,
                             "items": {"type": "string", "pattern": "^e[0-9]+$"}}}
    return {
        "type": "object", "additionalProperties": False,
        "required": ["noop", "items", "ledger_ops", "tag_proposals", "stream_gist"],
        "properties": {
            "noop": {"type": "boolean"}, "stream_gist": {"type": "string", "maxLength": 300},
            "items": {"type": "array", "maxItems": 25, "items": {
                "type": "object", "additionalProperties": False, "required": list(item_props), "properties": item_props}},
            "ledger_ops": {"type": "array", "maxItems": 15, "items": {
                "type": "object", "additionalProperties": False, "required": list(op_props), "properties": op_props}},
            "tag_proposals": {"type": "array", "maxItems": 3, "items": {
                "type": "object", "additionalProperties": False, "required": ["tag", "parent", "description"],
                "properties": {"tag": {"type": "string", "maxLength": 60}, "parent": {"type": "string", "maxLength": 60},
                               "description": {"type": "string", "maxLength": 160}}}},
        },
    }


# ------------------------------------------------------------------ lenient normalisation + validation
_ITEM_DEFAULTS = {"verbatim": None, "subject": None, "predicate": None, "object": None, "entities": [],
                  "criticality": 0.0, "emotion_label": None, "valence": None, "arousal": None,
                  "sensitivity": "normal", "closure_status": None, "valid_from": None, "referenced_date": None,
                  "about_user_life": False, "tentative": False, "supersedes": [], "tags": [], "cues": []}
_OP_DEFAULTS = {"text": None, "step_id": None, "status": None}


def normalize_raw(obj: dict) -> dict:
    """Small models omit nullable keys. Fill ONLY keys whose absence has an unambiguous meaning (null/empty/default);
    required content (text, evidence, importance, type, subtype) is never invented."""
    if not isinstance(obj, dict):
        return obj
    o = copy.deepcopy(obj)
    o.setdefault("noop", not o.get("items"))
    o.setdefault("stream_gist", "")
    for k in ("items", "ledger_ops", "tag_proposals"):
        o.setdefault(k, [])
    o["stream_gist"] = (o.get("stream_gist") or "")[:300]
    for it in o["items"] if isinstance(o["items"], list) else []:
        if isinstance(it, dict):
            for k, v in _ITEM_DEFAULTS.items():
                it.setdefault(k, copy.deepcopy(v))
    for op in o["ledger_ops"] if isinstance(o["ledger_ops"], list) else []:
        if isinstance(op, dict):
            for k, v in _OP_DEFAULTS.items():
                op.setdefault(k, v)
    return o


class SchemaError(ValueError):
    pass


def validate(obj: dict) -> Observation:
    try:
        return Observation.model_validate(normalize_raw(obj))
    except ValidationError as e:
        raise SchemaError(str(e)[:600]) from e
