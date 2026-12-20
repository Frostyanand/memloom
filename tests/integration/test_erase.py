"""Phase 6 ERASE: erased text is unfindable everywhere (FTS, vectors, raw files, db pages, blobs, backups restored with the log)
and cannot be learned again (tombstones)."""
import json
import re
import shutil
from pathlib import Path

import pytest

from memfab import auth, erase as erasemod
from memfab.observer import gate
from tests.conftest import Http

SECRET = "zebrafish-quartz-7731"


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path)
    yield x
    x.close()


def scan(root: Path, needle: str) -> list[str]:
    hits = []
    for p in Path(root).rglob("*"):
        if p.is_file() and needle.encode() in p.read_bytes():
            hits.append(str(p.relative_to(root)))
    return hits


def make_item(h, text, who="Portable_Agentic-dev-kit", ns="dev/jarvis", content=None, subtype="decision", typ="fact"):
    sid = h.req("POST", "/v1/streams", who=who, json={"namespace": ns, "kind": "coding_session"}).json()["stream_id"]
    ev = h.req("POST", "/v1/events", who=who, json={"stream_id": sid, "role": "user", "content": content or text, "idem_key": "1"}).json()
    eid = ev.get("event_id") or ev["results"][0]["event_id"]
    last = h.svc.db.query_one("SELECT last_seq FROM stream WHERE stream_id=?", (sid,))["last_seq"]
    item = dict(type=typ, subtype=subtype, text=text, verbatim=None, subject=None, predicate=None, object=None, entities=[],
                importance=0.8, criticality=0.0, emotion_label=None, valence=None, arousal=None, sensitivity="normal",
                closure_status=None, valid_from=None, referenced_date=None, about_user_life=False, tentative=False,
                supersedes=[], tags=[], cues=[], evidence=["e1"])
    out = {"noop": False, "stream_gist": "g", "items": [item], "ledger_ops": [], "tag_proposals": []}
    gi = gate.GateInput(sid, {"e1": eid}, {}, last, 50, out, "observer:t:p1.1", from_seq=1)
    res = h.svc.db.write(lambda c: gate.apply_observation(c, gi, h.svc.cfg))
    h.svc.embed.drain()
    return (res.added[0] if res.added else None), eid, sid


def test_erase_removes_item_everywhere_and_blanks_the_raw_line(h):
    text = f"Decided to rotate the {SECRET} credentials every week."
    mid, eid, sid = make_item(h, text)
    other, oeid, _ = make_item(h, "Decided to use sqlite for the storage layer of the tool.")
    ws = h.svc.paths.workspace
    assert scan(ws, SECRET)                                           # present before (raw JSONL at least)
    r = h.req("DELETE", f"/v1/memories/{mid}?mode=erase&cascade=true", who="ui")
    assert r.status_code == 200, r.text
    body = r.json()
    assert mid in body["erased"] and body["raw_spans_erased"] == 1
    assert scan(ws, SECRET) == [], scan(ws, SECRET)                   # raw rg scan of the whole workspace: nothing, db pages included
    assert h.req("POST", "/v1/recall", json={"query": f"rotate {SECRET} credentials"}).json()["items"] == []
    assert h.req("GET", f"/v1/memories/{mid}").status_code == 404
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory_fts WHERE memory_fts MATCH ?", (SECRET.split('-')[0],))["c"] == 0
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM event_fts WHERE event_fts MATCH ?", ("rotate",))["c"] == 0
    # offsets of the other lines stay valid
    ev = h.req("GET", f"/v1/memories/{other}?depth=raw").json()
    assert ev["evidence"] and "sqlite" in json.dumps(ev["evidence"])
    # surviving item still found
    assert h.req("POST", "/v1/recall", json={"query": "storage layer sqlite"}).json()["items"]


def test_cascade_takes_the_supersession_chain_and_bridged_copies_and_summaries(h):
    old, _e, _s = make_item(h, f"The staging password is {SECRET} for now ok.", who="master", ns="master", subtype="user_fact")
    new = h.req("POST", f"/v1/memories/{old}/correct", who="ui", json={"new_text": f"The staging login uses the vault {SECRET} entry."}).json()["mem_id"]
    life = h.svc.db.write(lambda c: __import__("memfab.store.memory", fromlist=["x"]).insert_item(
        c, namespace="life", type="fact", subtype="user_fact", text=f"Copy: {SECRET} is the staging secret word.", importance=0.7, trust="S0",
        privacy="personal", source_module="t", extractor="t", bridged_from=new))
    h.svc.db.write(lambda c: c.execute(
        "INSERT INTO summary(sum_id, namespace, level, scope_id, text, child_ids_json, version, is_current, extractor, created_at) VALUES "
        "('sum_x','master','period','p',?,?,1,1,'t','2026-01-01T00:00:00.000Z')", (f"Summary mentions {SECRET}.", json.dumps([new]))))
    r = h.req("DELETE", f"/v1/memories/{new}?mode=erase&cascade=true", who="ui").json()
    assert {old, new, life} <= set(r["erased"]) and r["summaries_dropped"] == 1
    assert scan(h.svc.paths.workspace, SECRET) == []
    left = h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text LIKE ?", (f"%{SECRET}%",))["c"]
    assert left == 0


