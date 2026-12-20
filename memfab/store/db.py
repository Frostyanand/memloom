"""SQLite access: pragmas, single writer thread per database, read connections, migrations (plan 8.1, D-03)."""
from __future__ import annotations

import asyncio
import queue
import re
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, TypeVar

from memfab import timeutil

T = TypeVar("T")

PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA busy_timeout=5000",
    "PRAGMA foreign_keys=ON",
    "PRAGMA secure_delete=ON",                     # erased text must not linger in freed pages (plan 22.5)
    "PRAGMA temp_store=MEMORY",
    "PRAGMA mmap_size=268435456",
    "PRAGMA cache_size=-65536",
)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


def connect(path: Path | str, *, load_vec: bool = True, read_only: bool = False, key: str | None = None):
    """Open a connection with the fabric pragmas. Autocommit mode: callers manage transactions.
    `key` (64 hex chars) opens the file as a SQLCipher database (the buddy vault); a wrong key raises on first use."""
    uri = f"file:{Path(path).as_posix()}?mode=ro" if read_only else None
    if key is not None:
        from sqlcipher3 import dbapi2 as cipher

        conn = cipher.connect(uri or str(path), uri=bool(uri), isolation_level=None, check_same_thread=False, timeout=5.0)
        conn.execute(f"PRAGMA key = \"x'{key}'\"")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()          # fails here, not later, on a wrong key
        conn.row_factory = cipher.Row
        load_vec = False                                                         # the vault uses an in-RAM numpy index
    else:
        conn = sqlite3.connect(uri or str(path), uri=bool(uri), isolation_level=None, check_same_thread=False,
                               timeout=5.0)
        conn.row_factory = sqlite3.Row
    for p in PRAGMAS:
        if read_only and p.startswith("PRAGMA journal_mode"):
            continue
        conn.execute(p)
    if load_vec:
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except Exception:  # pragma: no cover - vec optional until embeddings are used
            pass
    return conn


class WriterClosed(RuntimeError):
    pass


