"""Phase 5.1/5.2: the encrypted vault, its key handling, and routing buddy traffic into it (real SQLCipher, real DPAPI)."""
import os
import sqlite3
from pathlib import Path

import pytest

from memfab.buddy import keys as K
from memfab.errors import ApiError
from tests.conftest import Http

PASS = "correct horse battery staple"
SECRET = "my grandmother Zorblatt taught me to bake plum bread"


def _scan_for(root: Path, needle: bytes) -> list[str]:
    hits = []
    for p in root.rglob("*"):
        if p.is_file():
            try:
                if needle in p.read_bytes():
                    hits.append(str(p.relative_to(root)))
            except OSError:
                pass
    return hits


@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path)
    yield x
    x.close()


def buddy_stream(h, who="buddy"):
    r = h.req("POST", "/v1/streams", who=who, json={"namespace": "buddy", "kind": "chat"})
    return r


def test_dpapi_round_trip_and_entropy():
    k = K.new_key()
    blob = K.dpapi_protect(k)
    assert blob != k and K.dpapi_unprotect(blob) == k
    with pytest.raises(K.KeyError_):
        K.dpapi_unprotect(K.dpapi_protect(k, b"entropy-a"), b"entropy-b")


def test_recovery_kit_round_trip_and_wrong_passphrase():
    k = K.new_key()
    kit = K.make_recovery_kit(k, PASS, scrypt_n=2 ** 12)
    assert K.open_recovery_kit(kit, PASS) == k
    with pytest.raises(K.KeyError_):
        K.open_recovery_kit(kit, "wrong passphrase here")
    with pytest.raises(K.KeyError_):
        K.make_recovery_kit(k, "short")
    assert "OFFLINE" in kit and k.hex() not in kit


def test_buddy_is_locked_until_the_vault_exists(h):
    assert h.svc.vault.state() == "not_initialised"
    r = buddy_stream(h)
    assert r.status_code == 423 and r.json()["error"]["code"] == "vault_locked"


def test_init_creates_an_encrypted_file_and_buddy_content_never_touches_the_normal_store(h):
    out = h.svc.vault.init(PASS)
    assert out["state"] == "unlocked" and Path(out["recovery_kit"]).is_file()
    sid = buddy_stream(h).json()["stream_id"]
    assert sid.startswith("sb_")
    r = h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "kind": "message", "content": SECRET,
                                                      "idem_key": "t1"})
    assert r.status_code == 202, r.text
    ws = h.svc.paths.workspace
    needle = b"Zorblatt"
    assert needle in h.svc.vault.stack.raw_text(r.json()["results"][0]["event_id"]).encode()
    h.svc.vault.lock()                                         # closing checkpoints the WAL into the (encrypted) file
    h.svc.db.checkpoint()
    leaks = _scan_for(ws, needle)
    assert leaks == [], f"plaintext buddy text found in: {leaks}"             # vault.db, its WAL, memory.db, raw/, blobs/ ...
    head = (ws / "vault.db").read_bytes()[:16]
    assert head != b"SQLite format 3\x00"
    with pytest.raises(sqlite3.DatabaseError):
        sqlite3.connect(ws / "vault.db").execute("select count(*) from sqlite_master").fetchone()


def test_lock_returns_423_and_unlock_restores_everything(h):
    h.svc.vault.init(PASS)
    sid = buddy_stream(h).json()["stream_id"]
    h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": "hello there friend", "idem_key": "a"})
    h.svc.vault.lock()
    assert h.svc.vault.state() == "locked"
    r = h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": "hi", "idem_key": "b"})
    assert r.status_code == 423
    assert h.req("GET", f"/v1/streams/{sid}", who="buddy").status_code == 423
    h.svc.vault.unlock()
    assert h.req("GET", f"/v1/streams/{sid}", who="buddy").status_code == 200
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM raw_event")["c"] == 1


def test_a_second_init_never_overwrites_an_existing_vault(h):
    h.svc.vault.init(PASS)
    with pytest.raises(ApiError):
        h.svc.vault.init("another passphrase entirely")


def test_other_clients_cannot_write_or_read_the_buddy_namespace(h):
    h.svc.vault.init(PASS)
    for who in ("Portable_Agentic-dev-kit", "cli-bridge", "audio-engine"):
        r = h.req("POST", "/v1/streams", who=who, json={"namespace": "buddy", "kind": "chat"})
        assert r.status_code == 403, (who, r.status_code, r.text)


