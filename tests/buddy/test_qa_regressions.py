"""Regression tests for DEF-P1-12 (atomic share_to_life + cross-store bridged_from + erase cascade),
durable delta chunking across restarts, and the fixes in commit a44edb1."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from memfab import erase as erasemod
from memfab.api import app as appmod
from memfab.ingest.delta import DeltaAssembler
from memfab.service import create_service
from memfab.sleep import guards
from memfab.store import blocks as blockstore, jobs as jobstore, memory as M
from tests.conftest import Http

PASS = "correct horse battery staple"
SECRET = "quartz-pangolin-9412"


def _scan_bytes(root: Path, needle: str) -> list[str]:
    hits = []
    b = needle.encode()
    for p in Path(root).rglob("*"):
        if p.is_file():
            try:
                if b in p.read_bytes():
                    hits.append(str(p.relative_to(root)))
            except OSError:
                pass
    return hits


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path)
    yield x
    x.close()


# ------------------------------------------------------------------ DEF-P1-12: share_to_life atomicity & cross-store erase
def test_share_to_life_denied_before_vault_write(h):
    """A client with buddy write scope but NO life!share gets 403 and nothing is saved in either store."""
    h.svc.vault.init(PASS)
    tok = h.svc.registry.issue("buddy_noshare", ["buddy"], ["buddy"], user_facing=True, can_admin=False)
    r = h.client.post(
        "/v1/memories",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "namespace": "buddy",
            "subtype": "life_event",
            "text": f"Private note mentioning {SECRET} must not persist on 403.",
            "origin": "user",
            "share_to_life": True,
        },
    )
    assert r.status_code == 403, r.text
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM memory WHERE text LIKE ?", (f"%{SECRET}%",))["c"] == 0
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text LIKE ?", (f"%{SECRET}%",))["c"] == 0


def test_share_to_life_sets_bridged_from_and_erasing_original_wipes_both_stores(h):
    h.svc.vault.init(PASS)
    r = h.req(
        "POST",
        "/v1/memories",
        who="buddy",
        json={
            "namespace": "buddy",
            "subtype": "life_event",
            "text": f"Elena celebrated the {SECRET} launch milestone.",
            "origin": "user",
            "share_to_life": True,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    priv_id = body["mem_id"]
    life_id = body["life_copy"]

    # Life copy MUST record bridged_from pointing to the private original
    life_row = h.svc.db.query_one("SELECT bridged_from FROM memory WHERE mem_id=?", (life_id,))
    assert life_row is not None and life_row["bridged_from"] == priv_id

    # Erasing the private original MUST erase BOTH vault item and main-store life copy
    er = h.req("DELETE", f"/v1/memories/{priv_id}?mode=erase&cascade=true", who="ui")
    assert er.status_code == 200, er.text
    er_ids = set(er.json()["erased"])
    assert priv_id in er_ids and life_id in er_ids

    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=?", (priv_id,))["c"] == 0
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=?", (life_id,))["c"] == 0

    h.svc.vault.lock()
    h.svc.db.checkpoint()
    assert _scan_bytes(h.svc.paths.workspace, SECRET) == [], _scan_bytes(h.svc.paths.workspace, SECRET)


def test_erasing_shared_life_copy_leaves_private_original_intact(h):
    """Decision: erasing the shared life copy revokes sharing from the wider store without destroying
    the user's private companion memory in the vault."""
    h.svc.vault.init(PASS)
    r = h.req(
        "POST",
        "/v1/memories",
        who="buddy",
        json={
            "namespace": "buddy",
            "subtype": "life_event",
            "text": f"Shared journal note about {SECRET} today.",
            "origin": "user",
            "share_to_life": True,
        },
    )
    assert r.status_code == 200, r.text
    priv_id = r.json()["mem_id"]
    life_id = r.json()["life_copy"]

    er = h.req("DELETE", f"/v1/memories/{life_id}?mode=erase&cascade=true", who="ui")
    assert er.status_code == 200, er.text
    assert life_id in er.json()["erased"]
    assert priv_id not in er.json()["erased"]
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=?", (life_id,))["c"] == 0
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM memory WHERE mem_id=?", (priv_id,))["c"] == 1


