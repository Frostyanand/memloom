"""Phase 7.1 SCALE suite: 200,000 synthetic items over 10 years of timestamps + disk projections (NFR-03, NFR-04, NFR-12).

Matches BLAT's methodology: queries run through the REAL embedder (e.g. embeddinggemma-300m-q4 when `embedder="auto"`),
while the 200K item vectors are generated synthetically at the real dimension around 64 real phrase embeddings (a real
200K embed would take ~80 min and would not change index/SQL latency, which depends on vector count and dimension).
"""
from __future__ import annotations

import json
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from evals import runner as R
from memfab import timeutil
from memfab.embed.index import bucket_of
from memfab.store import memory as M

_WORDS = [
    "cache", "queue", "index", "token", "schema", "driver", "socket", "thread", "buffer", "render", "parser", "router",
    "worker", "timeout", "retry", "config", "deploy", "backup", "metric", "plugin", "kernel", "bundle", "shader",
    "stream", "client", "server", "module", "script", "report", "export", "import", "filter", "mapper", "reducer",
    "budget", "policy", "ledger", "bridge", "vault", "cursor", "branch", "commit", "review", "sprint", "deploy",
]
_SUBTYPES = ("decision", "constraint", "system_fact", "failure", "lesson", "preference", "milestone", "procedure")


def _projected_raw_10y_zstd_mb(seed: int, turns_10y: int = 1_500_000) -> float:
    """Measure real zstd compression ratio on a representative 1,000-turn JSONL sample and scale to 1.5M turns (plan 27.1)."""
    rng = random.Random(seed)
    lines = []
    for i in range(1000):
        role = "user" if i % 2 == 0 else "assistant"
        words = " ".join(rng.sample(_WORDS, 14))
        ev = {
            "event_id": f"ev_{i:026d}",
            "stream_id": f"st_{i // 40:020d}",
            "seq": (i % 40) + 1,
            "ts": "2024-06-15T12:00:00.000Z",
            "role": role,
            "kind": "message",
            "content": f"Turn {i}: discussed {words} for the Jarvis automation task and confirmed next steps.",
            "trust": "S1",
            "privacy": "normal",
        }
        lines.append(json.dumps(ev))
    sample = ("\n".join(lines) + "\n").encode("utf-8")
    try:
        import zstandard as zstd

        comp = zstd.ZstdCompressor(level=3).compress(sample)
        bytes_per_turn = len(comp) / 1000.0
    except ImportError:
        import zlib

        comp = zlib.compress(sample, level=6)
        bytes_per_turn = len(comp) / 1000.0
    return round((bytes_per_turn * turns_10y) / (1024 * 1024), 2)


