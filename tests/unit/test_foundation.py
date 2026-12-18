import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from memfab import config as cfgmod
from memfab import ids, paths, timeutil, tokens

pytestmark = pytest.mark.unit


# ---------- paths ----------
def test_fabric_mode_detected(tmp_path):
    fabric = tmp_path / "fab"
    (fabric / "core").mkdir(parents=True)
    mod = fabric / "modules" / "memory-subsystem"
    mod.mkdir(parents=True)
    p = paths.resolve(module_dir=mod, env={})
    assert p.mode == "fabric"
    assert p.fabric_root == fabric
    assert p.workspace == fabric / "workspaces" / "memory-fabric"
    assert p.uv == fabric / "core" / "toolchain" / "uv.exe"


def test_standalone_mode(tmp_path):
    mod = tmp_path / "solo"
    mod.mkdir()
    p = paths.resolve(module_dir=mod, env={})
    assert p.mode == "standalone"
    assert p.fabric_root is None
    assert p.workspace == mod / "workspace"


def test_workspace_env_override(tmp_path):
    mod = tmp_path / "solo"
    mod.mkdir()
    p = paths.resolve(module_dir=mod, env={"MEMFAB_WORKSPACE": str(tmp_path / "ws")})
    assert p.workspace == tmp_path / "ws"


# ---------- config ----------
def test_defaults_load():
    c = cfgmod.load_config(workspace=None, env={})
    assert c.server.port == 11442
    assert c.server.host == "127.0.0.1"
    assert c.retrieval.min_final_score == 0.35
    assert c.models.embed_dim == 0 and c.models.embedder == "auto"


def test_workspace_overrides_and_env_override(tmp_path):
    (tmp_path / "config.toml").write_text('[server]\nport = 12000\n[retrieval]\nrrf_k = 30\n')
    c = cfgmod.load_config(workspace=tmp_path, env={"MEMFAB_RETRIEVAL__RRF_K": "45"})
    assert c.server.port == 12000
    assert c.retrieval.rrf_k == 45  # env beats file


def test_invalid_config_refused(tmp_path):
    (tmp_path / "config.toml").write_text('[server]\nport = "abc"\n')
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.load_config(workspace=tmp_path, env={})


def test_unknown_key_refused(tmp_path):
    (tmp_path / "config.toml").write_text('[server]\nbogus = 1\n')
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.load_config(workspace=tmp_path, env={})


def test_server_host_must_be_loopback(tmp_path):
    (tmp_path / "config.toml").write_text('[server]\nhost = "0.0.0.0"\n')
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.load_config(workspace=tmp_path, env={})


# ---------- ids ----------
def test_ulid_sortable_and_unique():
    xs = [ids.ulid() for _ in range(2000)]
    assert len(set(xs)) == 2000
    assert xs == sorted(xs)
    assert all(len(x) == 26 for x in xs)


def test_ulid_time_ordering_with_clock():
    a = ids.ulid(ts_ms=1_000)
    b = ids.ulid(ts_ms=2_000)
    assert a < b


def test_prefixed_ids_and_short():
    e = ids.new_id("ev")
    assert e.startswith("ev_") and len(e) == 3 + 26
    assert ids.short_id(e) == e[-8:]
    assert ids.kind_of(e) == "ev"
    with pytest.raises(ValueError):
        ids.new_id("zz")


# ---------- timeutil ----------
def test_iso_format_millis_z():
    dt = datetime(2026, 12, 18, 9, 12, 44, 512000, tzinfo=timezone.utc)
    assert timeutil.iso(dt) == "2026-12-18T09:12:44.512Z"
    assert timeutil.parse_iso("2026-12-18T09:12:44.512Z") == dt
    assert timeutil.parse_iso("2026-12-18") == datetime(2026, 12, 18, tzinfo=timezone.utc)


def test_clock_override(frozen_clock):
    frozen_clock.set("2030-01-01T00:00:00.000Z")
    assert timeutil.now_iso() == "2030-01-01T00:00:00.000Z"
    frozen_clock.advance(days=2)
    assert timeutil.now_iso() == "2030-01-03T00:00:00.000Z"


NOW = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)  # a Friday
TZ = "UTC"

