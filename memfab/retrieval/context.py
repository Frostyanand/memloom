"""Lookup packets built from ledgers + blocks + recent raw (plan 14.1, 14.6). Items (Phase 2) plug in later."""
from __future__ import annotations

import json
import sqlite3

from memfab import timeutil
from memfab.errors import invalid, not_found
from memfab.ledgers import routines as routled
from memfab.ledgers import tasks as taskled
from memfab.retrieval.pack import Section, assemble


def _hhmm(ts: str) -> str:
    return ts[11:16]


def _glyph(status: str) -> str:
    return {"done": "✓", "doing": "▶", "todo": "○", "dropped": "✗"}.get(status, "○")


def render_task_header(t: dict) -> tuple[str, list[str]]:
    plan = t["plan"]
    idx = next((i for i, s in enumerate(plan) if s["step_id"] == t["current_step"]), None)
    step_txt = f' · step {idx + 1}/{len(plan)} "{plan[idx]["title"]}"' if idx is not None else ""
    head = f"[TASK {t['task_id']} · {t['title']} · status {t['status']}{step_txt}]"
    lines = []
    if t.get("intent"):
        lines.append(f"  intent: {t['intent']}")
    if plan:
        lines.append("  plan: " + " | ".join(f"{s['step_id']} {_glyph(s['status'])} {s['title']}" for s in plan))
    by = {}
    for it in t["items"]:
        if it["status"] == "open":
            by.setdefault(it["kind"], []).append(it["text"])
    row = []
    for label, kind in (("todo", "todo"), ("blockers", "blocker"), ("next", "next_step"),
                        ("user priorities", "user_priority")):
        if by.get(kind):
            row.append(f"{label}: " + "; ".join(by[kind]))
    if row:
        lines.append("  " + "   ".join(row))
    return head, lines


def recent_events(conn: sqlite3.Connection, stream_ids: list[str], n: int = 10) -> list[str]:
    if not stream_ids:
        return []
    q = ",".join("?" * len(stream_ids))
    rows = conn.execute(f"SELECT ts, role, filtered_text, stream_id, seq FROM event_index WHERE stream_id IN ({q}) "
                        "AND filtered_text <> '' ORDER BY ts DESC, seq DESC LIMIT ?", (*stream_ids, n)).fetchall()
    out = []
    for r in reversed(rows):
        text = " ".join(r["filtered_text"].split())
        out.append(f"{_hhmm(r['ts'])} {r['role']}: {text[:220]}")
    return out


def resume_task(conn: sqlite3.Connection, task_id: str, *, stream_id: str | None, budget: int, margin: float,
                extra: dict | None = None) -> dict:
    t = taskled.get_task(conn, task_id)
    if t is None:
        raise not_found("task", task_id=task_id)
    streams = [r["stream_id"] for r in conn.execute(
        "SELECT stream_id FROM stream WHERE task_id=? ORDER BY opened_at", (task_id,))]
    if stream_id and stream_id not in streams:
        streams.append(stream_id)
    first = streams[0] if streams else None
    secs: list[Section] = []
    rules = conn.execute("SELECT text FROM block WHERE scope='global' AND label='user_rules'").fetchone()
    if rules and rules["text"].strip():
        secs.append(Section("rules", [rules["text"].strip()], priority=1, header="[RULES]", inline=True,
                            droppable=False))
    pre = conn.execute("SELECT text FROM block WHERE scope=? AND label='preamble'",
                       (f"preamble:{first}",)).fetchone() if first else None
    if pre and pre["text"].strip():
        secs.append(Section("preamble", ['"' + pre["text"].strip() + '"'], priority=2, header="[PREAMBLE]",
                            inline=True))
    head, lines = render_task_header(t)
    secs.append(Section("task", [head] + lines, priority=0, droppable=False))
    errs = [f"- {e['first_line']} (since {e['opened_at'][11:16]}, cmd {e['cmd_sig'] or '?'})"
            + (" — claimed fixed, unverified" if e["status"] == "resolved_claimed" else "") for e in t["open_errors"]]
    secs.append(Section("errors", errs, priority=1, header="[UNRESOLVED ERRORS]"))
    files = [f"- {f['path']} ({f['action']}" + (f"{' → ' + f['rename_to'] if f.get('rename_to') else ''}" if f['action'] == 'renamed' else "")
             + (f" @{f['git_head']}" if f.get("git_head") else "") + ")" for f in t["files"]]
    secs.append(Section("files", files, priority=3, header="[FILES TOUCHED]"))
    extra = extra or {}
    secs.append(Section("decisions", extra.get("decisions", []), priority=2, header="[DECISIONS]"))
    secs.append(Section("failures", extra.get("failures", []), priority=3, header="[FAILURES & LESSONS]"))
    secs.append(Section("recent", ["- " + x for x in recent_events(conn, streams[-3:], 10)], priority=4,
                        header="[RECENT]"))
    text, info = assemble(secs, budget, margin)
    return {"packet_text": text, "sections": {s.name: s.lines for s in secs if s.lines}, "info": info,
            "task": t, "items": extra.get("items", [])}


