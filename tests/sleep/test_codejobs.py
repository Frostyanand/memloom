"""Code-only sleep jobs: tiers, tags, views + edit import, backup rotation, raw compression, precompute."""
import json
import os
import time
from datetime import date, timedelta
from pathlib import Path

from memfab import timeutil
from memfab.sleep import codejobs, guards
from memfab.sleep.guards import RunCtx


def run_job(rig, job):
    run = rig.run()
    ctx = RunCtx(run, rig.svc.cfg, job=job)
    out = rig.svc.db.write(lambda c: codejobs.run(job, rig.svc, c, ctx))
    return run, out


def test_tiers_decay_to_cold_move_vectors_and_never_demote_core_below_warm(rig, frozen_clock):
    frozen_clock.set("2026-01-01T09:00:00.000Z")
    eph = rig.add("Tried flag --verbose and it printed too much", subtype="session_event", importance=0.3, day="2026-01-01T00:00:00.000Z")
    dur = rig.add("The owner prefers tabs over spaces", subtype="preference", importance=0.6, trust="S1", day="2026-01-01T00:00:00.000Z")
    core = rig.add("The owner grew up in a small town", subtype="autobiographical", ns="life", importance=0.5, trust="S1",
                   day="2026-01-01T00:00:00.000Z")
    pin = rig.add("Pinned rule about commits", pinned=True, day="2026-01-01T00:00:00.000Z")
    frozen_clock.set("2026-12-01T09:00:00.000Z")                       # 11 months later
    run, out = run_job(rig, "tiers")
    assert rig.row(eph)["tier"] == "cold" and out["to_cold"] >= 1
    assert rig.row(dur)["tier"] in ("hot", "warm") and rig.row(core)["tier"] in ("warm", "hot", "pinned")
    assert rig.row(core)["tier"] != "cold" and rig.row(pin)["tier"] == "pinned"
    meta = rig.svc.db.query_one("SELECT in_index FROM embedding_meta WHERE mem_id=?", (eph,))
    assert meta["in_index"] == 0                                        # vector left the index, FTS keeps the item
    assert rig.svc.db.query_one("SELECT 1 FROM memory_fts WHERE memory_fts MATCH 'verbose'")
    assert rig.svc.db.query_one("SELECT 1 FROM memory_vec_cold WHERE mem_id=?", (eph,))
    before = None
    guards.revert(rig.svc, run)
    assert rig.row(eph)["tier"] == "hot"
    assert rig.svc.db.query_one("SELECT in_index FROM embedding_meta WHERE mem_id=?", (eph,))["in_index"] == 1


def test_closed_project_items_decay_faster_than_open_ones(rig, frozen_clock):
    frozen_clock.set("2026-01-01T09:00:00.000Z")
    a = rig.add("Attempt: tried approach A in the closed project", subtype="attempt", ns="dev/old", importance=0.4, day="2026-01-01T00:00:00.000Z")
    b = rig.add("Attempt: tried approach A in the open project", subtype="attempt", ns="dev/new", importance=0.4, day="2026-01-01T00:00:00.000Z")
    rig.svc.db.write(lambda c: c.execute(
        "INSERT INTO task(task_id, namespace, project_id, title, status, created_at, updated_at, closed_at) VALUES "
        "('tk_old','dev/old','old','done thing','done','2026-01-02T00:00:00.000Z','2026-01-02T00:00:00.000Z','2026-01-02T00:00:00.000Z')"))
    rig.svc.db.write(lambda c: c.execute(
        "INSERT INTO task(task_id, namespace, project_id, title, status, created_at, updated_at) VALUES "
        "('tk_new','dev/new','new','live thing','in_progress','2026-01-02T00:00:00.000Z','2026-12-01T00:00:00.000Z')"))
    frozen_clock.set("2026-08-01T09:00:00.000Z")                        # 7 months: closed-project floor reached
    run_job(rig, "tiers")
    assert rig.row(a)["tier"] == "cold" and rig.row(b)["tier"] in ("hot", "warm")     # open-project floor keeps b findable


def test_tags_accept_proposals_and_write_the_taxonomy_view(rig):
    from memfab.store import tags as T
    rig.svc.db.write(lambda c: T.propose(c, "tech/rust", "tech", "Rust"))
    rig.svc.db.write(lambda c: c.execute("UPDATE tag SET usage=3 WHERE tag='tech/rust'"))
    run, out = run_job(rig, "tags")
    assert out["accepted"] == 1
    assert rig.svc.db.query_one("SELECT status FROM tag WHERE tag='tech/rust'")["status"] == "active"
    assert "tech/rust" in (Path(rig.svc.paths.views_dir) / "TAGS.md").read_text(encoding="utf-8")
    guards.revert(rig.svc, run)
    assert rig.svc.db.query_one("SELECT status FROM tag WHERE tag='tech/rust'")["status"] == "proposed"


