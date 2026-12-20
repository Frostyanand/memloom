"""Nightly job 9, `sleep_buddy_model` (plan 16.4), vault only. Deterministic and local: it composes the buddy's blocks and
summaries FROM stored items (never invents text), checks for rumination, and prepares the opener package.

* `ongoing_threads` block   <- open / ongoing items, strongest first
* `relationship_state` block <- mood trend, the people who come up most, what helped before
* emotional timeline        <- one `period` summary per month (code-built, cites its child items)
* rumination check          <- the same negative theme, open > 14 days, returning more often -> review item + guidance flag
* `buddy_opener` packet     <- card + threads + flag, for the first turn of the day
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import timedelta

from memfab import ids, timeutil
from memfab.sleep.guards import RunCtx

NEG = -0.2
RUMINATION_DAYS = 14
RUMINATION_MIN_RECENT = 3


def _items(conn, where: str = "", params: tuple = ()):
    return conn.execute("SELECT m.*, (SELECT e.name FROM mem_entity me JOIN entity e ON e.entity_id=me.entity_id "
                        "WHERE me.mem_id=m.mem_id ORDER BY me.role LIMIT 1) AS ent FROM memory m WHERE m.namespace='buddy' AND "
                        f"m.status IN ('active','tentative') {where}", params).fetchall()


def _set_block(conn, ctx: RunCtx, label: str, text: str) -> bool:
    row = conn.execute("SELECT * FROM block WHERE scope='buddy' AND label=?", (label,)).fetchone()
    if row is None or row["locked"]:
        return False
    text = text[: row["char_limit"]]
    if text == row["text"]:
        return False
    now = timeutil.now_iso()
    ver = row["version"] + 1
    ctx.update(conn, "block", {"block_id": row["block_id"]}, {"text": text, "version": ver,
                                                              "updated_by": "sleep:buddy_model", "updated_at": now})
    conn.execute("INSERT OR IGNORE INTO block_history(block_id, version, text, updated_by, updated_at, run_id) VALUES (?,?,?,?,?,?)",
                 (row["block_id"], ver, text, "sleep:buddy_model", now, ctx.run_id))
    return True


def _threads(conn, limit: int = 8):
    return _items(conn, "AND m.closure_status IN ('open','ongoing') ORDER BY m.importance DESC, m.recorded_at DESC LIMIT ?",
                  (limit,))


def run(svc, conn, ctx: RunCtx) -> dict:
    if not getattr(svc, "vault_mode", False):
        return {"skipped": "not_vault"}
    now = timeutil.now()
    out = {"blocks": 0, "timeline": 0, "rumination": 0}

    th = _threads(conn)
    if _set_block(conn, ctx, "ongoing_threads", "\n".join(f"- {r['text'][:140]}" for r in th)):
        out["blocks"] += 1

    cut = timeutil.iso(now - timedelta(days=30))
    recent = _items(conn, "AND m.type='personal' AND m.recorded_at>=?", (cut,))
    people = Counter(r["ent"] for r in recent if r["ent"])
    vals = [r["valence"] for r in recent if r["valence"] is not None]
    mood = "no recent emotional moments" if not vals else (
        "mostly low lately" if sum(vals) / len(vals) < -0.15 else "mostly positive lately" if sum(vals) / len(vals) > 0.15
        else "mixed lately")
    helped = _items(conn, "AND m.subtype='support_experience' ORDER BY m.importance DESC, m.recorded_at DESC LIMIT 3")
    parts = [f"Mood: {mood} ({len(vals)} moments in 30 days)."]
    if people:
        parts.append("People who come up most: " + ", ".join(n for n, _ in people.most_common(4)) + ".")
    if helped:
        parts.append("What has helped before: " + "; ".join(r["text"][:100] for r in helped))
    if _set_block(conn, ctx, "relationship_state", " ".join(parts)):
        out["blocks"] += 1

    out["timeline"] = _timeline(conn, ctx)
    flags = _rumination(conn, ctx, now)
    out["rumination"] = len(flags)
    conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('buddy_guidance_flags', ?)", (json.dumps(flags),))

    from memfab.buddy.service import clip
    card = "\n".join(f"{lbl}: {clip(t, 120)}" for lbl, t in (
        ("about", (conn.execute("SELECT text FROM block WHERE scope='user/profile' AND label='user_card'").fetchone() or {"text": ""})["text"]),
        ("state", (conn.execute("SELECT text FROM block WHERE scope='buddy' AND label='relationship_state'").fetchone() or {"text": ""})["text"]))
        if t)
    opener = card + ("\nOpen: " + "; ".join(r["text"][:80] for r in th[:3]) if th else "")
    if flags:
        opener += "\nCare: " + flags[0]["guidance"]
    conn.execute("INSERT OR REPLACE INTO precomputed_packet(key, text, built_at, expires_at) VALUES ('buddy_opener', ?, ?, ?)",
                 (opener.strip(), timeutil.iso(now), timeutil.iso(now + timedelta(hours=36))))
    return out


def _timeline(conn, ctx: RunCtx) -> int:
    by_month: dict[str, list] = defaultdict(list)
    for r in _items(conn, "AND m.type='personal'"):
        by_month[(r["valid_from"] or r["recorded_at"])[:7]].append(r)
    n = 0
    for month, rows in sorted(by_month.items()):
        if len(rows) < 3:
            continue
        kids = sorted(r["mem_id"] for r in rows)
        prev = conn.execute("SELECT * FROM summary WHERE level='period' AND scope_id=? AND is_current=1",
                            (f"buddy-emotion:{month}",)).fetchone()
        if prev is not None and json.loads(prev["child_ids_json"]) == kids:
            continue                                                  # nothing new this month
        labels = Counter(r["emotion_label"] for r in rows if r["emotion_label"])
        top = sorted(rows, key=lambda r: -(r["importance"] * (0.5 + (r["arousal"] or 0))))[:3]
        text = (f"{month}: {len(rows)} personal moments; feelings that came up: "
                + ", ".join(f"{k} ({v})" for k, v in labels.most_common(3)) + ". Biggest: "
                + " | ".join(r["text"][:110] for r in top))
        if prev is not None:
            ctx.update(conn, "summary", {"sum_id": prev["sum_id"]}, {"is_current": 0})
        ctx.insert(conn, "summary", {
            "sum_id": ids.new_id("sum"), "namespace": "buddy", "level": "period", "scope_id": f"buddy-emotion:{month}",
            "period_start": f"{month}-01", "period_end": f"{month}-28", "text": text[:1500],
            "child_ids_json": json.dumps(kids), "version": (prev["version"] + 1) if prev else 1, "is_current": 1,
            "extractor": ctx.extractor, "run_id": ctx.run_id, "created_at": timeutil.now_iso()})
        n += 1
    return n


def _rumination(conn, ctx: RunCtx, now) -> list[dict]:
    """Same negative theme (person, else feeling) with open items older than 14 days, and more mentions in the last 14 days
    than in the 14 before: tell the owner (review item) and give the buddy a gentle, non-diagnostic guidance line."""
    t1, t2 = timeutil.iso(now - timedelta(days=RUMINATION_DAYS)), timeutil.iso(now - timedelta(days=2 * RUMINATION_DAYS))
    themes: dict[str, list] = defaultdict(list)
    for r in _items(conn, "AND m.type='personal' AND m.valence IS NOT NULL AND m.valence<?", (NEG,)):
        themes[r["ent"] or r["emotion_label"] or "unspecified"].append(r)
    flags = []
    for theme, rows in themes.items():
        last = [r for r in rows if r["recorded_at"] >= t1]
        before = [r for r in rows if t2 <= r["recorded_at"] < t1]
        old_open = [r for r in rows if r["recorded_at"] < t1 and r["closure_status"] in ("open", "ongoing")]
        if len(last) >= RUMINATION_MIN_RECENT and len(last) > len(before) and old_open:
            guidance = (f"The user has come back to '{theme}' with low mood more and more over the last two weeks. If it comes up, "
                        "listen first, be warm, and gently offer support. Do not diagnose or label.")
            known = conn.execute("SELECT 1 FROM review_item WHERE kind='rumination_check' AND status='open' AND summary LIKE ?",
                                 (f"%{theme}%",)).fetchone()
            if not known:
                ctx.review(conn, "rumination_check", [r["mem_id"] for r in last][:10],
                           f"Recurring low mood about '{theme}': {len(last)} moments in 14 days vs {len(before)} before, still open.")
            flags.append({"theme": theme, "recent": len(last), "before": len(before), "guidance": guidance})
    return flags
