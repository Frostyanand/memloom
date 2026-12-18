"""Token-budgeted packet assembly (plan 14.5). The budget is a hard ceiling."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

from memfab import tokens


# the trimming loop re-measures unchanged sections on every iteration; identical text -> cached count
_count = lru_cache(maxsize=8192)(tokens.count)
_REF = re.compile(r"\((?:m|ev):[0-9A-Za-z]{4,12}\)\s*$")


@dataclass
class Section:
    name: str
    lines: list[str]
    priority: int = 5          # lower = more important; trimmed last
    header: str = ""           # e.g. "[DECISIONS]"; may be empty when lines carry their own tag
    inline: bool = False       # render header and single line on one row
    droppable: bool = True


def interleave(items: list):
    """Highest-ranked first, second-highest last, the rest in between ('lost in the middle', plan 14.5)."""
    if len(items) <= 2:
        return list(items)
    return [items[0]] + list(items[2:]) + [items[1]]


def render_section(sec: Section, lines: list[str]) -> str:
    if not lines:
        return ""
    if sec.inline and len(lines) == 1:
        return f"{sec.header} {lines[0]}".strip()
    return "\n".join(([sec.header] if sec.header else []) + lines)


def assemble(sections: list[Section], budget: int, margin: float = 0.10) -> tuple[str, dict]:
    """Return (text, info). Sections keep their given order; trimming removes trailing lines from the
    lowest-priority (highest number) section first. Overflow lines become pointer lines in a [MORE] section."""
    limit = max(1, int(budget * (1 - margin)))
    kept = {i: list(s.lines) for i, s in enumerate(sections)}
    dropped: dict[int, list[str]] = {i: [] for i in kept}

    def total() -> int:
        return sum(_count(render_section(s, kept[i])) for i, s in enumerate(sections)
                   if kept[i]) + _more_cost(dropped)

    guard = 0
    while total() > limit and guard < 10000:
        guard += 1
        cands = [i for i, s in enumerate(sections) if kept[i] and (s.droppable or len(kept[i]) > 1)]
        if not cands:
            break
        i = max(cands, key=lambda k: (sections[k].priority, k))
        dropped[i].append(kept[i].pop())
        if not kept[i] and not sections[i].droppable:
            kept[i] = dropped[i][::-1][:1]
            dropped[i] = dropped[i][1:] if len(dropped[i]) > 1 else []
            break
    # hard cap: truncate remaining oversize lines of the least important section
    guard = 0
    while total() > limit and guard < 200:
        guard += 1
        order = sorted((i for i in kept if kept[i]), key=lambda k: (-sections[k].priority, -k))
        if not order:
            break
        i = order[0]
        longest = max(range(len(kept[i])), key=lambda j: len(kept[i][j]))
        cur = kept[i][longest]
        cur_t = tokens.count(cur)
        if cur_t <= 8:
            kept[i].pop(longest)
            continue
        kept[i][longest] = tokens.truncate(cur, max(4, cur_t // 2)) + "…"

    parts = [render_section(s, kept[i]) for i, s in enumerate(sections) if kept[i]]
    pointers = []
    for i in kept:
        for ln in dropped[i][:8 - len(pointers)] if len(pointers) < 8 else []:
            flat = ln.replace("\n", " ")
            ref = _REF.search(flat)
            pointers.append("- more: " + flat[:60].rstrip() + "…" + (f" {ref.group(0)}" if ref and ref.start() > 60 else ""))
    if pointers and total() + sum(tokens.count(p) for p in pointers) + 4 <= limit:
        parts.append("[MORE]\n" + "\n".join(pointers))
    text = "\n".join(parts)
    n = tokens.count(text)
    if n > limit:
        text = tokens.truncate(text, limit)
        n = tokens.count(text)
    return text, {"tokens": n, "budget": budget, "dropped": sum(len(v) for v in dropped.values())}


def _more_cost(dropped) -> int:
    n = sum(len(v) for v in dropped.values())
    return 0 if n == 0 else min(n, 8) * 4 + 4