class Database:
    """One database file with a dedicated writer thread (single writer) and thread-local readers."""

    def __init__(self, path: Path | str, *, load_vec: bool = True, key: str | None = None):
        self.path = Path(path)
        self.load_vec = load_vec
        self.key = key
        self._q: queue.Queue = queue.Queue()
        self._closed = False
        self._local = threading.local()
        self._readers: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        self._conn = connect(self.path, load_vec=load_vec, key=key)
        self._thread = threading.Thread(target=self._run, name=f"writer:{self.path.name}", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ writer
    def _run(self) -> None:
        conn = self._conn
        while True:
            item = self._q.get()
            if item is None:
                break
            fn, done = item
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    result = fn(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                done(result, None)
            except BaseException as e:  # noqa: BLE001 - propagate to waiter
                done(None, e)
        conn.close()

    def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run fn(conn) inside BEGIN IMMEDIATE..COMMIT on the writer thread and wait for the result."""
        if self._closed:
            raise WriterClosed(str(self.path))
        ev = threading.Event()
        box: list[Any] = [None, None]

        def done(res, err):
            box[0], box[1] = res, err
            ev.set()

        self._q.put((fn, done))
        ev.wait()
        if box[1] is not None:
            raise box[1]
        return box[0]

    def fire(self, fn: Callable[[sqlite3.Connection], Any]) -> None:
        """Queue a write without waiting (access logs, usage counters). Failures are logged, never raised."""
        if self._closed:
            return

        def done(res, err):
            if err is not None:
                import logging
                logging.getLogger("memfab.db").warning("fire-and-forget write failed: %s", err)

        self._q.put((fn, done))

    async def awrite(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise WriterClosed(str(self.path))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()

        def done(res, err):
            def _set():
                if fut.cancelled():
                    return
                if err is not None:
                    fut.set_exception(err)
                else:
                    fut.set_result(res)

            loop.call_soon_threadsafe(_set)

        self._q.put((fn, done))
        return await fut

    @property
    def pending_writes(self) -> int:
        return self._q.qsize()

    # ------------------------------------------------------------------ readers
    def read(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self.path, load_vec=self.load_vec, key=self.key)
            conn.execute("PRAGMA query_only=ON")
            self._local.conn = conn
            with self._readers_lock:
                self._readers.append(conn)
        return conn

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.read().execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.read().execute(sql, params).fetchone()

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._q.put(None)
        self._thread.join(timeout=10)
        with self._readers_lock:
            for c in self._readers:
                try:
                    c.close()
                except Exception:
                    pass
            self._readers.clear()

    def checkpoint(self) -> None:
        def _do(conn):
            conn.execute("COMMIT")                      # the writer wraps us in BEGIN IMMEDIATE; a checkpoint needs none
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            finally:
                conn.execute("BEGIN IMMEDIATE")

        self.write(_do)

    def vacuum(self) -> None:
        """Rewrite the file so freed pages are gone (used after an erase)."""
        def _do(conn):
            conn.execute("COMMIT")
            try:
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            finally:
                conn.execute("BEGIN IMMEDIATE")

        self.write(_do)

    def backup_to(self, dest: Path) -> Path:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        # VACUUM INTO must run outside a transaction; use the writer conn through a raw path
        def _do(conn: sqlite3.Connection):
            conn.execute("COMMIT")  # writer wrapped us in BEGIN IMMEDIATE; leave it for VACUUM
            try:
                conn.execute(f"VACUUM INTO '{dest.as_posix()}'")
            finally:
                conn.execute("BEGIN IMMEDIATE")

        self.write(_do)
        return dest


# ---------------------------------------------------------------------- migrations
_VER = re.compile(r"^v?(\d{4})_.*\.sql$")


def migration_files(directory: Path = MIGRATIONS_DIR, prefix_v: bool = False) -> list[tuple[int, Path]]:
    out = []
    for p in sorted(directory.glob("*.sql")):
        m = _VER.match(p.name)
        if not m:
            continue
        if prefix_v != p.name.startswith("v"):
            continue
        out.append((int(m.group(1)), p))
    return out


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone()
    if not row:
        return 0
    r = conn.execute("SELECT MAX(version) AS v FROM schema_version WHERE version < 1000").fetchone()
    return int(r["v"] or 0)


VAULT_VERSION_BASE = 1000      # vault-only migrations (v0001_*.sql) are recorded as 1001, 1002, ...


def migrate_vault(path: Path | str, key: str, *, backup_dir: Path | None = None) -> int:
    """The vault has the same core schema as memory.db (migrations 0001-...) plus its own tables (v0001_*.sql)."""
    migrate(path, backup_dir=backup_dir, load_vec=False, key=key)
    return migrate(path, backup_dir=backup_dir, prefix_v=True, load_vec=False, key=key, version_base=VAULT_VERSION_BASE)


def migrate(path: Path | str, *, backup_dir: Path | None = None, directory: Path = MIGRATIONS_DIR,
            prefix_v: bool = False, load_vec: bool = True, key: str | None = None, version_base: int = 0) -> int:
    """Apply pending numbered migrations (backup first when the DB already has data). Returns version."""
    path = Path(path)
    existed = path.exists() and path.stat().st_size > 0
    conn = connect(path, load_vec=load_vec, key=key)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL)")
        cur = current_version(conn)
        if version_base:
            cur_v = [r[0] for r in conn.execute("SELECT version FROM schema_version WHERE version > ?", (version_base,))]
            cur = max(cur_v) - version_base if cur_v else 0
        pending = [(v, p) for v, p in migration_files(directory, prefix_v) if v > cur]
        if not pending:
            return cur + version_base if version_base else cur
        if existed and cur > 0 and backup_dir is not None:
            backup_dir = Path(backup_dir)
            backup_dir.mkdir(parents=True, exist_ok=True)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            shutil.copy2(path, backup_dir / f"{path.stem}-premigrate-v{cur}.db")      # (encrypted files copy as-is)
        for v, p in pending:
            sql = p.read_text(encoding="utf-8")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _split_sql(sql):
                    conn.execute(stmt)
                conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                             (v + version_base, timeutil.now_iso()))
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"integrity_check failed after migration: {ok}")
        return current_version(conn)
    finally:
        conn.close()


def _only_comments(s: str) -> bool:
    return all(not ln.strip() or ln.strip().startswith("--") for ln in s.splitlines())


def _split_sql(sql: str) -> list[str]:
    """Split a script into statements; cuts only at ';' where sqlite3.complete_statement agrees."""
    stmts, start = [], 0
    for m in re.finditer(";", sql):
        chunk = sql[start:m.end()]
        if sqlite3.complete_statement(chunk):
            if not _only_comments(chunk):
                stmts.append(chunk.strip())
            start = m.end()
    tail = sql[start:]
    if tail.strip() and not _only_comments(tail):
        stmts.append(tail.strip())
    return stmts