def suite_scale(workdir: Path, n_items: int = 200_000, n_queries: int = 300, seed: int = 1,
                embedder: str = "auto", chunk: int = 5000) -> dict:
    rng = random.Random(seed)
    lab = R.Lab(Path(workdir), embedder=embedder)
    try:
        svc = lab.svc
        dim = svc.embedder.dim
        t0 = time.perf_counter()
        end_dt = datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
        start_dt = end_dt - timedelta(days=3650)
        ns_list = [f"dev/proj{i}" for i in range(40)] + [f"ops/r{i}" for i in range(5)] + [
            "user/prefs", "user/profile", "life", "agent/cli", "agent/audio"
        ]
        # Build 64 real anchor embeddings so vector distribution matches the chosen embedder
        anchors = svc.embedder.embed([" ".join(rng.sample(_WORDS, 6)) for _ in range(64)], "doc").astype(np.float32)
        nrng = np.random.default_rng(seed)
        now_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        emb_model = svc.embedder.model_id

        done = 0
        seq_id = 0
        active_vec_count = 0
        cold_vec_count = 0
        t_vec_total = 0.0
        has_vec = svc.embed.index.exists(svc.db.read())

        while done < n_items:
            m = min(chunk, n_items - done)
            mem_rows = []
            fts_rows = []
            meta_rows = []
            cold_rows = []
            vec_rows = []
            # Precompute synthetic normalized float32 vectors for this chunk
            tv0 = time.perf_counter()
            base_idx = nrng.integers(0, 64, size=m)
            noise = nrng.standard_normal((m, dim), dtype=np.float32) * (0.35 / np.sqrt(dim))
            mat = anchors[base_idx] + noise
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms = np.where(norms == 0, 1.0, norms)
            mat = (mat / norms).astype(np.float32)
            t_vec_total += time.perf_counter() - tv0

            for j in range(m):
                seq_id += 1
                mid = f"mem_sc{seq_id:018d}"
                ns = ns_list[seq_id % len(ns_list)]
                w = rng.sample(_WORDS, 4)
                txt = f"Decided that {w[0]} {w[1]} uses {w[2]} {w[3]} revision {seq_id} for reliability."
                # Span 10 years uniformly (older items skew cold/superseded, recent items hot/warm)
                age_frac = seq_id / max(1, n_items)
                day_offset = int((1.0 - age_frac) * 3650)
                rec_iso = (end_dt - timedelta(days=day_offset)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                roll = seq_id % 20
                if roll == 0:
                    status, tier, rcls = "active", "pinned", "core"
                elif roll in (1, 2):
                    status, tier, rcls = "superseded", "warm", "project"
                elif roll in (3, 4, 5, 6, 7):
                    status, tier, rcls = "active", "cold", "project"
                else:
                    status, tier, rcls = "active", ("hot" if age_frac > 0.7 else "warm"), "durable"
                sub = _SUBTYPES[seq_id % len(_SUBTYPES)]
                imp = (0.9 if tier == "pinned" else 0.7 if rcls == "durable" else 0.4)
                th = M.text_hash(txt)
                mem_rows.append((
                    mid, ns, "fact", sub, txt, None, None, None, None, None,
                    imp, 0.0, None, None, None, "normal", None, 0.8, "S1", "normal",
                    rec_iso, None, None, rec_iso, status, rcls, tier,
                    None, None, None, ns.split("/")[-1], "scale", None, "scale:bulk",
                    1, th, None, None, rec_iso, rec_iso,
                ))
                fts_rows.append((mid, ns, txt, "", ""))
                in_idx = 0 if tier == "cold" else 1
                meta_rows.append((mid, emb_model, dim, in_idx, now_iso))
                vbytes = mat[j].tobytes()
                if tier == "cold":
                    cold_rows.append((mid, dim, vbytes))
                    cold_vec_count += 1
                else:
                    vec_rows.append((seq_id, bucket_of(ns), vbytes))
                    active_vec_count += 1

            def _write_chunk(conn, mr=mem_rows, fr=fts_rows, mtr=meta_rows, cr=cold_rows, vr=vec_rows):
                conn.executemany(
                    "INSERT INTO memory(mem_id, namespace, type, subtype, text, verbatim, subject_entity_id, predicate, "
                    "object_text, slot_key, importance, criticality, emotion_label, valence, arousal, sensitivity, "
                    "closure_status, confidence, trust, privacy, valid_from, valid_to, referenced_date, recorded_at, "
                    "status, retention_class, tier, stream_id, task_id, routine_id, project_id, source_module, "
                    "bridged_from, extractor, evidence_count, text_hash, cues_json, run_id, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    mr,
                )
                conn.executemany("INSERT INTO memory_fts(mem_id, namespace, text, verbatim, cues) VALUES (?,?,?,?,?)", fr)
                conn.executemany("INSERT OR REPLACE INTO embedding_meta(mem_id, model_id, dim, in_index, created_at) VALUES (?,?,?,?,?)", mtr)
                if cr:
                    conn.executemany("INSERT OR REPLACE INTO memory_vec_cold(mem_id, dim, vec) VALUES (?,?,?)", cr)
                if vr and has_vec:
                    conn.executemany("INSERT OR REPLACE INTO memory_vec(mem_rowid, ns_bucket, embedding) VALUES (?,?,?)", vr)

            svc.db.write(_write_chunk)
            done += m

        t_load = time.perf_counter() - t0
        # Bulk SQL bypassed SqliteVecIndex.add(); drop cache so warmup populates it cleanly from memory_vec
        if hasattr(svc.embed.index, "invalidate"):
            svc.embed.index.invalidate()
        # Checkpoint WAL outside any writer transaction so memory.db file size reflects true on-disk storage
        import sqlite3 as _sqlite3
        _cp = _sqlite3.connect(str(svc.paths.memory_db), isolation_level=None, timeout=5.0)
        try:
            _cp.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except _sqlite3.Error:
            pass
        finally:
            _cp.close()
        lab.now = end_dt
        lab.activate()

        for i in range(40):
            svc.create_task(R.DEV, {"namespace": f"dev/proj{i}", "title": f"Scale task {i}", "task_id": f"tk_S{i}", "plan": ["step 1", "step 2"]})

        # Warm queries
        for i in range(10):
            w = rng.sample(_WORDS, 3)
            svc.recall(R.DEV, {"query": f"what did we decide about {w[0]} {w[1]} {w[2]}", "budget": 1500})
            svc.context(R.DEV, {"intent": "resume_task", "task_id": f"tk_S{i % 40}"})

        rec_ms, ctx_ms = [], []
        for i in range(n_queries):
            w = rng.sample(_WORDS, 3)
            t = time.perf_counter()
            svc.recall(R.DEV, {"query": f"what did we decide about {w[0]} {w[1]} {w[2]}", "budget": 1500})
            rec_ms.append((time.perf_counter() - t) * 1000.0)
        for i in range(n_queries):
            t = time.perf_counter()
            svc.context(R.DEV, {"intent": "resume_task", "task_id": f"tk_S{i % 40}"})
            ctx_ms.append((time.perf_counter() - t) * 1000.0)

        # Storage numbers & 10-year projection (plan 27.1 + NFR-12)
        db_bytes = svc.paths.memory_db.stat().st_size
        db_mb = db_bytes / (1024 * 1024)
        bytes_per_item = db_bytes / max(1, n_items)
        projected_db_200k_mb = (bytes_per_item * 200_000) / (1024 * 1024)
        raw_10y_zstd_mb = _projected_raw_10y_zstd_mb(seed)
        projected_total_10y_gb = round((projected_db_200k_mb + raw_10y_zstd_mb) / 1024.0, 3)

        earliest = svc.db.query_one("SELECT MIN(recorded_at) d FROM memory")["d"] or ""
        latest = svc.db.query_one("SELECT MAX(recorded_at) d FROM memory")["d"] or ""
        total = svc.db.query_one("SELECT COUNT(*) c FROM memory")["c"]
        fts_total = svc.db.query_one("SELECT COUNT(*) c FROM memory_fts")["c"]

        rec_p95 = round(R.pct(rec_ms, 95), 1)
        ctx_p95 = round(R.pct(ctx_ms, 95), 1)
        rss_mb = None
        try:
            import psutil

            rss_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
        except Exception:  # noqa: BLE001
            pass
        m = {
            "items": total,
            "fts_items": fts_total,
            "active_vectors": active_vec_count,
            "cold_vectors": cold_vec_count,
            "embedder": svc.embedder.model_id,
            "dim": dim,
            "earliest_date": earliest[:10],
            "latest_date": latest[:10],
            "load_sec": round(t_load, 1),
            "vec_gen_sec": round(t_vec_total, 1),
            "recall_p50_ms": round(R.pct(rec_ms, 50), 1),
            "recall_p95_ms": rec_p95,
            "recall_p99_ms": round(R.pct(rec_ms, 99), 1),
            "context_p50_ms": round(R.pct(ctx_ms, 50), 1),
            "context_p95_ms": ctx_p95,
            "context_p99_ms": round(R.pct(ctx_ms, 99), 1),
            "memory_db_mb": round(db_mb, 2),
            "bytes_per_item": round(bytes_per_item, 1),
            "projected_db_200k_mb": round(projected_db_200k_mb, 2),
            "projected_raw_10y_zstd_mb": raw_10y_zstd_mb,
            "projected_total_10y_gb": projected_total_10y_gb,
            "process_rss_mb": rss_mb,
            "nfr03_no_rerank_ok": rec_p95 <= 80.0 and ctx_p95 <= 80.0,
            "lancedb_needed": rec_p95 > 150.0 or ctx_p95 > 80.0,
        }
        return {
            "metrics": m,
            "notes": [
                f"embedder={svc.embedder.model_id} (dim={dim}); item vectors are synthetic around 64 real anchors, "
                "query embeddings are real. Blobs excluded per NFR-12 (tracked separately).",
                f"LanceDB switch recommended: {'YES' if m['lancedb_needed'] else 'NO'} (plan 24.7.6).",
                f"10-year projection covers {n_items} -> 200K items + 1.5M raw turns compressed with zstd.",
            ],
        }
    finally:
        lab.close()