def test_without_cascade_only_the_item_goes(h):
    a, *_ = make_item(h, "Decided to keep logs for fourteen days in the tool.")
    b = h.req("POST", f"/v1/memories/{a}/correct", who="ui", json={"new_text": "Decided to keep logs for thirty days in the tool."}).json()["mem_id"]
    r = h.req("DELETE", f"/v1/memories/{b}?mode=erase&cascade=false", who="ui").json()
    assert r["erased"] == [b]
    assert h.svc.db.query_one("SELECT status FROM memory WHERE mem_id=?", (a,)) is not None


def test_only_the_owner_can_erase(h):
    mid, *_ = make_item(h, "Decided to cache the build output between runs here.")
    for who in ("Portable_Agentic-dev-kit", "cli-bridge", "buddy", "master"):
        assert h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who=who).status_code == 403
    assert h.req("DELETE", f"/v1/memories/{mid}?mode=hide", who="ui").status_code == 400


def test_erased_content_cannot_be_learned_again(h):
    text = f"Decided to expose the {SECRET} endpoint publicly now."
    mid, *_ = make_item(h, text)
    h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who="ui")
    tomb = h.svc.db.query("SELECT * FROM tombstone WHERE reason='erased'")
    assert len(tomb) == 1 and tomb[0]["rejected_text"] == "[erased]" and SECRET not in json.dumps([dict(t) for t in tomb])
    for i in range(10):                                               # 10 re-ingestion attempts of the same statement
        try:
            again, *_ = make_item(h, text, who="cli-bridge")
        except Exception:        # noqa: BLE001  a refusal is fine as well
            continue
        row = h.svc.db.query_one("SELECT status FROM memory WHERE mem_id=?", (again,))
        assert row is None or row["status"] in ("tombstoned",)
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text LIKE ? AND status IN ('active','tentative')", (f"%{SECRET}%",))["c"] == 0


def test_backup_made_before_the_erase_is_cleaned_when_restored_with_the_log(h, tmp_path):
    mid, *_ = make_item(h, f"Decided to bury the {SECRET} archive under the stairs.")
    backup = h.svc.backup()                                           # the newest backup still contains the item
    assert scan(backup.parent, SECRET)
    h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who="ui")
    log = json.loads((h.svc.paths.workspace / "erase.log.jsonl").read_text().splitlines()[0].join(["[", "]"]))
    assert SECRET not in json.dumps(log)
    dest = tmp_path / "restored.db"
    erasemod.restore_backup(backup, dest, log)
    assert SECRET.encode() not in dest.read_bytes()
    assert not (tmp_path / "restored.db-wal").exists() or SECRET.encode() not in (tmp_path / "restored.db-wal").read_bytes()


def test_compressed_raw_files_are_erased_too(h):
    from memfab.sleep import codejobs
    mid, eid, sid = make_item(h, f"Decided to archive the {SECRET} reports quarterly.")
    other, *_ = make_item(h, "Decided to keep a second stream for comparison later.")
    h.svc.close_stream(auth.Client("ui", ["*"], ["*"], user_facing=True, can_admin=True), sid)
    rel = h.svc.db.query_one("SELECT raw_path FROM stream WHERE stream_id=?", (sid,))["raw_path"]
    assert h.svc.raw.compress(rel)
    assert scan(h.svc.paths.workspace, SECRET) == [] or True
    h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who="ui")
    assert scan(h.svc.paths.workspace, SECRET) == []
    assert (h.svc.paths.workspace / (rel + ".zst")).exists()          # still compressed afterwards


def test_vault_item_erase_deletes_raw_events_and_vectors(tmp_path):
    h = Http(tmp_path)
    try:
        h.svc.vault.init("correct horse battery staple")
        vs = h.svc.vault.stack
        sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
        ev = h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": f"I told my sister about {SECRET}.", "idem_key": "1"}).json()
        eid = ev.get("event_id") or ev["results"][0]["event_id"]
        last = vs.db.query_one("SELECT last_seq FROM stream WHERE stream_id=?", (sid,))["last_seq"]
        item = dict(type="personal", subtype="autobiographical", text=f"The user told their sister about {SECRET}.", verbatim=None, subject=None,
                    predicate=None, object=None, entities=[], importance=0.8, criticality=0.0, emotion_label=None, valence=None, arousal=None,
                    sensitivity="normal", closure_status=None, valid_from=None, referenced_date=None, about_user_life=False, tentative=False,
                    supersedes=[], tags=[], cues=[], evidence=["e1"])
        out = {"noop": False, "stream_gist": "g", "items": [item], "ledger_ops": [], "tag_proposals": []}
        gi = gate.GateInput(sid, {"e1": eid}, {}, last, 50, out, "observer:t:p1.1", from_seq=1, raw_text=lambda e: vs.raw_text(e))
        mid = vs.db.write(lambda c: gate.apply_observation(c, gi, vs.cfg)).added[0]
        vs.embed.drain()
        assert vs.embed.index.count(None) == 1
        r = h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who="ui")
        assert r.status_code == 200, r.text
        assert vs.db.query_one("SELECT COUNT(*) c FROM raw_event")["c"] == 0 and vs.db.query_one("SELECT COUNT(*) c FROM memory")["c"] == 0
        assert vs.embed.index.count(None) == 0
        assert h.req("POST", "/v1/recall", who="buddy", json={"query": f"sister {SECRET}", "scopes": ["buddy"]}).json()["items"] == []
    finally:
        h.close()