def test_backup_restore_with_erase_logs_removes_both_stores(h, tmp_path):
    h.svc.vault.init(PASS)
    r = h.req(
        "POST",
        "/v1/memories",
        who="buddy",
        json={
            "namespace": "buddy",
            "subtype": "life_event",
            "text": f"Backed-up secret {SECRET} shared to life.",
            "origin": "user",
            "share_to_life": True,
        },
    )
    assert r.status_code == 200, r.text
    priv_id = r.json()["mem_id"]
    life_id = r.json()["life_copy"]

    main_bak = h.svc.backup()
    vault_bak = tmp_path / "vault.bak.db"
    h.svc.vault.stack.db.snapshot(vault_bak) if hasattr(h.svc.vault.stack.db, "snapshot") else h.svc.vault.stack.db.backup_to(vault_bak)
    vault_key_hex = h.svc.vault._key_hex

    er = h.req("DELETE", f"/v1/memories/{priv_id}?mode=erase&cascade=true", who="ui")
    assert er.status_code == 200, er.text

    ws = h.svc.paths.workspace
    main_log = erasemod.load_log_file(ws / "erase.log.jsonl")
    vault_log = erasemod.load_log_file(ws / "erase.vault.log.jsonl")

    rest_main = tmp_path / "restored_main.db"
    rest_vault = tmp_path / "restored_vault.db"
    erasemod.restore_backup(main_bak, rest_main, main_log)
    erasemod.restore_backup(vault_bak, rest_vault, vault_log, key_hex=vault_key_hex)

    assert SECRET.encode() not in rest_main.read_bytes()
    from memfab.store.db import connect
    vc = connect(rest_vault, load_vec=False, key=vault_key_hex)
    try:
        assert vc.execute("SELECT COUNT(*) FROM memory WHERE mem_id=?", (priv_id,)).fetchone()[0] == 0
    finally:
        vc.close()


def test_cross_store_collect_bidirectional_flag(h):
    """erasemod.collect supports both-direction traversal when follow_upstream_across=True and forward-only when False."""
    h.svc.vault.init(PASS)
    r = h.req(
        "POST",
        "/v1/memories",
        who="buddy",
        json={
            "namespace": "buddy",
            "subtype": "life_event",
            "text": f"Bidirectional link check {SECRET} here.",
            "origin": "user",
            "share_to_life": True,
        },
    )
    priv_id = r.json()["mem_id"]
    life_id = r.json()["life_copy"]

    both = erasemod.collect(h.svc.db.read(), life_id, True, other_conn=h.svc.vault.stack.db.read(), follow_upstream_across=True)
    assert priv_id in both and life_id in both
    fwd = erasemod.collect(h.svc.db.read(), life_id, True, other_conn=h.svc.vault.stack.db.read(), follow_upstream_across=False)
    assert life_id in fwd and priv_id not in fwd
    from_priv = erasemod.collect(h.svc.vault.stack.db.read(), priv_id, True, other_conn=h.svc.db.read(), follow_upstream_across=False)
    assert priv_id in from_priv and life_id in from_priv


# ------------------------------------------------------------------ Durable delta chunks across restart
def test_delta_assembler_has_no_unbounded_seq_dict():
    d = DeltaAssembler()
    assert not hasattr(d, "_seq"), "DeltaAssembler must not hold an unbounded per-key _seq dict"


