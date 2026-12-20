"""The buddy vault: an encrypted database plus a full copy of the memory stack bound to it (plan 18.2, D-05, D-07).

`Vault.stack` is a shallow copy of the MemoryService whose `db`, ingest, embedder index, retriever, observer, memops and
sleep engine all point at `vault.db`, so the buddy reuses every code path of the main store. The key lives in RAM only while
unlocked; at rest it is DPAPI-protected (`keys/vault.key.dpapi`) and recoverable from a passphrase-wrapped kit.
"""
from __future__ import annotations

import copy
import logging
import threading
from pathlib import Path

from memfab import auth
from memfab.buddy import keys as K
from memfab.embed.index import NumpyIndex
from memfab.embed.pipeline import EmbedPipeline
from memfab.errors import ApiError, vault_locked
from memfab.ingest.pipeline import IngestService
from memfab.store import blocks as blockstore
from memfab.store import db as dbm
from memfab.store import tags as tagstore

log = logging.getLogger("memfab.vault")


class Vault:
    def __init__(self, svc):
        self.svc = svc
        self.paths = svc.paths
        self.db: dbm.Database | None = None
        self.stack = None
        self._key_hex: str | None = None
        self._lock = threading.Lock()
        self.last_error: str | None = None
        self.listeners: list = []          # called with ("unlock"|"lock") by hot cache / prefetch

    # ------------------------------------------------------------------ files
    @property
    def key_file(self) -> Path:
        return self.paths.keys_dir / "vault.key.dpapi"

    @property
    def kit_file(self) -> Path:
        return self.paths.keys_dir / "recovery-kit.txt"

    def initialised(self) -> bool:
        return self.key_file.exists() and self.paths.vault_db.exists()

    def state(self) -> str:
        if self.stack is not None:
            return "unlocked"
        return "locked" if (self.key_file.exists() or self.paths.vault_db.exists()) else "not_initialised"

    def _entropy(self) -> bytes | None:
        return None                                       # optional passphrase entropy is a later option (cfg.buddy.vault_passphrase)

    # ------------------------------------------------------------------ lifecycle
    def init(self, recovery_passphrase: str, *, kit_path: Path | None = None) -> dict:
        """Create the key, the encrypted database and the offline recovery kit. Refuses to overwrite an existing vault."""
        with self._lock:
            if self.key_file.exists() or self.paths.vault_db.exists():
                raise ApiError("conflict", "a vault already exists in this workspace", 409)
            key = K.new_key()
            try:
                kit = K.make_recovery_kit(key, recovery_passphrase)     # validates the passphrase before anything is written
            except K.KeyError_ as e:
                raise ApiError("invalid", str(e), 400) from e
            self.paths.keys_dir.mkdir(parents=True, exist_ok=True)
            self.key_file.write_bytes(K.dpapi_protect(key, self._entropy()))
            auth.restrict_file_to_user(self.key_file)
            target = Path(kit_path) if kit_path else self.kit_file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(kit, encoding="utf-8")
            dbm.migrate_vault(self.paths.vault_db, K.key_hex(key))
        self.unlock()
        return {"state": self.state(), "recovery_kit": str(target)}

    def unlock(self) -> dict:
        with self._lock:
            if self.stack is not None:
                return {"state": "unlocked"}
            if not self.key_file.exists():
                raise vault_locked()
            try:
                key = K.dpapi_unprotect(self.key_file.read_bytes(), self._entropy())
                self._open(K.key_hex(key))
            except (K.KeyError_, Exception) as e:  # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"
                self._key_hex = None
                raise vault_locked() from e
        self.last_error = None
        for fn in list(self.listeners):
            fn("unlock")
        return {"state": "unlocked"}

    def _open(self, key_hex: str) -> None:
        dbm.migrate_vault(self.paths.vault_db, key_hex, backup_dir=self.paths.backups_dir / "daily")
        db = dbm.Database(self.paths.vault_db, key=key_hex)
        try:
            stack = self._build(db)
        except BaseException:
            db.close()
            raise
        self.db, self.stack, self._key_hex = db, stack, key_hex

    def _build(self, db: dbm.Database):
        from memfab.memops import MemOps
        from memfab.observer.service import ObserverService
        from memfab.retrieval.search import Retriever
        from memfab.sleep.engine import SleepEngine
        from memfab.observer import triggers as obs_triggers

        svc = self.svc
        db.write(blockstore.seed_initial)
        db.write(tagstore.seed_tags)
        v = copy.copy(svc)
        v.vault_mode = True
        v.db = db
        v.raw = None
        v.ingest = IngestService(db, None, svc.cfg, on_event=svc.bus.publish)
        v.ingest.vault_mode = True
        v.ingest.on_observer_check = lambda conn, info: obs_triggers.check(conn, v.cfg, info["stream_id"], info["trigger"])
        v.embed = EmbedPipeline(db, svc.embedder, index=NumpyIndex(svc.embedder.dim))
        v.retriever = Retriever(v)
        v.retriever.reranker = None
        v.observer = ObserverService(v)
        v.memops = MemOps(v)
        v.sleep = SleepEngine(v)
        v.tap = None
        v.egress = None                                   # nothing leaves the device: no egress guard because no egress path
        v.vault = None
        return v

    def lock(self) -> dict:
        with self._lock:
            stack, db = self.stack, self.db
            self.stack, self.db, self._key_hex = None, None, None
        if db is not None:
            try:
                stack.ingest.assembler.flush_all()
            except Exception:  # noqa: BLE001
                pass
            db.close()
        for fn in list(self.listeners):
            fn("lock")
        return {"state": self.state()}

    def backup(self, keep: int = 7) -> Path | None:
        """Encrypted snapshot of the vault (VACUUM INTO keeps the key), rotated to the last `keep`. None while locked."""
        db = self.db
        if db is None:
            return None
        d = self.paths.backups_dir / "daily"
        d.mkdir(parents=True, exist_ok=True)
        from memfab import timeutil
        dest = d / f"vault-{timeutil.now().strftime('%Y%m%d')}.db"
        db.backup_to(dest)
        for old in sorted(d.glob("vault-2*.db"))[:-keep]:
            old.unlink(missing_ok=True)
        return dest

    def require(self):
        """The vault-bound service, or 423."""
        if self.stack is None:
            raise vault_locked()
        return self.stack

    # ------------------------------------------------------------------ recovery
    def recover(self, kit_text: str, passphrase: str) -> dict:
        """Restore access with the offline kit: re-protect the key for THIS Windows profile and open the database."""
        key = K.open_recovery_kit(kit_text, passphrase)
        if self.paths.vault_db.exists():
            try:                                           # the kit must belong to the vault that is on disk
                from memfab.store.db import connect
                connect(self.paths.vault_db, load_vec=False, key=K.key_hex(key)).close()
            except Exception as e:  # noqa: BLE001
                raise K.KeyError_("this recovery kit does not belong to the vault.db in this workspace") from e
        self.paths.keys_dir.mkdir(parents=True, exist_ok=True)
        self.key_file.write_bytes(K.dpapi_protect(key, self._entropy()))
        auth.restrict_file_to_user(self.key_file)
        return {"state": self.state(), "key_file": str(self.key_file)}
