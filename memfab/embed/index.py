"""Vector index over sqlite-vec (plan 13.3). One KNN query per namespace bucket, then filtered in SQL."""
from __future__ import annotations

import sqlite3

import numpy as np

TABLE = "memory_vec"


def bucket_of(namespace: str) -> str:
    return namespace.split("/")[0]


def _blob(v: np.ndarray) -> bytes:
    return np.asarray(v, dtype=np.float32).tobytes()


class SqliteVecIndex:
    def __init__(self, dim: int):
        self.dim = dim

    def exists(self, conn: sqlite3.Connection) -> bool:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)).fetchone() is not None

    def ensure(self, conn: sqlite3.Connection) -> None:
        if not self.exists(conn):
            conn.execute(f"CREATE VIRTUAL TABLE {TABLE} USING vec0(mem_rowid INTEGER PRIMARY KEY, "
                         f"ns_bucket TEXT PARTITION KEY, embedding float[{self.dim}] distance_metric=cosine)")

    def drop(self, conn: sqlite3.Connection) -> None:
        if self.exists(conn):
            conn.execute(f"DROP TABLE {TABLE}")

    def add(self, conn: sqlite3.Connection, rowid: int, bucket: str, vec: np.ndarray) -> None:
        conn.execute(f"DELETE FROM {TABLE} WHERE mem_rowid=?", (rowid,))
        conn.execute(f"INSERT INTO {TABLE}(mem_rowid, ns_bucket, embedding) VALUES (?,?,?)", (rowid, bucket, _blob(vec)))

    def remove(self, conn: sqlite3.Connection, rowid: int) -> None:
        conn.execute(f"DELETE FROM {TABLE} WHERE mem_rowid=?", (rowid,))

    def search(self, conn: sqlite3.Connection, vec: np.ndarray, k: int, buckets: list[str]) -> list[tuple[int, float]]:
        """-> [(rowid, cosine_similarity)] best first, across buckets."""
        if not self.exists(conn) or not buckets:
            return []
        out: list[tuple[int, float]] = []
        q = _blob(vec)
        for b in dict.fromkeys(buckets):
            rows = conn.execute(f"SELECT mem_rowid, distance FROM {TABLE} WHERE embedding MATCH ? AND k=? "
                                "AND ns_bucket=?", (q, k, b)).fetchall()
            out += [(r["mem_rowid"], 1.0 - r["distance"]) for r in rows]
        out.sort(key=lambda t: -t[1])
        return out[:k]

    def count(self, conn: sqlite3.Connection) -> int:
        return conn.execute(f"SELECT COUNT(*) c FROM {TABLE}").fetchone()["c"] if self.exists(conn) else 0

    def get(self, conn: sqlite3.Connection, rowid: int) -> np.ndarray | None:
        if not self.exists(conn):
            return None
        v = conn.execute(f"SELECT embedding FROM {TABLE} WHERE mem_rowid=?", (rowid,)).fetchone()
        return np.frombuffer(v["embedding"], dtype=np.float32) if v is not None else None


class NumpyIndex:
    """Vault index (plan 13.3, D-08): vectors live in RAM as one float32 matrix and are brute-force scanned; the encrypted
    `vault_vec` table (float16) is the durable copy, loaded when the vault unlocks. Same interface as SqliteVecIndex."""

    def __init__(self, dim: int):
        import threading

        self.dim = dim
        self._lock = threading.Lock()
        self._loaded = False
        self._reset()

    def _reset(self) -> None:
        self._mat = np.zeros((1024, self.dim), dtype=np.float32)
        self._rowids = np.zeros(1024, dtype=np.int64)
        self._buckets: list[str] = []
        self._pos: dict[int, int] = {}
        self._n = 0

    def exists(self, conn) -> bool:
        return True

    def ensure(self, conn) -> None:
        with self._lock:
            if self._loaded:
                return
            self._reset()
            for r in conn.execute("SELECT mem_rowid, ns_bucket, vec FROM vault_vec"):
                v = np.frombuffer(r["vec"], dtype=np.float16)
                if v.shape[0] == self.dim:
                    self._put(int(r["mem_rowid"]), r["ns_bucket"], v.astype(np.float32))
            self._loaded = True

    def drop(self, conn) -> None:
        with self._lock:
            conn.execute("DELETE FROM vault_vec")
            self._reset()
            self._loaded = True

    def _put(self, rowid: int, bucket: str, vec: np.ndarray) -> None:
        i = self._pos.get(rowid)
        if i is None:
            if self._n == self._mat.shape[0]:
                self._mat = np.vstack([self._mat, np.zeros_like(self._mat)])
                self._rowids = np.concatenate([self._rowids, np.zeros_like(self._rowids)])
            i = self._n
            self._n += 1
            self._pos[rowid] = i
            self._rowids[i] = rowid
            self._buckets.append(bucket)
        self._mat[i] = vec
        self._buckets[i] = bucket

    def add(self, conn, rowid: int, bucket: str, vec: np.ndarray) -> None:
        v = np.asarray(vec, dtype=np.float32)
        conn.execute("INSERT OR REPLACE INTO vault_vec(mem_rowid, ns_bucket, vec) VALUES (?,?,?)",
                     (rowid, bucket, v.astype(np.float16).tobytes()))
        with self._lock:
            self._put(rowid, bucket, v)

    def remove(self, conn, rowid: int) -> None:
        conn.execute("DELETE FROM vault_vec WHERE mem_rowid=?", (rowid,))
        with self._lock:
            i = self._pos.pop(rowid, None)
            if i is None:
                return
            last = self._n - 1
            if i != last:                                        # move the last row into the hole
                self._mat[i] = self._mat[last]
                self._rowids[i] = self._rowids[last]
                self._buckets[i] = self._buckets[last]
                self._pos[int(self._rowids[i])] = i
            self._buckets.pop()
            self._n -= 1

    def search(self, conn, vec: np.ndarray, k: int, buckets: list[str]) -> list[tuple[int, float]]:
        if not buckets:
            return []
        q = np.asarray(vec, dtype=np.float32)
        with self._lock:
            n = self._n
            if n == 0:
                return []
            sims = self._mat[:n] @ q
            want = set(buckets)
            if not all(b in want for b in set(self._buckets)):                       # mask other buckets
                mask = np.fromiter((b in want for b in self._buckets), dtype=bool, count=n)
                sims = np.where(mask, sims, -2.0)
            k = min(k, n)
            top = np.argpartition(-sims, k - 1)[:k] if k < n else np.arange(n)
            top = top[np.argsort(-sims[top])]
            return [(int(self._rowids[i]), float(sims[i])) for i in top if sims[i] > -1.5]

    def get(self, conn, rowid: int) -> np.ndarray | None:
        with self._lock:
            i = self._pos.get(rowid)
            return None if i is None else self._mat[i].copy()

    def count(self, conn) -> int:
        return self._n
