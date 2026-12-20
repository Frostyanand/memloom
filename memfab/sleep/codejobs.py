"""Sleep jobs that need no model (plan 16.4 jobs 10-14): precompute, tags, tiers, views (+ edit import), backup.

Every function takes the writer connection inside one transaction and writes only through `RunCtx`.
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import date, timedelta
from pathlib import Path

import numpy as np

from memfab import auth, timeutil
from memfab.sleep.guards import RunCtx
from memfab.store import memory as M
from memfab.store import retention, tags as tagstore


def run(job: str, svc, conn, ctx: RunCtx) -> dict:
    if job == "buddy_model":
        from memfab.sleep import buddy_job
        return buddy_job.run(svc, conn, ctx)
    return {"precompute": precompute, "tags": tags, "tiers": tiers, "views": views, "backup": backup}[job](svc, conn, ctx)


# ---------------------------------------------------------------------- tiers (job 12)
def closed_scopes(conn, now) -> tuple[set[str], set[str]]:
    """(closed task ids, closed namespaces): done/abandoned for more than 30 days (plan 17.1)."""
    cutoff = timeutil.iso(now - timedelta(days=30))
    tasks = conn.execute("SELECT task_id, namespace, status, COALESCE(closed_at, updated_at) AS t FROM task").fetchall()
    closed = {t["task_id"] for t in tasks if t["status"] in ("done", "abandoned") and t["t"] <= cutoff}
    by_ns: dict[str, list] = {}
    for t in tasks:
        by_ns.setdefault(t["namespace"], []).append(t["task_id"])
    ns = {n for n, ts in by_ns.items() if ts and all(x in closed for x in ts)}
    for r in conn.execute("SELECT k, v FROM kv WHERE k LIKE 'project_closed:%'"):     # the owner marked it closed
        if r["v"] <= cutoff:
            ns.add(r["k"].split(":", 1)[1])
    return closed, ns


def tiers(svc, conn, ctx: RunCtx) -> dict:
    cfg, now = svc.cfg, timeutil.now()
    closed_t, closed_ns = closed_scopes(conn, now)
    since30 = timeutil.iso(now - timedelta(days=30))
    st = {"seen": 0, "moved": 0, "to_cold": 0, "from_cold": 0, "reclassified": 0}
    for r in conn.execute("SELECT * FROM memory WHERE status NOT IN ('tombstoned','erased')").fetchall():
        st["seen"] += 1
        cls = r["retention_class"]
        if r["subtype"] in ("commitment", "user_state") and cls != "core":
            new_cls = retention.classify(r["subtype"], importance=r["importance"], arousal=r["arousal"],
                                         sensitivity=r["sensitivity"], namespace=r["namespace"],
                                         closure_status=r["closure_status"])
            if new_cls != cls and new_cls != "core":
                cls = new_cls
        old_tier = r["tier"]
        if old_tier == "pinned":
            new_tier = "pinned"
        else:
            open_ = not ((r["task_id"] and r["task_id"] in closed_t) or (not r["task_id"] and r["namespace"] in closed_ns))
            age = retention.age_days(r["recorded_at"], r["last_used_at"], now)
            sal = retention.static_salience(r["importance"], cls, age, r["use_count"], cfg, project_open=open_)
            new_tier = retention.tier_for(sal, cls, r["importance"], pinned=False,
                                          used_last_30d=bool(r["last_used_at"] and r["last_used_at"] >= since30))
        ch = {}
        if new_tier != old_tier:
            ch["tier"] = new_tier
        if cls != r["retention_class"]:
            ch["retention_class"] = cls
            st["reclassified"] += 1
        if not ch:
            continue
        ctx.update(conn, "memory", {"mem_id": r["mem_id"]}, ch, allow_protected=True)        # tiers are cost, not content
        if "tier" in ch:
            st["moved"] += 1
            if new_tier == "cold" and old_tier != "cold":
                svc.embed.demote(conn, r["mem_id"])
                st["to_cold"] += 1
            elif old_tier == "cold" and new_tier != "cold":
                svc.embed.promote(conn, r["mem_id"])
                st["from_cold"] += 1
    return st


# ---------------------------------------------------------------------- tags (job 11)
def tags(svc, conn, ctx: RunCtx) -> dict:
    st = {"accepted": 0, "merged": 0}
    for t in conn.execute("SELECT * FROM tag WHERE status='proposed' AND usage>=3").fetchall():
        par = conn.execute("SELECT status FROM tag WHERE tag=?", (t["parent"],)).fetchone() if t["parent"] else None
        if par is not None and par["status"] == "active":
            ctx.update(conn, "tag", {"tag": t["tag"]}, {"status": "active"}, allow_protected=True)
            st["accepted"] += 1
    seed = set(tagstore.SEED_TAGS)
    live = [r for r in conn.execute("SELECT tag, usage FROM tag WHERE status='active'") if r["tag"] not in seed]
    if len(live) >= 2:
        vecs = svc.embedder.embed([r["tag"].replace("/", " ").replace("-", " ") for r in live], "doc")
        users: dict[str, set] = {r["tag"]: {x["mem_id"] for x in conn.execute("SELECT mem_id FROM mem_tag WHERE tag=?", (r["tag"],))}
                                 for r in live}
        gone: set[str] = set()
        for i, a in enumerate(live):
            for j in range(i + 1, len(live)):
                b = live[j]
                if a["tag"] in gone or b["tag"] in gone:
                    continue
                va, vb = np.asarray(vecs[i]), np.asarray(vecs[j])
                d = float(np.linalg.norm(va) * np.linalg.norm(vb))
                if not d or float(va @ vb) / d < 0.85:
                    continue
                ua, ub = users[a["tag"]], users[b["tag"]]
                if not ua or not ub or len(ua & ub) / min(len(ua), len(ub)) < 0.5:
                    continue
                keep, drop = (a, b) if (a["usage"], a["tag"]) >= (b["usage"], b["tag"]) else (b, a)
                ctx.update(conn, "tag", {"tag": drop["tag"]}, {"status": "merged", "merged_into": keep["tag"]}, allow_protected=True)
                ctx.link(conn, "tag_alias", {"alias": drop["tag"], "tag": keep["tag"]})
                gone.add(drop["tag"])
                st["merged"] += 1
    out = Path(svc.paths.views_dir)
    out.mkdir(parents=True, exist_ok=True)
    lines = ["<!-- generated by memory-fabric -->", "# Tags", ""]
    for r in conn.execute("SELECT tag, status, usage, description FROM tag WHERE status<>'merged' ORDER BY tag"):
        lines.append(f"{'  ' * r['tag'].count('/')}- {r['tag']} ({r['status']}, {r['usage']})" + (f" - {r['description']}" if r["description"] else ""))
    (out / "TAGS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return st


# ---------------------------------------------------------------------- views + edit import (job 13)
_VIEW_HEAD = "<!-- generated by memory-fabric; edits are imported as your corrections; do not edit the ids -->"
_LINE = re.compile(r"^- (?P<text>.*?)\s*<!-- m:(?P<id>[0-9A-Za-z]+) -->\s*$")
SECTIONS = {"Decisions and constraints": ("decision", "constraint", "user_priority"),
            "Lessons and procedures": ("lesson", "procedure"),
            "Facts": ("system_fact", "world_fact", "user_fact", "milestone", "success", "failure"),
            "Preferences and goals": ("preference", "goal")}


def _suffix(mem_id: str) -> str:
    return mem_id.split("_", 1)[1][-8:]


def _view_path(svc, ns: str) -> Path:
    return Path(svc.paths.views_dir) / "memory" / f"{ns.replace('/', '__')}.md"


def _import_edits(svc, conn, ctx: RunCtx) -> dict:
    """Plan 23.5: a file edited since its last render turns into review items (or corrections when auto-apply is on)."""
    st = {"edited": 0, "deleted": 0, "added": 0, "applied": 0}
    for st_row in conn.execute("SELECT k, v FROM kv WHERE k LIKE 'views_state:%'").fetchall():
        rel = st_row["k"].split(":", 1)[1]
        info = json.loads(st_row["v"])
        p = Path(svc.paths.views_dir) / "memory" / rel
        if not p.exists() or p.stat().st_mtime <= info["mtime"] + 0.001:
            continue
        seen: set[str] = set()
        section = None
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                section = line[3:].strip()
                continue
            m = _LINE.match(line)
            if m:
                mid = m["id"]
                seen.add(mid)
                old = info["items"].get(mid)
                if old is not None and m["text"].strip() != old.strip():
                    full = info["full"][mid]
                    ctx.review(conn, "view_edit", [full, m["text"].strip()], f"edited in view: {old[:100]} -> {m['text'][:150]}")
                    st["edited"] += 1
            elif line.startswith("- ") and section in SECTIONS and line[2:].strip():
                ctx.review(conn, "view_add", [info["ns"], section, line[2:].strip()], f"added in view ({section}): {line[2:][:200]}")
                st["added"] += 1
        for mid, full in info["full"].items():
            if mid not in seen:
                ctx.review(conn, "view_delete", [full], f"removed in view: {info['items'].get(mid, '')[:200]}")
                st["deleted"] += 1
    return st


def post_views(svc, run_id: str) -> dict:
    """Outside the job's transaction: with `sleep.views_auto_apply` the owner's view edits become real corrections
    (S0, through the normal memory operations); otherwise they wait in the review queue."""
    if not svc.cfg.sleep.views_auto_apply:
        return {}
    owner = auth.Client("views-import", ["*"], ["*"], user_facing=True, can_admin=True)
    section_sub = {t: s[0] for t, s in SECTIONS.items()}
    n = 0
    for r in svc.db.query("SELECT * FROM review_item WHERE status='open' AND kind IN ('view_edit','view_delete','view_add') "
                          "AND run_id=?", (run_id,)):
        ref = json.loads(r["ref_ids_json"])
        try:
            if r["kind"] == "view_edit":
                svc.memops.correct(owner, ref[0], {"new_text": ref[1], "reason": "edited in a Markdown view"})
            elif r["kind"] == "view_delete":
                svc.memops.suppress(owner, ref[0], True)
            else:
                svc.memops.remember(owner, {"namespace": ref[0], "subtype": section_sub.get(ref[1], "system_fact"),
                                            "text": ref[2], "origin": "user"})
            svc.db.write(lambda c: c.execute("UPDATE review_item SET status='accepted', resolved_at=? WHERE review_id=?",
                                             (timeutil.now_iso(), r["review_id"])))
            n += 1
        except Exception:      # noqa: BLE001  a bad edit stays in the queue for the owner
            continue
    return {"applied": n}


def _render_memory_views(svc, conn) -> list[Path]:
    out = []
    for r in conn.execute("SELECT DISTINCT namespace FROM memory WHERE status IN ('active','tentative') AND privacy='normal' "
                          "AND (namespace LIKE 'dev/%' OR namespace='ops' OR namespace LIKE 'ops/%')").fetchall():
        ns = r["namespace"]
        lines = [_VIEW_HEAD, f"# {ns} - memory", f"_rendered {timeutil.now_iso()}_", ""]
        items, full = {}, {}
        for title, subs in SECTIONS.items():
            rows = conn.execute("SELECT * FROM memory WHERE namespace=? AND status='active' AND privacy='normal' AND subtype IN (%s) "
                                "ORDER BY importance DESC, recorded_at DESC LIMIT 200" % ",".join("?" * len(subs)), (ns, *subs)).fetchall()
            if not rows:
                continue
            lines.append(f"## {title}")
            for m in rows:
                lines.append(f"- {m['text']} <!-- m:{_suffix(m['mem_id'])} -->")
                items[_suffix(m["mem_id"])] = m["text"]
                full[_suffix(m["mem_id"])] = m["mem_id"]
            lines.append("")
        p = _view_path(svc, ns)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)",
                     (f"views_state:{p.name}", json.dumps({"mtime": p.stat().st_mtime, "items": items, "full": full, "ns": ns})))
        out.append(p)
    return out


def views(svc, conn, ctx: RunCtx) -> dict:
    from memfab.views import render

    imp = _import_edits(svc, conn, ctx)
    files = render.render_all(conn, Path(svc.paths.views_dir)) + _render_memory_views(svc, conn)
    return {"files": len(files), **imp}


# ---------------------------------------------------------------------- backup (job 14)
def rotate(daily_dir: Path, keep_daily: int, keep_weekly: int, keep_monthly: int, today: date) -> list[str]:
    """Keep the newest `keep_daily` dailies, the newest of each of the last `keep_weekly` ISO weeks and
    `keep_monthly` months; pre-run files older than 3 days go. Returns the deleted names."""
    pat = re.compile(r"^memory-(\d{8})\.db$")
    files = sorted(((date(int(m[1][:4]), int(m[1][4:6]), int(m[1][6:])), p) for p in daily_dir.glob("memory-*.db")
                    if (m := pat.match(p.name))), reverse=True)
    keep: set[Path] = {p for _, p in files[:keep_daily]}
    weeks, months = {}, {}
    for d, p in files:
        weeks.setdefault(d.isocalendar()[:2], p)
        months.setdefault((d.year, d.month), p)
    keep |= set(list(weeks.values())[:keep_weekly]) | set(list(months.values())[:keep_monthly])
    gone = []
    for _, p in files:
        if p not in keep:
            p.unlink(missing_ok=True)
            gone.append(p.name)
    for p in daily_dir.glob("memory-*-prerun.db"):
        m = re.match(r"^memory-(\d{8})-prerun\.db$", p.name)
        if m and (today - date(int(m[1][:4]), int(m[1][4:6]), int(m[1][6:]))).days > 3:
            p.unlink(missing_ok=True)
            gone.append(p.name)
    return gone


def backup(svc, conn, ctx: RunCtx) -> dict:
    """The writer connection is inside this job's transaction, so the snapshot is taken after it by the caller."""
    return {"deferred": True}