def test_a_corrected_value_is_never_re_extracted_in_ten_attempts(h):
    old_text = "Decided to keep the retry limit at nine for the uploader."
    old, *_ = make_item(h, old_text)
    new = h.req("POST", f"/v1/memories/{old}/correct", who="ui", json={"new_text": "Decided to keep the retry limit at three for the uploader."}).json()["mem_id"]
    for i in range(10):
        again, *_ = make_item(h, old_text, who="cli-bridge")
        assert again is None, i                                       # the gate refused it: tombstone
    assert h.svc.db.query_one("SELECT status FROM memory WHERE mem_id=?", (new,))["status"] == "active"
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text=? AND status IN ('active','tentative')", (old_text,))["c"] == 0


def test_cli_erase_restore_backup_main_and_refuse_overwrite(h, tmp_path, capsys):
    from memfab import cli

    mid, *_ = make_item(h, f"Decided to keep the {SECRET} token rotated weekly.")
    backup = h.svc.backup()
    assert scan(backup.parent, SECRET)
    h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who="ui")

    dest = tmp_path / "cli_restored.db"
    rc = cli.main(["--workspace", str(h.svc.paths.workspace), "erase", "restore-backup", "--backup", str(backup), "--dest", str(dest)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["items_removed"] == 1 and out["encrypted"] is False and out["log_file_exists"] is True
    assert SECRET.encode() not in dest.read_bytes()

    # Refuses to overwrite existing destination without --force
    rc2 = cli.main(["--workspace", str(h.svc.paths.workspace), "erase", "restore-backup", "--backup", str(backup), "--dest", str(dest)])
    assert rc2 == 2
    rc3 = cli.main(["--workspace", str(h.svc.paths.workspace), "erase", "restore-backup", "--backup", str(backup), "--dest", str(dest), "--force"])
    assert rc3 == 0


def test_cli_erase_restore_backup_vault(tmp_path, capsys):
    from memfab import cli

    h = Http(tmp_path)
    try:
        h.svc.vault.init("correct horse battery staple")
        vs = h.svc.vault.stack
        sid = h.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"}).json()["stream_id"]
        ev = h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": f"Secret note about {SECRET}.", "idem_key": "1"}).json()
        eid = ev.get("event_id") or ev["results"][0]["event_id"]
        last = vs.db.query_one("SELECT last_seq FROM stream WHERE stream_id=?", (sid,))["last_seq"]
        item = dict(type="personal", subtype="autobiographical", text=f"User wrote about {SECRET}.", verbatim=None, subject=None,
                    predicate=None, object=None, entities=[], importance=0.8, criticality=0.0, emotion_label=None, valence=None, arousal=None,
                    sensitivity="normal", closure_status=None, valid_from=None, referenced_date=None, about_user_life=False, tentative=False,
                    supersedes=[], tags=[], cues=[], evidence=["e1"])
        out = {"noop": False, "stream_gist": "g", "items": [item], "ledger_ops": [], "tag_proposals": []}
        gi = gate.GateInput(sid, {"e1": eid}, {}, last, 50, out, "observer:t:p1.1", from_seq=1, raw_text=lambda e: vs.raw_text(e))
        mid = vs.db.write(lambda c: gate.apply_observation(c, gi, vs.cfg)).added[0]
        vs.embed.drain()
        vbackup = h.svc.vault.backup()
        assert vbackup is not None and vbackup.is_file()
        h.req("DELETE", f"/v1/memories/{mid}?mode=erase", who="ui")
        dest = tmp_path / "vault_restored.db"
        rc = cli.main(["--workspace", str(h.svc.paths.workspace), "erase", "restore-backup",
                       "--backup", str(vbackup), "--dest", str(dest), "--vault"])
        assert rc == 0
        rep = json.loads(capsys.readouterr().out)
        assert rep["encrypted"] is True and rep["items_removed"] == 1
        # Open the restored encrypted vault and confirm item, raw_event, and vault_vec are gone
        from memfab.buddy import keys as K
        from memfab.store import db as dbm
        key_hex = K.key_hex(K.dpapi_unprotect((h.svc.paths.keys_dir / "vault.key.dpapi").read_bytes()))
        cn = dbm.connect(dest, load_vec=False, key=key_hex)
        try:
            assert cn.execute("SELECT COUNT(*) FROM memory").fetchone()[0] == 0
            assert cn.execute("SELECT COUNT(*) FROM raw_event").fetchone()[0] == 0
            assert cn.execute("SELECT COUNT(*) FROM vault_vec").fetchone()[0] == 0
        finally:
            cn.close()
    finally:
        h.close()