def test_views_render_and_owner_edits_become_review_items(rig):
    a = rig.add("We use SQLite for the store", entity="Jarvis")
    b = rig.add("We deploy with blue green", entity="Jarvis")
    run, out = run_job(rig, "views")
    f = Path(rig.svc.paths.views_dir) / "memory" / "dev__jarvis.md"
    text = f.read_text(encoding="utf-8")
    assert "We use SQLite for the store" in text and "<!-- m:" in text
    time.sleep(0.05)
    f.write_text(text.replace("We use SQLite for the store", "We use SQLite with WAL for the store")
                 .replace("- We deploy with blue green", "- " + "x" * 0 + "").rstrip("\n") + "\n- A brand new line\n", encoding="utf-8")
    os.utime(f, (time.time() + 5, time.time() + 5))
    run2, out2 = run_job(rig, "views")
    kinds = sorted(r["kind"] for r in rig.svc.db.query("SELECT kind FROM review_item WHERE run_id=?", (run2,)))
    assert "view_edit" in kinds and "view_add" in kinds, (kinds, out2)
    # the owner's file is regenerated from the database afterwards: nothing was silently applied
    assert rig.row(a)["text"] == "We use SQLite for the store"


def test_backup_rotation_keeps_7_daily_4_weekly_12_monthly(tmp_path):
    d = tmp_path
    today = date(2026, 12, 18)
    for i in range(400):
        (d / f"memory-{(today - timedelta(days=i)):%Y%m%d}.db").write_bytes(b"x")
    (d / "memory-20261210-prerun.db").write_bytes(b"x")
    gone = codejobs.rotate(d, 7, 4, 12, today)
    left = sorted(p.name for p in d.glob("memory-2*.db") if "prerun" not in p.name)
    assert 7 <= len(left) <= 7 + 4 + 12
    assert all((d / f"memory-{(today - timedelta(days=i)):%Y%m%d}.db").exists() for i in range(7))
    months = {n[7:13] for n in left}
    assert len(months) >= 12 - 1
    assert not (d / "memory-20261210-prerun.db").exists()                # pre-run files older than 3 days go


def test_raw_compression_keeps_offsets_valid_and_is_lossless(rig):
    from memfab import auth
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    sid = rig.svc.ingest.open_stream(c, {"namespace": "dev/jarvis", "kind": "coding_session"})["stream_id"]
    evs = [rig.svc.ingest.ingest(c, {"stream_id": sid, "role": "user", "kind": "message", "content": f"message {i} with some text"})["results"][0]["event_id"]
           for i in range(30)]
    rig.svc.ingest.close_stream(c, sid)
    before = [rig.svc.raw_text(e) for e in evs]
    raw_path = rig.svc.db.query_one("SELECT raw_path FROM stream WHERE stream_id=?", (sid,))["raw_path"]
    assert rig.svc.raw.compress(raw_path) is True
    assert not rig.svc.raw.abs(raw_path).exists() and rig.svc.raw.abs(raw_path + ".zst").exists()
    assert [rig.svc.raw_text(e) for e in evs] == before                 # same offsets, same text
    lines = list(rig.svc.raw.iter_lines(raw_path))
    assert len(lines) >= 30 and all(rec is not None for _o, _l, rec in lines)


def test_precompute_builds_resume_routine_and_master_packets(rig):
    from memfab import auth
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    rig.svc.create_task(c, {"namespace": "dev/jarvis", "title": "Build the exporter", "task_id": "tk_pre"})
    run, out = run_job(rig, "precompute")
    assert out["tasks"] == 1 and out["master"] == 1
    keys = {r["key"] for r in rig.svc.db.query("SELECT key FROM precomputed_packet")}
    assert "resume_task:tk_pre" in keys and "master_brief" in keys


def test_tag_proposals_are_counted_and_accepted_at_three(rig):
    from memfab.store import tags as T
    for _ in range(3):
        rig.svc.db.write(lambda c: T.propose(c, "tech/rust", "tech", "Rust"))
    assert rig.svc.db.query_one("SELECT usage, status FROM tag WHERE tag='tech/rust'")["usage"] == 3
    run, out = run_job(rig, "tags")
    assert out["accepted"] == 1 and rig.svc.db.query_one("SELECT status FROM tag WHERE tag='tech/rust'")["status"] == "active"
    rig.svc.db.write(lambda c: T.propose(c, "tech/zig", "tech", "Zig"))
    run, out = run_job(rig, "tags")
    assert rig.svc.db.query_one("SELECT status FROM tag WHERE tag='tech/zig'")["status"] == "proposed"
