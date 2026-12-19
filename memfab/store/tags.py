"""Tag taxonomy: seed, alias mapping, proposals (plan 27.4, 12.6 step 16)."""
from __future__ import annotations

import sqlite3

from memfab import timeutil

SEED = """tech, tech/python, tech/csharp, tech/dotnet, tech/typescript, tech/sqlite, tech/vector-search, tech/llm,
tech/llm/local, tech/llm/cloud, tech/gpu, tech/gpu/cuda, tech/windows, tech/git, tech/testing, tech/performance,
tech/security, tech/networking, tech/build, tech/dependencies, tech/api, tech/ui, tech/audio, tech/browser-automation,
project, project/jarvis, project/jarvis/core, project/jarvis/cloud-router, project/jarvis/dev-kit,
project/jarvis/audio-engine, project/jarvis/cli-bridge, project/jarvis/memory-fabric, project/jarvis/master,
project/jarvis/buddy,
ops, ops/schedule, ops/github, ops/email, ops/web, ops/monitoring,
work, work/planning, work/decision, work/deadline, work/meeting,
life, life/family, life/friends, life/relationships, life/health, life/education, life/career, life/home,
life/travel, life/hobbies, life/finance, life/milestones, life/childhood,
emotion, emotion/stress, emotion/joy, emotion/grief, emotion/anxiety, emotion/loneliness, emotion/pride,
meta, meta/preferences, meta/rules, meta/communication-style"""

SEED_TAGS = [t.strip() for t in SEED.replace("\n", " ").split(",") if t.strip()]


def parent_of(tag: str) -> str | None:
    return tag.rsplit("/", 1)[0] if "/" in tag else None


def seed_tags(conn: sqlite3.Connection) -> int:
    """Idempotent. Parents are always inserted before children (SEED is in hierarchical order)."""
    now = timeutil.now_iso()
    n = 0
    for t in SEED_TAGS:
        cur = conn.execute("INSERT OR IGNORE INTO tag(tag, parent, description, usage, status, created_at) "
                           "VALUES (?,?,NULL,0,'active',?)", (t, parent_of(t), now))
        n += cur.rowcount
    return n


def resolve(conn: sqlite3.Connection, name: str) -> str | None:
    """Map a model-supplied tag through aliases; returns an ACTIVE tag or None (unknown tags are dropped)."""
    name = name.strip().lower().replace(" ", "-")
    row = conn.execute("SELECT tag FROM tag WHERE tag=? AND status='active'", (name,)).fetchone()
    if row:
        return row["tag"]
    row = conn.execute("SELECT t.tag FROM tag_alias a JOIN tag t ON t.tag=a.tag WHERE a.alias=? AND t.status='active'",
                       (name,)).fetchone()
    return row["tag"] if row else None


def attach(conn: sqlite3.Connection, mem_id: str, names: list[str]) -> tuple[list[str], int]:
    """Attach resolvable tags; return (attached, dropped_count)."""
    out, dropped = [], 0
    for n in names:
        t = resolve(conn, n)
        if t is None:
            dropped += 1
            continue
        if t in out:
            continue
        conn.execute("INSERT OR IGNORE INTO mem_tag(mem_id, tag) VALUES (?,?)", (mem_id, t))
        conn.execute("UPDATE tag SET usage=usage+1 WHERE tag=?", (t,))
        out.append(t)
    return out, dropped


def propose(conn: sqlite3.Connection, tag: str, parent: str, description: str | None) -> bool:
    """A proposal needs an existing ACTIVE parent and must not exist yet (or be an alias)."""
    tag = tag.strip().lower().replace(" ", "-")
    if not tag or resolve(conn, tag):
        return False
    if conn.execute("SELECT 1 FROM tag WHERE tag=?", (tag,)).fetchone():
        # proposed again by another observation: `usage` counts proposals, `sleep_tags` accepts at >= 3
        conn.execute("UPDATE tag SET usage=usage+1 WHERE tag=? AND status='proposed'", (tag,))
        return False
    p = resolve(conn, parent)
    if p is None:
        return False
    conn.execute("INSERT INTO tag(tag, parent, description, usage, status, created_at) VALUES (?,?,?,1,'proposed',?)",
                 (tag, p, (description or "")[:160], timeutil.now_iso()))
    return True


def top_tags(conn: sqlite3.Connection, n_ns: int = 50, n_global: int = 20, namespace_root: str | None = None) -> list[str]:
    """Allowed-tag list for the observer prompt: top by usage within the namespace root, plus global top."""
    out: list[str] = []
    if namespace_root:
        rows = conn.execute("SELECT mt.tag, COUNT(*) c FROM mem_tag mt JOIN memory m ON m.mem_id=mt.mem_id "
                            "JOIN tag t ON t.tag=mt.tag AND t.status='active' WHERE m.namespace=? OR m.namespace LIKE ? "
                            "GROUP BY mt.tag ORDER BY c DESC LIMIT ?", (namespace_root, namespace_root + "/%", n_ns))
        out += [r["tag"] for r in rows]
    for r in conn.execute("SELECT tag FROM tag WHERE status='active' ORDER BY usage DESC, tag LIMIT ?", (n_ns + n_global,)):
        if r["tag"] not in out:
            out.append(r["tag"])
        if len(out) >= n_ns + n_global:
            break
    return out
