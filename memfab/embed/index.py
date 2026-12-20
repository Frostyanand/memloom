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
    """Persistent sqlite-vec index with a per-bucket in-RAM NumPy float32 BLAS search cache.

    `memory_vec` in SQLite remains the durable source of truth (zero schema change, survives restarts and rebuilds).
    The scalar `vec0` scan takes ~309 ms at 150K x 768-d vectors; BLAS matmul over the exact same float32 vectors
    takes ~18 ms (~17x faster), meeting NFR-03/NFR-12 at 200K items without adding a second vector engine.
    """

    def __init__(self, dim: int, *, use_cache: bool = True):
        import threading

        self.dim = dim
        self.use_cache = use_cache
        self._lock = threading.Lock()
        self._loaded = False
        self._data_ver: int | None = None
        self._buckets: dict[str, _BucketMat] = {}
        self._rowid_bucket: dict[int, str] = {}

    def exists(self, conn: sqlite3.Connection) -> bool:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)).fetchone() is not None

    def ensure(self, conn: sqlite3.Connection) -> None:
        if not self.exists(conn):
            conn.execute(f"CREATE VIRTUAL TABLE {TABLE} USING vec0(mem_rowid INTEGER PRIMARY KEY, "
                         f"ns_bucket TEXT PARTITION KEY, embedding float[{self.dim}] distance_metric=cosine)")
            self.invalidate()

    def invalidate(self) -> None:
        """Drop the in-RAM cache so the next search reloads from SQLite."""
        with self._lock:
            self._loaded = False
            self._data_ver = None
            self._buckets.clear()
            self._rowid_bucket.clear()

    def drop(self, conn: sqlite3.Connection) -> None:
        if self.exists(conn):
            conn.execute(f"DROP TABLE {TABLE}")
        self.invalidate()

    def _load_locked(self, conn: sqlite3.Connection) -> None:
        raw_by_bucket: dict[str, list[tuple[int, bytes]]] = {}
        for rid, b, emb in conn.execute(f"SELECT mem_rowid, ns_bucket, embedding FROM {TABLE}"):
            if emb is None or len(emb) != self.dim * 4:
                continue
            raw_by_bucket.setdefault(b, []).append((int(rid), emb))
        self._buckets.clear()
        self._rowid_bucket.clear()
        for b, items in raw_by_bucket.items():
            bm = _BucketMat(self.dim, cap=max(64, len(items)))
            rids = np.fromiter((it[0] for it in items), dtype=np.int64, count=len(items))
            mat = np.frombuffer(b"".join(it[1] for it in items), dtype=np.float32).reshape(len(items), self.dim).copy()
            # Pre-normalize once so cosine similarity == dot product
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1.0, norms)
            mat /= norms
            bm.bulk_load(rids, mat)
            self._buckets[b] = bm
            for rid in rids:
                self._rowid_bucket[int(rid)] = b
        self._loaded = True
        try:
            self._data_ver = conn.execute("PRAGMA data_version").fetchone()[0]
        except Exception:  # noqa: BLE001
            self._data_ver = None

    def add(self, conn: sqlite3.Connection, rowid: int, bucket: str, vec: np.ndarray) -> None:
        v = np.asarray(vec, dtype=np.float32)
        conn.execute(f"DELETE FROM {TABLE} WHERE mem_rowid=?", (rowid,))
        conn.execute(f"INSERT INTO {TABLE}(mem_rowid, ns_bucket, embedding) VALUES (?,?,?)", (rowid, bucket, _blob(v)))
        if self.use_cache:
            nrm = float(np.linalg.norm(v))
            vn = (v / nrm) if nrm > 0 else v
            with self._lock:
                if self._loaded:
                    old_b = self._rowid_bucket.get(rowid)
                    if old_b is not None and old_b != bucket and old_b in self._buckets:
                        self._buckets[old_b].remove(rowid)
                    bm = self._buckets.get(bucket)
                    if bm is None:
                        bm = _BucketMat(self.dim)
                        self._buckets[bucket] = bm
                    bm.put(rowid, vn)
                    self._rowid_bucket[rowid] = bucket

    def remove(self, conn: sqlite3.Connection, rowid: int) -> None:
        conn.execute(f"DELETE FROM {TABLE} WHERE mem_rowid=?", (rowid,))
        if self.use_cache:
            with self._lock:
                if self._loaded:
                    b = self._rowid_bucket.pop(rowid, None)
                    if b is not None and b in self._buckets:
                        self._buckets[b].remove(rowid)

    def search(self, conn: sqlite3.Connection, vec: np.ndarray, k: int, buckets: list[str]) -> list[tuple[int, float]]:
        """-> [(rowid, cosine_similarity)] best first, across buckets."""
        if not self.exists(conn) or not buckets:
            return []
        uniq = list(dict.fromkeys(buckets))
        if not self.use_cache:
            return self._search_sql(conn, vec, k, uniq)
        q = np.asarray(vec, dtype=np.float32)
        nrm = float(np.linalg.norm(q))
        if nrm > 0:
            q = q / nrm
        with self._lock:
            if not self._loaded:
                self._load_locked(conn)
            out: list[tuple[int, float]] = []
            for b in uniq:
                bm = self._buckets.get(b)
                if bm is not None and bm.n > 0:
                    out += bm.top_k(q, k)
        out.sort(key=lambda t: -t[1])
        return out[:k]

    def _search_sql(self, conn: sqlite3.Connection, vec: np.ndarray, k: int, buckets: list[str]) -> list[tuple[int, float]]:
        out: list[tuple[int, float]] = []
        q = _blob(vec)
        for b in buckets:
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


class _BucketMat:
    """Contiguous float32 matrix for one `ns_bucket` with O(1) swap-remove."""

    def __init__(self, dim: int, cap: int = 128):
        self.dim = dim
        self.mat = np.zeros((cap, dim), dtype=np.float32)
        self.rowids = np.zeros(cap, dtype=np.int64)
        self.pos: dict[int, int] = {}
        self.n = 0

    def bulk_load(self, rids: np.ndarray, mat: np.ndarray) -> None:
        self.mat = mat
        self.rowids = rids
        self.n = len(rids)
        self.pos = {int(rids[i]): i for i in range(self.n)}

    def put(self, rowid: int, vec: np.ndarray) -> None:
        i = self.pos.get(rowid)
        if i is None:
            if self.n == self.mat.shape[0]:
                self.mat = np.vstack([self.mat, np.zeros_like(self.mat)])
                self.rowids = np.concatenate([self.rowids, np.zeros_like(self.rowids)])
            i = self.n
            self.n += 1
            self.pos[rowid] = i
            self.rowids[i] = rowid
        self.mat[i] = vec

    def remove(self, rowid: int) -> None:
        i = self.pos.pop(rowid, None)
        if i is None:
            return
        last = self.n - 1
        if i != last:
            self.mat[i] = self.mat[last]
            self.rowids[i] = self.rowids[last]
            self.pos[int(self.rowids[i])] = i
        self.n -= 1

    def top_k(self, q: np.ndarray, k: int) -> list[tuple[int, float]]:
        sims = self.mat[:self.n] @ q
        kk = min(k, self.n)
        top = np.argpartition(-sims, kk - 1)[:kk] if kk < self.n else np.arange(self.n)
        top = top[np.argsort(-sims[top])]
        return [(int(self.rowids[i]), float(sims[i])) for i in top]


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
