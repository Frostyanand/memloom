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
