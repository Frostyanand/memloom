import json

import pytest

from memfab import auth
from memfab.store import db as dbm
from memfab.store.raw import RawStore

pytestmark = pytest.mark.unit


def test_append_offsets_and_read(tmp_path):
    r = RawStore(tmp_path)
    rel = r.rel_path_for("st_X", "2026-12-18T01:00:00.000Z")
    assert rel == "raw/2026/12/st_X.jsonl"
    o1, l1 = r.append(rel, {"a": 1})
    o2, l2 = r.append(rel, {"b": "é"})
    assert o1 == 0 and o2 == l1
    assert r.read_at(rel, o2, l2) == {"b": "é"}
    got = list(r.iter_lines(rel))
    assert [g[2] for g in got] == [{"a": 1}, {"b": "é"}]
    assert b"\r\n" not in (tmp_path / rel).read_bytes()


def test_torn_tail_repair(tmp_path):
    r = RawStore(tmp_path)
    rel = "raw/2026/12/st_T.jsonl"
    r.append(rel, {"ok": 1})
    r.close()
    with open(tmp_path / rel, "ab") as f:
        f.write(b'{"partial": "line')
    assert [g[2] for g in r.iter_lines(rel)] == [{"ok": 1}]
    assert r.repair_torn_tail(rel) is True
    assert (tmp_path / rel).read_bytes().endswith(b"\n")
    assert (tmp_path / "logs" / "torn-lines.log").exists()
    assert r.repair_torn_tail(rel) is False
    o, _ = r.append(rel, {"after": 2})
    assert [g[2] for g in r.iter_lines(rel)] == [{"ok": 1}, {"after": 2}]


def test_blob_dedupe_roundtrip(tmp_path):
    r = RawStore(tmp_path)
    ref1, sha = r.put_blob("hello " * 5000)
    ref2, _ = r.put_blob("hello " * 5000)
    assert ref1 == ref2 and ref1 == f"blobs/{sha[:2]}/{sha}.zst"
    assert r.get_blob(ref1) == "hello " * 5000
    assert (tmp_path / ref1).stat().st_size < 1000
    r.delete_blob(ref1)
    assert r.get_blob(ref1) is None


@pytest.mark.parametrize("pattern,ns,ok", [
    ("dev/*", "dev/jarvis", True), ("dev/*", "dev", True), ("dev/*", "dev/a/b", True),
    ("dev/*", "devops/x", False), ("dev/jarvis", "dev/jarvis", True), ("dev/jarvis", "dev/jarvis/x", False),
    ("*", "buddy", True), ("user/prefs", "user/profile", False), ("life!share", "life", False),
    ("agent/*", "agent/audio-engine", True), ("master", "master", True), ("user/*", "user/profile", True)])
def test_pattern_matches(pattern, ns, ok):
    assert auth.pattern_matches(pattern, ns) is ok


def test_client_scopes_and_share():
    c = auth.Client("buddy", read_scopes=["buddy", "life"], write_scopes=["buddy", "life!share"])
    assert c.can_read("life") and c.can_write("buddy")
    assert not c.can_write("life") and c.can_share("life") and not c.can_share("buddy")
    with pytest.raises(auth.ScopeDenied):
        c.require_write("life")


def test_narrow_never_widens():
    c = auth.Client("dev", read_scopes=["dev/*", "user/prefs"])
    assert c.narrow(None) == ["dev/*", "user/prefs"]
    assert c.narrow(["dev/jarvis"]) == ["dev/jarvis"]
    assert c.narrow(["buddy"]) == []
    assert c.narrow(["buddy", "user/prefs"]) == ["user/prefs"]
    assert "buddy" not in c.narrow(["*"]) and "life" not in c.narrow(["*"])


def test_namespace_validation_and_privacy():
    assert auth.valid_namespace("dev/jarvis-x") and auth.valid_namespace("user/prefs")
    assert not auth.valid_namespace("dev/Jarvis") and not auth.valid_namespace("zzz/x") and not auth.valid_namespace("")
    assert auth.privacy_for_namespace("buddy") == "private"
    assert auth.privacy_for_namespace("life") == "personal"
    assert auth.privacy_for_namespace("user/profile") == "personal"
    assert auth.privacy_for_namespace("dev/x") == "normal"


def test_registry_issue_authenticate_revoke(tmp_path):
    p = tmp_path / "m.db"
    dbm.migrate(p)
    db = dbm.Database(p)
    reg = auth.ClientRegistry(db, tmp_path / "clients")
    tok = reg.issue("dev", ["dev/*"], ["dev/*"], user_facing=True)
    assert (tmp_path / "clients" / "dev.token").read_text() == tok
    c = reg.authenticate(tok)
    assert c and c.client_id == "dev" and c.user_facing and c.can_read("dev/x")
    assert reg.authenticate(tok + "x") is None and reg.authenticate("") is None
    row = db.query_one("select token_hash from api_client where client_id='dev'")
    assert row["token_hash"] != tok and len(row["token_hash"]) == 64  # only the hash is stored
    reg.revoke("dev")
    assert reg.authenticate(tok) is None
    with pytest.raises(ValueError):
        reg.issue("bad", ["nonsense/x"], [])
    toks = reg.issue_defaults()
    assert set(toks) >= {"buddy", "master", "Portable_Agentic-dev-kit"}
    devkit = reg.authenticate(toks["Portable_Agentic-dev-kit"])
    assert not devkit.can_read("buddy") and not devkit.can_read("life") and devkit.can_read("dev/jarvis")
    db.close()