def post_backup(svc) -> dict:
    """Runs outside the write transaction (VACUUM INTO cannot): daily snapshot, rotation, raw compression."""
    cfg = svc.cfg.sleep
    d = Path(svc.paths.backups_dir) / "daily"
    d.mkdir(parents=True, exist_ok=True)
    today = timeutil.now().date()
    dest = d / f"memory-{today:%Y%m%d}.db"
    svc.db.backup_to(dest)
    gone = rotate(d, cfg.backup_keep_daily, cfg.backup_keep_weekly, cfg.backup_keep_monthly, today)
    comp = compress_old_raw(svc, cfg.raw_compress_after_days)
    vb = svc.vault.backup() if getattr(svc, "vault", None) is not None else None
    return {"backup": dest.name, "rotated_out": len(gone), "raw_compressed": comp, "vault_backup": vb.name if vb else None}


def compress_old_raw(svc, after_days: int) -> int:
    """Closed streams' JSONL files older than `after_days` become seekable zstd (see RawStore.compress)."""
    cutoff = timeutil.iso(timeutil.now() - timedelta(days=after_days))
    n = 0
    for r in svc.db.query("SELECT raw_path FROM stream WHERE status<>'open' AND COALESCE(closed_at, opened_at) < ? "
                          "AND raw_path IS NOT NULL", (cutoff,)):
        if r["raw_path"].endswith(".jsonl") and svc.raw.compress(r["raw_path"]):
            n += 1
    return n