REL_CASES = [
    ("today", "2026-12-18", "2026-12-18"),
    ("yesterday", "2026-12-17", "2026-12-17"),
    ("tomorrow", "2026-12-19", "2026-12-19"),
    ("this week", "2026-12-14", "2026-12-20"),
    ("last week", "2026-12-07", "2026-12-13"),
    ("next week", "2026-12-21", "2026-12-27"),
    ("this month", "2026-12-01", "2026-12-31"),
    ("last month", "2026-11-01", "2026-11-30"),
    ("next month", "2027-01-01", "2027-01-31"),
    ("this year", "2026-01-01", "2026-12-31"),
    ("last year", "2025-01-01", "2025-12-31"),
    ("next year", "2027-01-01", "2027-12-31"),
    ("3 days ago", "2026-12-15", "2026-12-15"),
    ("1 day ago", "2026-12-17", "2026-12-17"),
    ("2 weeks ago", "2026-12-04", "2026-12-04"),
    ("2 months ago", "2026-10-18", "2026-10-18"),
    ("a week ago", "2026-12-11", "2026-12-11"),
    ("on monday", "2026-12-14", "2026-12-14"),
    ("last friday", "2026-12-11", "2026-12-11"),  # on a Friday -> previous Friday
    ("last tuesday", "2026-12-15", "2026-12-15"),
    ("next tuesday", "2026-12-22", "2026-12-22"),
    ("in november", "2026-11-01", "2026-11-30"),
    ("in november 2025", "2025-11-01", "2025-11-30"),
    ("back in march", "2026-03-01", "2026-03-31"),
    ("in february 2024", "2024-02-01", "2024-02-29"),
    ("on 2026-03-04", "2026-03-04", "2026-03-04"),
    ("since 2026-11-01", "2026-11-01", "2026-12-18"),
    ("before 2026-06-01", None, "2026-05-31"),
    ("after 2026-06-01", "2026-06-02", None),
    ("in 2024", "2024-01-01", "2024-12-31"),
    ("last night", "2026-12-17", "2026-12-17"),
    ("this morning", "2026-12-18", "2026-12-18"),
    ("2 years ago", "2024-12-18", "2024-12-18"),
    ("in december", "2026-12-01", "2026-12-31"),
    ("in january", "2026-01-01", "2026-01-31"),  # most recent past/current January
    ("last monday", "2026-12-14", "2026-12-14"),
    ("on wednesday", "2026-12-16", "2026-12-16"),
    ("past 7 days", "2026-12-11", "2026-12-18"),
    ("in the last 3 days", "2026-12-15", "2026-12-18"),
    ("last 2 weeks", "2026-12-04", "2026-12-18"),
]


@pytest.mark.parametrize("phrase,start,end", REL_CASES)
def test_parse_relative(phrase, start, end):
    r = timeutil.parse_relative(f"what happened {phrase}?", NOW, TZ)
    assert r is not None, phrase
    assert (r.start.isoformat() if r.start else None) == start, phrase
    assert (r.end.isoformat() if r.end else None) == end, phrase


def test_parse_relative_none():
    assert timeutil.parse_relative("explain the schema", NOW, TZ) is None


def test_timezone_edge_local_date():
    # 2026-12-18T02:00Z is still 2026-12-17 evening in America/Los_Angeles
    now = datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)
    r = timeutil.parse_relative("today", now, "America/Los_Angeles")
    assert r.start.isoformat() == "2026-12-17"


def test_month_boundary_days_ago():
    now = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)
    r = timeutil.parse_relative("5 days ago", now, "UTC")
    assert r.start.isoformat() == "2026-02-25"


def test_repeat_cue():
    assert timeutil.has_repeat_cue("She didn't call again")
    assert timeutil.has_repeat_cue("as usual, tired")
    assert not timeutil.has_repeat_cue("hello")


# ---------- tokens ----------
def test_token_count_monotonic_and_nonzero():
    assert tokens.count("") == 0
    a = tokens.count("hello world")
    b = tokens.count("hello world " * 50)
    assert 0 < a < b


def test_truncate_to_tokens():
    s = "word " * 1000
    t = tokens.truncate(s, 50)
    assert tokens.count(t) <= 50