def test_delta_chunks_over_64kb_survive_restart(tmp_path):
    """Store chunk 0 (>64KB), restart MemoryService on same workspace, store chunk 1 (>64KB) with same message_id."""
    svc1 = create_service(str(tmp_path))
    try:
        tok = svc1.registry.issue("cli-bridge", ["dev/cli-jobs"], ["dev/cli-jobs"], user_facing=False)
        cli = svc1.registry.authenticate(tok)
        st = svc1.open_stream(cli, {"namespace": "dev/cli-jobs", "kind": "cli_job"})
        sid = st["stream_id"]
        c1 = "ALPHA_" + ("A" * 70000)
        svc1.ingest.ingest(cli, {"stream_id": sid, "role": "assistant", "kind": "text_delta",
                                 "content": c1, "meta": {"message_id": "m_restart_1"}})
    finally:
        svc1.close()

    # Simulated process restart: fresh MemoryService, fresh DeltaAssembler in memory
    svc2 = create_service(str(tmp_path))
    try:
        cli2 = svc2.registry.authenticate(tok)
        c2 = "BETA_" + ("B" * 70000)
        r2 = svc2.ingest.ingest(cli2, {"stream_id": sid, "role": "assistant", "kind": "text_delta",
                                       "content": c2, "meta": {"message_id": "m_restart_1"}})
        svc2.close_stream(cli2, sid)
        rows = svc2.db.query("SELECT event_id, idem_key FROM event_index WHERE stream_id=? ORDER BY seq", (sid,))
        assert len(rows) == 2, f"Expected 2 stored delta chunks across restart, got {len(rows)}: {[dict(x) for x in rows]}"
        assert rows[0]["idem_key"] != rows[1]["idem_key"]
        assert "ALPHA_" in svc2.raw_text(rows[0]["event_id"])
        assert "BETA_" in svc2.raw_text(rows[1]["event_id"])
    finally:
        svc2.close()


# ------------------------------------------------------------------ Regressions for commit a44edb1
def test_vault_embed_loop_runs_without_manual_reindex(h):
    h.svc.vault.init(PASS)
    vs = h.svc.vault.stack
    r = h.req("POST", "/v1/memories", who="buddy", json={
        "namespace": "buddy", "subtype": "life_event", "origin": "user",
        "text": "Elena started learning pottery on Saturday mornings."
    })
    assert r.status_code == 200, r.text
    assert vs.embed.pending_count() >= 1

    async def _run_one_tick():
        stop = asyncio.Event()
        task = asyncio.create_task(appmod._embed_loop(h.svc, stop))
        await asyncio.sleep(1.3)
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run_one_tick())
    assert vs.embed.pending_count() == 0


def test_scheduler_spawns_worker_for_vault_only_queued_job(h, monkeypatch):
    h.svc.vault.init(PASS)
    vs = h.svc.vault.stack
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE status='queued'")["c"] == 0
    vs.db.write(lambda c: jobstore.enqueue(c, "observe", "vonly:1", {}, priority=50, min_gear=1, max_gear=2, privacy="private"))
    spawned = []
    monkeypatch.setattr(h.svc.scheduler, "spawn_worker", lambda: spawned.append(True))
    monkeypatch.setattr(h.svc.scheduler, "worker_running", lambda: False)
    h.svc.cfg.worker.spawn = True
    h.svc.scheduler.tick()
    assert spawned == [True], "Scheduler must spawn worker when only vault.db has a queued job"


def test_blocks_acl_and_vault_routing(h):
    h.svc.vault.init(PASS)
    vs = h.svc.vault.stack
    # cli-bridge should see ONLY global blocks (no user/profile or buddy)
    r = h.req("GET", "/v1/blocks", who="cli-bridge")
    assert r.status_code == 200, r.text
    scopes = {b["scope"] for b in r.json()["blocks"]}
    assert scopes == {"global"}, scopes

    # PUT outside scope -> 403
    all_b = h.req("GET", "/v1/blocks", who="ui").json()["blocks"]
    user_card = next(b for b in all_b if b["scope"] == "user/profile" and b["label"] == "user_card")
    assert h.req("PUT", f"/v1/blocks/{user_card['block_id']}", who="cli-bridge", json={"text": "nope"}).status_code == 403

    # Vault block PUT routes into vault.db (NOT memory.db)
    vblk = vs.db.query_one("SELECT block_id FROM block WHERE scope='buddy' AND label='ongoing_threads'")
    rp = h.req("PUT", f"/v1/blocks/{vblk['block_id']}", who="buddy", json={"text": "pottery class on Saturdays"})
    assert rp.status_code == 200, rp.text
    assert vs.db.query_one("SELECT text FROM block WHERE block_id=?", (vblk["block_id"],))["text"] == "pottery class on Saturdays"
    assert h.svc.db.query_one("SELECT text FROM block WHERE scope='buddy' AND label='ongoing_threads'")["text"] == ""