POST = {"backup": lambda svc, run_id: post_backup(svc), "views": post_views}


# ---------------------------------------------------------------------- precompute (job 10)
def precompute(svc, conn, ctx: RunCtx) -> dict:
    """Resume packets for open tasks, routine-start packets for routines, and the master brief, built at owner scope
    (a consumer must be allowed to read everything: the buddy and the Master, Phase 5). Cached in `precomputed_packet`."""
    from memfab.retrieval import context as ctxmod
    from memfab.ledgers import tasks as taskled

    r = svc.cfg.retrieval
    owner = auth.Client("sleep-precompute", ["*"], ["*"], user_facing=True, can_admin=True)
    now = timeutil.now()
    exp = timeutil.iso(now + timedelta(hours=36))
    st = {"tasks": 0, "routines": 0, "master": 0}

    def put(key: str, text: str) -> None:
        conn.execute("INSERT OR REPLACE INTO precomputed_packet(key, text, built_at, expires_at) VALUES (?,?,?,?)",
                     (key, text, timeutil.iso(now), exp))

    for t in conn.execute("SELECT task_id FROM task WHERE status IN ('planned','in_progress','blocked')").fetchall():
        task = taskled.get_task(conn, t["task_id"])
        extra = svc.retriever.task_items(task, owner.narrow(None), client_id=owner.client_id)
        put(f"resume_task:{t['task_id']}", ctxmod.resume_task(conn, t["task_id"], stream_id=None, budget=r.budget_local_agent,
                                                              margin=r.token_safety_margin, extra=extra)["packet_text"])
        st["tasks"] += 1
    for rt in conn.execute("SELECT routine_id FROM routine WHERE schedule IS NOT NULL AND schedule<>''").fetchall():
        extra = svc.retriever.routine_items(rt["routine_id"], owner.narrow(None))
        put(f"routine_start:{rt['routine_id']}", ctxmod.routine_start(conn, rt["routine_id"], budget=r.budget_default,
                                                                      margin=r.token_safety_margin, extra=extra)["packet_text"])
        st["routines"] += 1
    extra = svc.retriever.master_items(owner.narrow(None))
    put("master_brief", ctxmod.master_brief(conn, owner.can_read, budget=r.budget_master_brief, margin=r.token_safety_margin,
                                            extra=extra)["packet_text"])
    st["master"] = 1
    conn.execute("DELETE FROM precomputed_packet WHERE expires_at < ?", (timeutil.iso(now),))
    return st