def test_recovery_kit_restores_a_vault_after_the_dpapi_key_is_lost(h):
    out = h.svc.vault.init(PASS)
    sid = buddy_stream(h).json()["stream_id"]
    h.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": SECRET, "idem_key": "k1"})
    h.svc.vault.lock()
    h.svc.vault.key_file.unlink()                               # a reinstall / new Windows profile: DPAPI key is gone
    assert h.svc.vault.state() == "locked"
    with pytest.raises(ApiError):
        h.svc.vault.unlock()
    kit = Path(out["recovery_kit"]).read_text(encoding="utf-8")
    with pytest.raises(K.KeyError_):
        h.svc.vault.recover(kit, "not the passphrase at all")
    h.svc.vault.recover(kit, PASS)
    h.svc.vault.unlock()
    assert h.svc.vault.stack.db.query_one("SELECT COUNT(*) c FROM raw_event")["c"] == 1


def test_a_kit_from_a_different_vault_is_refused(h, tmp_path):
    h.svc.vault.init(PASS)
    other = K.make_recovery_kit(K.new_key(), PASS, scrypt_n=2 ** 12)
    h.svc.vault.lock()
    with pytest.raises(K.KeyError_):
        h.svc.vault.recover(other, PASS)


def test_vault_survives_a_restart_of_the_service(tmp_path):
    a = Http(tmp_path)
    a.svc.vault.init(PASS)
    sid = buddy_stream(a).json()["stream_id"]
    a.req("POST", "/v1/events", who="buddy", json={"stream_id": sid, "role": "user", "content": "persisted line", "idem_key": "p"})
    a.svc.close()
    from memfab import config as _c, paths as _p
    from memfab.service import MemoryService
    p = _p.resolve(module_dir=tmp_path / "mod", env={}, workspace_override=str(tmp_path / "ws"))
    svc2 = MemoryService(p, _c.load_config(None, env={"MEMFAB_SERVER__DURABILITY": "flush"}))
    try:
        assert svc2.vault.state() == "unlocked"                   # auto-unlock through DPAPI, silently
        assert svc2.vault.stack.db.query_one("SELECT COUNT(*) c FROM raw_event")["c"] == 1
    finally:
        svc2.close()


def test_vault_backup_is_encrypted_with_the_same_key_and_rotates(tmp_path):
    from memfab.store import db as dbm
    from memfab.buddy import keys as K
    h = Http(tmp_path)
    try:
        h.svc.vault.init(PASS)
        vs = h.svc.vault.stack
        vs.db.write(lambda c: c.execute("UPDATE block SET text='secret companion note' WHERE label='user_card'"))
        dest = h.svc.vault.backup()
        assert dest.exists() and b"secret companion note" not in dest.read_bytes() and b"SQLite format 3" not in dest.read_bytes()[:16]
        key = K.key_hex(K.dpapi_unprotect(h.svc.vault.key_file.read_bytes(), None))
        conn = dbm.connect(dest, load_vec=False, key=key)
        assert "secret companion note" in conn.execute("SELECT text FROM block WHERE label='user_card'").fetchone()[0]
        conn.close()
        for i in range(10):
            (dest.parent / f"vault-2020010{i}.db").write_bytes(b"x")
        h.svc.vault.backup()
        assert len(list(dest.parent.glob("vault-2*.db"))) == 7
    finally:
        h.close()


def test_vault_admin_endpoints_status_lock_unlock_and_admin_only(tmp_path):
    h = Http(tmp_path)
    try:
        assert h.req("GET", "/v1/admin/vault", who="ui").json()["state"] == "not_initialised"
        assert h.req("POST", "/v1/admin/vault/init", who="ui", json={"recovery_passphrase": "short"}).status_code in (400, 422)
        assert h.req("POST", "/v1/admin/vault/init", who="ui", json={"recovery_passphrase": PASS}).json()["state"] == "unlocked"
        assert h.req("POST", "/v1/admin/vault/lock", who="ui").json()["state"] == "locked"
        assert h.req("POST", "/v1/buddy/turn-context", who="buddy", json={"text": "hi"}).status_code == 423
        assert h.req("POST", "/v1/admin/vault/unlock", who="ui").json()["state"] == "unlocked"
        for who in ("buddy", "Portable_Agentic-dev-kit", "cli-bridge"):
            assert h.req("GET", "/v1/admin/vault", who=who).status_code == 403
            assert h.req("POST", "/v1/admin/vault/lock", who=who).status_code == 403
    finally:
        h.close()