def routine_start(conn: sqlite3.Connection, routine_id: str, *, budget: int, margin: float, extra: dict | None = None) -> dict:
    r = routled.get_routine(conn, routine_id)
    if r is None:
        raise not_found("routine", routine_id=routine_id)
    secs: list[Section] = []
    if r.get("global_instructions"):
        secs.append(Section("instructions", [r["global_instructions"].strip()], priority=0,
                            header="[GLOBAL INSTRUCTIONS]", inline=True, droppable=False))
    if r.get("last_run_at"):
        gist = conn.execute("SELECT v FROM kv WHERE k LIKE ? ORDER BY k DESC LIMIT 1",
                            (f"gist:{r['last_run_stream_id']}:%",)).fetchone()
        txt = f"{r['last_run_at'][:16].replace('T', ' ')} · {r['last_status']}" + (f" · {gist['v']}" if gist else "")
        secs.append(Section("last_run", [txt], priority=1, header="[LAST RUN]", inline=True))
    else:
        secs.append(Section("last_run", ["first run"], priority=1, header="[LAST RUN]", inline=True))
    secs.append(Section("cursor", [json.dumps(r["cursor"], ensure_ascii=False)], priority=0, header="[CURSOR]",
                        inline=True, droppable=False))
    carry = [f"- {c['text']} (since {c['since']})" for c in r["carry_over"]]
    secs.append(Section("carry_over", carry, priority=1, header="[CARRY OVER]"))
    extra = extra or {}
    secs.append(Section("lessons", extra.get("lessons", []), priority=2, header="[ROUTINE LESSONS & PROCEDURES]"))
    rules = conn.execute("SELECT text FROM block WHERE scope='global' AND label='user_rules'").fetchone()
    prefs = ([rules["text"].strip()] if rules and rules["text"].strip() else []) + extra.get("prefs", [])
    secs.append(Section("prefs", prefs, priority=3, header="[RELEVANT PREFS]"))
    text, info = assemble(secs, budget, margin)
    return {"packet_text": text, "sections": {s.name: s.lines for s in secs if s.lines}, "info": info,
            "routine": r, "items": extra.get("items", [])}


def master_brief(conn: sqlite3.Connection, readable: callable, *, budget: int, margin: float, extra: dict | None = None) -> dict:
    """Open/blocked tasks, routine status, open review items (plan 14.6). `readable(ns)->bool` filters scope."""
    secs: list[Section] = []
    tasks = [t for t in conn.execute(
        "SELECT * FROM task WHERE status IN ('in_progress','blocked','planned') ORDER BY updated_at DESC LIMIT 30")
             if readable(t["namespace"])]
    lines = []
    for t in tasks:
        plan = json.loads(t["plan_json"] or "[]")
        idx = next((i for i, s in enumerate(plan) if s["step_id"] == t["current_step"]), None)
        step = f' · step {idx + 1}/{len(plan)} "{plan[idx]["title"]}"' if idx is not None else ""
        nerr = conn.execute("SELECT COUNT(*) c FROM open_error WHERE task_id=? AND status='open'",
                            (t["task_id"],)).fetchone()["c"]
        lines.append(f"- {t['title']} [{t['status']}] ({t['namespace']}, {t['task_id']}){step}"
                     + (f" · {nerr} open error(s)" if nerr else ""))
    secs.append(Section("tasks", lines, priority=1, header="[OPEN TASKS]"))
    rl = []
    for r in conn.execute("SELECT * FROM routine ORDER BY routine_id"):
        if readable(r["namespace"]):
            rl.append(f"- {r['title']} ({r['routine_id']}): last {r['last_status'] or 'never run'}"
                      + (f" at {r['last_run_at'][:16].replace('T', ' ')}" if r["last_run_at"] else ""))
    secs.append(Section("routines", rl, priority=2, header="[ROUTINES]"))
    extra = extra or {}
    secs.append(Section("commitments", extra.get("commitments", []), priority=2, header="[COMMITMENTS]"))
    secs.append(Section("life", extra.get("life", []), priority=3, header="[LIFE, LAST 7 DAYS]"))
    n_rev = conn.execute("SELECT COUNT(*) c FROM review_item WHERE status='open'").fetchone()["c"]
    if n_rev:
        secs.append(Section("review", [f"{n_rev} item(s) need your review"], priority=3, header="[REVIEW]", inline=True))
    text, info = assemble(secs, budget, margin)
    return {"packet_text": text, "sections": {s.name: s.lines for s in secs if s.lines}, "info": info,
            "items": extra.get("items", [])}
