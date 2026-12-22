"""`memfab rebuild --from-raw` (plan 23.6, REB): rebuild every derived table in a fresh workspace from the raw JSONL.

Authoritative data that cannot be derived is carried over: clients and their tokens, stream headers (namespace, kind, task,
privacy ...), owner blocks, tombstones. Everything else is rebuilt: event index (L1: filtered text, ledgers), then the
Observer is re-run over every stream (same models, temperature 0), then embeddings. The caller decides whether to swap
the result in; nothing in the source workspace is touched.
"""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from memfab import paths as pathsmod
from memfab.observer import triggers
from memfab.store import jobs as jobstore

KEEP_BLOCK_SQL = "scope NOT LIKE 'preamble:%' AND scope NOT LIKE 'task:%' AND scope NOT LIKE 'routine:%'"


def _copy_rows(src: sqlite3.Connection, conn, table: str, where: str = "1=1", override: dict | None = None) -> int:
    rows = src.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()
    n = 0
    for r in rows:
        d = dict(r)
        d.update(override or {})
        cols = list(d)
        conn.execute(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(d.values()))
        n += 1
    return n


def rebuild_from_raw(src_ws: Path, dest_ws: Path, cfg, *, module_dir: Path, llm=None, observe: bool = True,
                     max_jobs: int = 100000) -> dict:
    from memfab.service import MemoryService

    src_ws, dest_ws = Path(src_ws), Path(dest_ws)
    if dest_ws.exists() and any(dest_ws.iterdir()):
        raise FileExistsError(f"{dest_ws} is not empty")
    dest_ws.mkdir(parents=True, exist_ok=True)
    for sub in ("raw", "blobs"):
        if (src_ws / sub).exists():
            shutil.copytree(src_ws / sub, dest_ws / sub)
    if (src_ws / "clients").exists():
        shutil.copytree(src_ws / "clients", dest_ws / "clients")
    if (src_ws / "keys").exists():
        shutil.copytree(src_ws / "keys", dest_ws / "keys")
    for name in ("erase.log.jsonl", "erase.vault.log.jsonl", "vault.db", "config.toml"):
        if (src_ws / name).is_file():
            shutil.copy2(src_ws / name, dest_ws / name)
    p = pathsmod.resolve(module_dir=module_dir, env={}, workspace_override=str(dest_ws))
    svc = MemoryService(p, cfg)
    stats: dict = {}
    try:
        src = sqlite3.connect(f"file:{(src_ws / 'memory.db').as_posix()}?mode=ro", uri=True, check_same_thread=False)
        src.row_factory = sqlite3.Row

        def _seed(conn):
            conn.execute("DELETE FROM api_client")
            out = {"api_client": _copy_rows(src, conn, "api_client")}
            out["stream"] = _copy_rows(src, conn, "stream", override={"last_seq": 0, "observed_seq": 0, "upgraded_seq": 0,
                                                                      "unobserved_tokens": 0})
            out["block"] = _copy_rows(src, conn, "block", KEEP_BLOCK_SQL)
            out["block_history"] = _copy_rows(src, conn, "block_history",
                                              "block_id IN (SELECT block_id FROM block WHERE " + KEEP_BLOCK_SQL + ")")
            out["tombstone"] = _copy_rows(src, conn, "tombstone")
            # authoritative rows created through the API, not derivable from events (plan 23.6)
            for t in ("task", "task_item", "task_op_log", "handoff", "routine"):
                out[t] = _copy_rows(src, conn, t)
            return out

        stats["carried"] = svc.db.write(_seed)
        src.close()
        stats["l1"] = svc.ingest.recover()                       # event index + ledgers from every raw line
        if observe:
            def _enq(conn):
                n = 0
                for st in conn.execute("SELECT stream_id FROM stream WHERE privacy<>'private' AND incognito=0").fetchall():
                    n += bool(triggers.check(conn, cfg, st["stream_id"], "close"))
                return n

            stats["observe_jobs"] = svc.db.write(_enq)
            if llm is not None:
                done = 0
                while done < max_jobs:
                    job = svc.db.write(lambda c: jobstore.lease_next(c, [1, 2], "rebuild", kinds=["observe"]))
                    if job is None:
                        break
                    svc.sleep.work_one(job, llm)
                    done += 1
                stats["observe_jobs_run"] = done
        stats["embedded"] = svc.embed.drain()
        stats["memory_items"] = svc.db.query_one("SELECT COUNT(*) c FROM memory")["c"]
        stats["events"] = svc.db.query_one("SELECT COUNT(*) c FROM event_index")["c"]
    finally:
        svc.close()
    return stats
