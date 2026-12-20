"""Pydantic request models (documented in /openapi.json)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _M(BaseModel):
    model_config = ConfigDict(extra="allow")


class StreamOpen(_M):
    namespace: str
    kind: str
    task_id: str | None = None
    routine_id: str | None = None
    project_id: str | None = None
    title: str | None = None
    external_ref: str | None = None
    incognito: bool = False


class StreamClose(_M):
    status: Literal["closed", "abandoned"] = "closed"


class EventIn(_M):
    stream_id: str | None = None
    stream: dict | None = None
    idem_key: str | None = None
    ts: str | None = None
    role: str
    kind: str = "message"
    content: str = ""
    meta: dict[str, Any] | None = None


class EventBatch(_M):
    events: list[EventIn] = Field(max_length=500)


class PlanItem(_M):
    title: str


class TaskCreate(_M):
    task_id: str | None = None
    namespace: str
    title: str
    intent: str | None = None
    plan: list[PlanItem | str] | None = None
    project_id: str | None = None
    owner_module: str | None = None


class TaskOp(_M):
    op: str
    text: str | None = None
    step_id: str | None = None
    item_id: str | None = None
    status: str | None = None


class TaskPatch(_M):
    ops: list[TaskOp]
    origin: str | None = None


class Checkpoint(_M):
    stream_id: str | None = None
    note: str | None = None
    next_step: str | None = None


class Handoff(_M):
    from_module: str | None = None
    to_module: str
    note: str | None = None


class RoutineCreate(_M):
    routine_id: str
    title: str | None = None
    schedule: str | None = None
    global_instructions: str | None = None


class RunStart(_M):
    budget: int | None = None


class RunFinish(_M):
    status: Literal["ok", "partial", "failed"] = "ok"
    cursor: dict[str, Any] = {}
    carry_over: list[Any] = []
    summary: str | None = None


class ContextReq(_M):
    intent: Literal["resume_task", "routine_start", "master_brief"]
    task_id: str | None = None
    routine_id: str | None = None
    stream_id: str | None = None
    budget: int | None = None
    scopes: list[str] | None = None


class RecallReq(_M):
    query: str
    scopes: list[str] | None = None
    budget: int | None = None
    types: list[str] | None = None
    subtypes: list[str] | None = None
    time_range: dict | None = None
    include_cold: bool = False
    historical: bool | None = None


class BlockPut(_M):
    text: str


class ClientIssue(_M):
    client_id: str
    read: list[str] = []
    write: list[str] = []
    user_facing: bool = False
    can_admin: bool = False


class MemoryIn(_M):
    namespace: str
    subtype: str
    text: str
    type: str | None = None
    verbatim: str | None = None
    entities: list[dict] | None = None
    tags: list[str] | None = None
    importance: float = 0.8
    origin: str | None = None
    share_to_life: bool = False
    task_id: str | None = None
    project_id: str | None = None
    cues: list[str] | None = None
    sensitivity: str = "normal"
    closure_status: str | None = None


class MemoryCorrect(_M):
    new_text: str
    reason: str | None = None


class Closure(_M):
    closure_status: str


class BuddyTurn(_M):
    text: str = ""
    session_id: str | None = None
    budget: int | None = None
    include_cold: bool = False


class BuddyPrefetch(_M):
    partial_text: str = ""
    session_id: str | None = None


class VaultInit(_M):
    recovery_passphrase: str


class Feedback(_M):
    session_id: str | None = None
    intent: str = "recall"
    used: list[str] = []
    mentioned: list[str] = []