def test_batch_events_vault_unauthorized_returns_403_not_423(h):
    h.svc.vault.init(PASS)
    h.svc.vault.lock()
    r = h.req("POST", "/v1/events", who="cli-bridge", json={
        "events": [{"stream": {"namespace": "buddy", "kind": "chat"}, "role": "user", "content": "probe"}]
    })
    assert r.status_code == 403, f"Expected 403 scope_denied, got {r.status_code}: {r.text}"


def test_sleep_revert_also_reverts_vault_changes(h):
    h.svc.vault.init(PASS)
    vs = h.svc.vault.stack
    run_id = "run_vault_rev_1"
    h.svc.db.write(lambda c: c.execute(
        "INSERT INTO run(run_id, kind, started_at, status) VALUES (?, 'sleep', '2026-01-01T00:00:00Z', 'committed')",
        (run_id,),
    ))
    vblk = vs.db.query_one("SELECT * FROM block WHERE scope='buddy' AND label='relationship_state'")
    before = dict(vblk)
    vs.db.write(lambda c: (
        c.execute("UPDATE block SET text='MUTATED' WHERE block_id=?", (vblk["block_id"],)),
        c.execute(
            "INSERT INTO change_log(run_id, db, tbl, op, row_key, before_json, after_json, ts) VALUES (?,?,?,?,?,?,?,?)",
            (run_id, "vault", "block", "update", json.dumps({"block_id": vblk["block_id"]}),
             json.dumps(before), json.dumps({**before, "text": "MUTATED"}), "2026-01-01T00:00:01Z"),
        ),
    ))
    res = guards.revert(h.svc, run_id)
    assert res["reverted"] >= 1 and res.get("vault_reverted", 0) >= 1
    assert vs.db.query_one("SELECT text FROM block WHERE block_id=?", (vblk["block_id"],))["text"] == before["text"]


def test_vault_erase_leaves_no_turn_vec_rows(h):
    h.svc.vault.init(PASS)
    vs = h.svc.vault.stack
    sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
    ev = h.req("POST", "/v1/events", who="buddy", json={
        "stream_id": sid, "role": "user", "content": f"Remember {SECRET} in vault.", "idem_key": "tv1"
    }).json()
    eid = ev.get("event_id") or ev["results"][0]["event_id"]
    # Insert a turn_vec row tied to this event (normal event_index path)
    vs.db.write(lambda c: (
        c.execute("INSERT OR REPLACE INTO turn_vec(event_id, stream_id, ts, vec) VALUES (?, ?, '2026-01-01T00:00:00Z', ?)",
                  (eid, sid, b"\x00" * 8)),
    ))
    mid = vs.db.write(lambda c: M.insert_item(
        c, namespace="buddy", type="personal", subtype="life_event", text=f"Remember {SECRET} in vault.",
        importance=0.8, trust="S0", privacy="private", source_module="buddy", extractor="user",
    ))
    vs.db.write(lambda c: c.execute("INSERT INTO provenance(mem_id, event_id) VALUES (?, ?)", (mid, eid)))
    assert vs.db.query_one("SELECT COUNT(*) c FROM turn_vec WHERE event_id=?", (eid,))["c"] == 1
    er = h.req("DELETE", f"/v1/memories/{mid}?mode=erase&cascade=true", who="ui")
    assert er.status_code == 200, er.text
    assert vs.db.query_one("SELECT COUNT(*) c FROM turn_vec WHERE event_id=?", (eid,))["c"] == 0


def test_ui_task_drawer_renders_actual_api_fields(h):
    """app.js openTask must consume t.items (kind=todo|next_step|blocker) and open_errors (first_line|signature)."""
    tid = h.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Drawer check"}).json()["task_id"]
    h.req("PATCH", f"/v1/tasks/{tid}", json={"ops": [
        {"op": "add_todo", "text": "Fix drawer fields"},
        {"op": "add_blocker", "text": "Waiting on API"},
    ]})
    task = h.req("GET", f"/v1/tasks/{tid}").json()
    assert "items" in task and any(x["kind"] == "todo" for x in task["items"])
    assert any(x["kind"] == "blocker" for x in task["items"])
    assert "open_errors" in task
    js = h.client.get("/ui/app.js").text
    assert "t.items" in js and 'x.kind === "blocker"' in js and "x.first_line" in js
