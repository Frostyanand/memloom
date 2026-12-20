"""Slice building and prompt assembly for the Observer (plan 12.2, 12.3)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from memfab import timeutil, tokens
from memfab.ledgers import tasks as taskled
from memfab.observer.schema import PROMPT_VERSION
from memfab.retrieval.context import render_task_header
from memfab.store import memory as M, tags as tagstore

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
CODING_KINDS = {"coding_session", "cli_job", "browser_task"}
MAX_EVENT_CHARS = 2400


@dataclass
class Slice:
    stream: sqlite3.Row
    from_seq: int
    to_seq: int
    ids: dict[str, str]                 # e1 -> event_id
    obs_map: dict[str, str]             # o1 -> mem_id
    tokens: int
    remaining: bool
    header: str
    events_text: str
    domain: str
    event_rows: list = field(default_factory=list)


def domain_of(stream) -> str:
    if stream["namespace"].split("/")[0] == "buddy":
        return "buddy"
    return "coding" if stream["kind"] in CODING_KINDS else "general"


def read_prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8").strip()


def system_prompt(domain: str) -> str:
    return read_prompt("observer_base.md") + "\n\n" + read_prompt(f"addendum_{domain}.md")


def _is_boundary(ev, nxt) -> bool:
    if ev["role"] in ("assistant", "voice_assistant") and ev["kind"] == "message":
        return True
    if ev["role"] == "tool_result" and (nxt is None or nxt["role"] != "tool_call"):
        return True
    return nxt is None


def pick_events(rows: list, max_tokens: int) -> tuple[list, bool]:
    """Accumulate to max_tokens, breaking at turn boundaries (plan 12.2). Preference: a strong boundary (after an
    assistant message / end of a tool chain), else a weak one (after any tool_result, i.e. a completed call/result
    pair), else just before the event that would overflow without leaving a dangling tool_call."""
    chosen, total = [], 0
    strong = weak = -1
    for i, ev in enumerate(rows):
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        t = max(ev["tokens"], 1)
        if chosen and total + t > max_tokens:
            cut = strong if strong >= 0 else weak
            if cut >= 0:
                chosen = chosen[: cut + 1]
            else:
                while len(chosen) > 1 and chosen[-1]["role"] == "tool_call":
                    chosen.pop()
            return chosen, True
        chosen.append(ev)
        total += t
        if _is_boundary(ev, nxt):
            strong = len(chosen) - 1
        elif ev["role"] == "tool_result":
            weak = len(chosen) - 1
    return chosen, False


def _local(ts: str, tz) -> str:
    return timeutil.parse_iso(ts).astimezone(tz).strftime("%Y-%m-%d %H:%M")


def build_slice(conn: sqlite3.Connection, stream_id: str, *, max_tokens: int, cfg, recent_n: int | None = None,
                header_budget: int = 600, after_seq: int | None = None, upto_seq: int | None = None,
                max_events: int | None = None) -> Slice | None:
    """`after_seq`/`upto_seq` select a seq range (upgrade pass: upgraded_seq < seq <= observed_seq); by default the
    slice starts after the observed cursor."""
    st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (stream_id,)).fetchone()
    if st is None:
        return None
    rows = conn.execute("SELECT * FROM event_index WHERE stream_id=? AND seq>? AND seq<=? AND filtered_text<>'' ORDER BY seq",
                        (stream_id, st["observed_seq"] if after_seq is None else after_seq,
                         upto_seq if upto_seq is not None else 1 << 60)).fetchall()
    if not cfg.observer.include_thinking:
        rows = [r for r in rows if "thinking" not in (r["flags"] or "").split(",")]
    if not rows:
        return None
    more_after = False
    if max_events and len(rows) > max_events:       # a retry after an incomplete answer: fewer events per call
        cut = max_events + 1 if rows[max_events - 1]["role"] in ("user", "voice_user") else max_events
        rows, more_after = rows[:cut], True
    chosen, remaining = pick_events(rows, max_tokens)
    remaining = remaining or more_after
    if not chosen:
        return None
    tz = timeutil.get_tz(cfg.time.timezone)
    ids, lines = {}, []
    for n, ev in enumerate(chosen, 1):
        ids[f"e{n}"] = ev["event_id"]
        text = ev["filtered_text"]
        if len(text) > MAX_EVENT_CHARS:
            text = text[:MAX_EVENT_CHARS] + "…"
        role = ev["role"] + ("|ext" if ev["trust"] == "S3" else "")
        lines.append(f"[e{n}|{_local(ev['ts'], tz)}|{role}] {text}")
    to_seq = chosen[-1]["seq"]
    last_ts = chosen[-1]["ts"]

    # ---- header
    parts = []
    parts.append(f"<stream_info>kind={st['kind']} namespace={st['namespace']} module={st['module']} "
                 f"timezone={cfg.time.timezone} observed_at_local={_local(last_ts, tz)} observed_at_utc={last_ts}"
                 f"</stream_info>")
    if st["task_id"]:
        t = taskled.get_task(conn, st["task_id"])
        if t:
            head, tl = render_task_header(t)
            txt = "\n".join([head] + tl)
            for e in t["open_errors"][:3]:
                txt += f"\n  open error: {e['first_line']}"
            parts.append("<task_ledger>\n" + tokens.truncate(txt, header_budget) + "\n</task_ledger>")
    scope_sql, scope_p = ("(stream_id=? OR task_id=?)", (stream_id, st["task_id"])) if st["task_id"] \
        else ("stream_id=?", (stream_id,))
    recent = conn.execute(f"SELECT mem_id, text FROM memory WHERE {scope_sql} AND status IN ('active','tentative') "
                          "ORDER BY recorded_at DESC LIMIT ?", (*scope_p, cfg.observer.recent_obs_in_prompt if recent_n is None else recent_n)).fetchall()
    obs_map = {}
    obs_lines = []
    for n, r in enumerate(reversed(recent), 1):
        obs_map[f"o{n}"] = r["mem_id"]
        obs_lines.append(f"o{n}: {r['text']}")
    parts.append("<recent_observations>\n" + ("\n".join(obs_lines) if obs_lines else "(none)") + "\n</recent_observations>")
    root = M.ns_root(st["namespace"])
    parts.append("<allowed_tags>" + ", ".join(tagstore.top_tags(conn, 50, 20, root)) + "</allowed_tags>")
    ents = conn.execute(f"SELECT DISTINCT e.name, e.kind FROM mem_entity me JOIN entity e ON e.entity_id=me.entity_id "
                        f"JOIN memory m ON m.mem_id=me.mem_id WHERE e.merged_into IS NULL AND {scope_sql.replace('stream_id', 'm.stream_id').replace('task_id', 'm.task_id')} "
                        "LIMIT 40", scope_p).fetchall()
    if len(ents) < 10:
        extra = conn.execute("SELECT name, kind FROM entity WHERE namespace=? AND merged_into IS NULL "
                             "ORDER BY updated_at DESC LIMIT ?", (root, 40 - len(ents))).fetchall()
        seen = {(e["name"], e["kind"]) for e in ents}
        ents = list(ents) + [e for e in extra if (e["name"], e["kind"]) not in seen]
    parts.append("<known_entities>" + "; ".join(f"{e['name']} ({e['kind']})" for e in ents) + "</known_entities>")
    return Slice(stream=st, from_seq=chosen[0]["seq"], to_seq=to_seq, ids=ids, obs_map=obs_map,
                 tokens=sum(max(e["tokens"], 1) for e in chosen), remaining=remaining,
                 header="\n".join(parts), events_text="<events>\n" + "\n".join(lines) + "\n</events>",
                 domain=domain_of(st), event_rows=chosen)


def build_messages(sl: Slice) -> list[dict]:
    return [{"role": "system", "content": system_prompt(sl.domain)},
            {"role": "user", "content": sl.header + "\n" + sl.events_text}]


def extractor_name(model: str) -> str:
    return f"observer:{model}:{PROMPT_VERSION}"
