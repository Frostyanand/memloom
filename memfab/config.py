"""Configuration: defaults < workspace/config.toml < MEMFAB_<SECTION>__<KEY> env (plan section 7)."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator


class ConfigError(Exception):
    pass


class _S(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Server(_S):
    host: str = "127.0.0.1"
    port: int = 11442
    durability: Literal["fsync", "flush"] = "fsync"

    @field_validator("host")
    @classmethod
    def _loopback(cls, v: str) -> str:
        if v not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("server.host must be a loopback address (never 0.0.0.0)")
        return v


class PathsCfg(_S):
    fabric_root: str = "auto"
    workspace: str = "auto"
    uv: str = "auto"


class Core(_S):
    url: str = "http://127.0.0.1:11440"
    enabled: bool = True
    lease_priority_gear1: int = 15
    lease_priority_gear2: int = 20
    heartbeat_sec: int = 10
    ollama_url: str = ""
    standalone_gpu: bool = False


class Cloud(_S):
    router_url: str = "auto"
    slug: str = "memory_extract"
    fallback_slug: str = "chat"
    enabled: bool = True
    allowed_job_kinds: list[str] = []
    upgrade_on_cloud: bool = False        # normal-privacy upgrade jobs may run at Gear 3 only when the owner opts in
    timeout_sec: int = 120


class Gear2(_S):
    idle_hold_sec: int = 120              # the idle predicate must hold this long before a Gear-2 job starts
    vram_margin_mb: int = 500
    model_vram_mb: int = 5000             # estimate for observer_gear2 (4B q4 + 16K ctx); Core re-checks on acquire
    require_full_gpu: bool = True         # DeltaNet models degrade badly when split between GPU and CPU
    stop_poll_sec: float = 0.5
    release_deadline_sec: float = 2.0
    gpu_idle_release_sec: int = 30        # the GPU lease is handed back this long after the last Gear-2 job
    backlog_tokens_for_observe: int = 20000   # observe jobs use Gear 2 (when available) only above this backlog


class Upgrade(_S):
    max_per_night: int = 20
    min_gap_sec: int = 0


class Models(_S):
    observer_gear1: str = "qwen3.5:2b"
    observer_gear2: str = "qwen3.5:4b"
    observer_gear2_large: str = "qwen3.5:9b"
    sleep_gear2: str = ""          # empty = the Gear-2 observer model
    gear1_num_ctx: int = 8192
    gear2_num_ctx: int = 16384
    gear1_threads: str | int = "auto"
    embedder: str = "auto"
    embed_dim: int = 0  # 0 = take the dimension from the loaded embedder
    reranker: str = "ms-marco-MiniLM-L-6-v2-int8"
    tokenizer: str = "qwen"


class Observer(_S):
    trigger_tokens: int = 4000
    max_slice_tokens_gear1: int = 6000
    max_slice_tokens_gear2: int = 12000
    recent_obs_in_prompt: int = 20
    include_thinking: bool = False
    buddy_trigger_turns: int = 6
    max_attempts_local: int = 2
    min_grounding: float = 0.6        # share of an item's content words that must appear in the slice it was read from (0 = off)


class Worker(_S):
    spawn: bool = True
    idle_exit_sec: int = 300
    poll_sec: float = 2.0
    cpu_busy_pct: float = 85.0
    cpu_busy_sec: float = 30.0
    cpu_resume_pct: float = 60.0
    cpu_resume_sec: float = 60.0
    lease_idle_release_sec: int = 120
    lease_refused_backoff_sec: int = 30


class Retrieval(_S):
    rrf_k: int = 60
    channel_top_k: int = 50
    fused_top_k: int = 60
    rerank_top_k: int = 30
    rerank_default: bool = False
    buddy_rerank: str = "auto"
    min_final_score: float = 0.35
    budget_default: int = 2000
    budget_local_agent: int = 2500
    budget_cloud_agent: int = 6000
    budget_buddy: int = 1500
    budget_master_brief: int = 1500
    token_safety_margin: float = 0.10


class Retention(_S):
    durable_half_life: float = 730
    durable_floor: float = 0.5
    project_active_half_life: float = 180
    project_active_floor: float = 0.2
    project_closed_half_life: float = 30
    project_closed_floor: float = 0.05
    operational_half_life: float = 14
    operational_floor: float = 0.02
    ephemeral_half_life: float = 3
    ephemeral_floor: float = 0.01


class Bridge(_S):
    enabled: bool = True
    source_kinds: list[str] = []
    source_namespaces_excluded: list[str] = []
    per_module_overrides: dict[str, bool] = {}


class Sleep(_S):
    night_window: str = "01:30-06:00"
    idle_minutes: int = 10
    max_invalidation_ratio: float = 0.15
    circuit_breaker_errors: int = 3
    corroboration_sessions: int = 2
    enabled: bool = True
    auto_start: bool = True
    dedupe_cosine: float = 0.85
    max_units_per_job: int = 30
    fidelity_sample_pct: float = 2.0
    views_auto_apply: bool = False
    backup_keep_daily: int = 7
    backup_keep_weekly: int = 4
    backup_keep_monthly: int = 12
    raw_compress_after_days: int = 90


class Buddy(_S):
    auto_unlock: bool = True
    hot_sessions: int = 10
    prefetch_ttl_sec: int = 10
    vault_passphrase: bool = False


class TimeCfg(_S):
    timezone: str = "auto"


class Ui(_S):
    enabled: bool = True
    session_hours: int = 12


class Config(_S):
    server: Server = Server()
    paths: PathsCfg = PathsCfg()
    core: Core = Core()
    cloud: Cloud = Cloud()
    gear2: Gear2 = Gear2()
    upgrade: Upgrade = Upgrade()
    models: Models = Models()
    observer: Observer = Observer()
    worker: Worker = Worker()
    retrieval: Retrieval = Retrieval()
    retention: Retention = Retention()
    bridge: Bridge = Bridge()
    sleep: Sleep = Sleep()
    buddy: Buddy = Buddy()
    time: TimeCfg = TimeCfg()
    ui: Ui = Ui()


DEFAULT_TOML = Path(__file__).with_name("default_config.toml")


def _deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _coerce(raw: str) -> Any:
    low = raw.strip().lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    if raw.strip().startswith(("[", "{")):
        try:
            return tomllib.loads(f"x = {raw}")["x"]
        except Exception:
            pass
    return raw


def _env_overrides(env: Mapping[str, str]) -> dict:
    out: dict = {}
    for k, v in env.items():
        if not k.startswith("MEMFAB_") or "__" not in k:
            continue
        section, _, key = k[len("MEMFAB_"):].partition("__")
        out.setdefault(section.lower(), {})[key.lower()] = _coerce(v)
    return out


def load_config(workspace: Path | None, env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    try:
        data = tomllib.loads(DEFAULT_TOML.read_text(encoding="utf-8"))
        if workspace is not None:
            f = Path(workspace) / "config.toml"
            if f.is_file():
                data = _deep_merge(data, tomllib.loads(f.read_text(encoding="utf-8")))
        data = _deep_merge(data, _env_overrides(env))
        return Config.model_validate(data)
    except (ValidationError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(str(e)) from e
