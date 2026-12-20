"""Sleep guards (plan 16.2): protected items, change log on every write, revert, abort thresholds, checksums.

Every write a sleep job makes goes through `RunCtx`, which snapshots the whole row before and after into `change_log`.
`revert()` replays the log backwards, so a reverted run restores the tracked tables byte for byte (`checksums()`).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict

from memfab import ids, timeutil
from memfab.store import memory as M

# tables sleep may touch, with the columns that identify a row
KEYS: dict[str, tuple[str, ...]] = {
    "memory": ("mem_id",), "provenance": ("mem_id", "event_id"), "mem_entity": ("mem_id", "entity_id", "role"),
    "entity": ("entity_id",), "entity_alias": ("namespace", "norm_alias", "entity_id"), "edge": ("edge_id",),
    "summary": ("sum_id",), "review_item": ("review_id",), "tag": ("tag",), "tag_alias": ("alias",),
    "mem_tag": ("mem_id", "tag"), "block": ("block_id",),
}
PRIVACY_RANK = {"normal": 0, "personal": 1, "private": 2, "secret": 3}
BASE_MIN_ITEMS = 10          # ruling: the 15 % rule needs a denominator, so tiny namespaces use 10 as the floor


class Protected(Exception):
    """A sleep job tried to change a read-only item (plan 16.2.1); callers turn this into a review item."""


class RunAbort(Exception):
    pass


def is_protected(row) -> bool:
    return row["tier"] == "pinned" or row["trust"] == "S0" or row["retention_class"] == "core"


def _j(d) -> str:
    return json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)


def _fetch(conn, tbl: str, key: dict) -> dict | None:
    cols = KEYS[tbl]
    r = conn.execute(f"SELECT * FROM {tbl} WHERE " + " AND ".join(f"{c}=?" for c in cols), [key[c] for c in cols]).fetchone()
    return dict(r) if r else None


class RunCtx:
    """One sleep run's write handle. All methods take the writer connection."""

    def __init__(self, run_id: str, cfg, *, job: str = ""):
        self.run_id, self.cfg, self.job = run_id, cfg, job
        self.stats: Counter = Counter()

    def with_job(self, job: str) -> "RunCtx":
        c = RunCtx(self.run_id, self.cfg, job=job)
        c.stats = self.stats
        return c

    @property
    def extractor(self) -> str:
        return f"sleep:{self.job}" if self.job else "sleep"

    # ------------------------------------------------------------------ the change log
    def _log(self, conn, tbl: str, key: dict, op: str, before: dict | None, after: dict | None) -> None:
        conn.execute("INSERT INTO change_log(run_id, db, tbl, row_key, op, before_json, after_json, ts) VALUES (?,?,?,?,?,?,?,?)",
                     (self.run_id, "memory", tbl, _j(key), op, _j(before) if before is not None else None,
                      _j(after) if after is not None else None, timeutil.now_iso()))

    def insert(self, conn, tbl: str, row: dict) -> None:
        cols = list(row)
        conn.execute(f"INSERT INTO {tbl}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [row[c] for c in cols])
        key = {c: row[c] for c in KEYS[tbl]}
        self._log(conn, tbl, key, "insert", None, _fetch(conn, tbl, key))
        self.stats[f"insert:{tbl}"] += 1

    def update(self, conn, tbl: str, key: dict, changes: dict, *, allow_protected: bool = False) -> None:
        before = _fetch(conn, tbl, key)
        if before is None:
            raise KeyError(f"{tbl} {key}")
        if tbl == "memory" and not allow_protected and is_protected(before):
            raise Protected(key["mem_id"])
        cols = dict(changes)
        if "run_id" in before:
            cols["run_id"] = self.run_id
        if "updated_at" in before:
            cols["updated_at"] = timeutil.now_iso()
        conn.execute(f"UPDATE {tbl} SET " + ",".join(f"{c}=?" for c in cols) + " WHERE "
                     + " AND ".join(f"{c}=?" for c in KEYS[tbl]), [*cols.values(), *[key[c] for c in KEYS[tbl]]])
        self._log(conn, tbl, key, "update", before, _fetch(conn, tbl, key))
        self.stats[f"update:{tbl}"] += 1

    def link(self, conn, tbl: str, row: dict) -> bool:
        """Insert a link row (provenance / mem_entity / mem_tag) if it is not there yet. True when new."""
        key = {c: row[c] for c in KEYS[tbl]}
        if _fetch(conn, tbl, key) is not None:
            return False
        self.insert(conn, tbl, row)
        return True

    # ------------------------------------------------------------------ items
    def new_item(self, conn, **kw) -> str:
        """Insert a memory item through the normal path, then record it (and its link rows) in the change log."""
        kw["run_id"] = self.run_id
        kw.setdefault("extractor", self.extractor)
        mem_id = M.insert_item(conn, **kw)
        key = {"mem_id": mem_id}
        self._log(conn, "memory", key, "insert", None, _fetch(conn, "memory", key))
        for tbl in ("provenance", "mem_entity", "mem_tag"):
            for r in conn.execute(f"SELECT * FROM {tbl} WHERE mem_id=?", (mem_id,)).fetchall():
                k = {c: r[c] for c in KEYS[tbl]}
                self._log(conn, tbl, k, "insert", None, dict(r))
        self.stats["insert:memory"] += 1
        return mem_id

    def set_status(self, conn, mem_id: str, status: str, *, superseded_by: str | None = None,
                   valid_to: str | None = None, **extra) -> None:
        ch = {"status": status, **extra}
        if superseded_by:
            ch["superseded_by"] = superseded_by
            cur = M.get(conn, mem_id)
            ch["valid_to"] = valid_to or cur["valid_to"] or timeutil.now_iso()
        self.update(conn, "memory", {"mem_id": mem_id}, ch)

    def review(self, conn, kind: str, ref_ids: list[str], summary: str) -> str:
        rid = ids.new_id("rvi")
        self.insert(conn, "review_item", {"review_id": rid, "kind": kind, "ref_ids_json": json.dumps(ref_ids),
                                          "summary": summary[:500], "status": "open", "run_id": self.run_id,
                                          "created_at": timeutil.now_iso(), "resolved_at": None})
        return rid


# ---------------------------------------------------------------------- revert
def revert(svc, run_id: str, *, status: str = "reverted") -> dict:
    """Replay `change_log` backwards, then repair the derived tables (FTS, vector index). One writer transaction."""
    touched: set[str] = set()
    deleted: list[tuple[str, int | None]] = []

    def _replay(target, conn, update_run: bool) -> dict:
        if update_run:
            run = conn.execute("SELECT status FROM run WHERE run_id=?", (run_id,)).fetchone()
            if run is None:
                return {"reverted": 0, "error": "unknown run"}
            if run["status"] == "reverted":
                return {"reverted": 0, "already": True}
        rows = conn.execute("SELECT * FROM change_log WHERE run_id=? ORDER BY change_id DESC", (run_id,)).fetchall()
        touched, deleted = set(), []
        n = 0
        for ch in rows:
            tbl, key = ch["tbl"], json.loads(ch["row_key"])
            cols = KEYS.get(tbl)
            if cols is None:
                continue
            where = " AND ".join(f"{c}=?" for c in cols)
            kv = [key[c] for c in cols]
            if tbl == "memory":
                touched.add(key["mem_id"])
            elif "mem_id" in key:
                touched.add(key["mem_id"])
            if ch["op"] == "insert":
                if tbl == "memory":
                    r = conn.execute("SELECT rowid AS rid FROM memory WHERE mem_id=?", kv).fetchone()
                    deleted.append((key["mem_id"], r["rid"] if r else None))
                conn.execute(f"DELETE FROM {tbl} WHERE {where}", kv)
            elif ch["op"] == "update":
                before = json.loads(ch["before_json"])
                sets = [c for c in before if c not in cols]
                conn.execute(f"UPDATE {tbl} SET " + ",".join(f"{c}=?" for c in sets) + f" WHERE {where}",
                             [before[c] for c in sets] + kv)
            else:
                before = json.loads(ch["before_json"])
                conn.execute(f"INSERT OR REPLACE INTO {tbl}({','.join(before)}) VALUES ({','.join('?' * len(before))})",
                             list(before.values()))
            n += 1
        conn.execute("DELETE FROM change_log WHERE run_id=?", (run_id,))
        if update_run:
            conn.execute("UPDATE run SET status=?, finished_at=COALESCE(finished_at, ?) WHERE run_id=?",
                         (status, timeutil.now_iso(), run_id))
        _repair_derived(target, conn, touched, deleted)
        return {"reverted": n, "items": len(touched)}

    res = svc.db.write(lambda conn: _replay(svc, conn, True))
    vs = svc.vault.stack if getattr(svc, "vault", None) is not None else None
    if vs is not None:
        vres = vs.db.write(lambda conn: _replay(vs, conn, False))
        res["reverted"] += vres["reverted"]
        res["items"] += vres["items"]
        res["vault_reverted"] = vres["reverted"]
    return res


def _repair_derived(svc, conn, touched: set[str], deleted: list[tuple[str, int | None]]) -> None:
    """FTS rows follow the memory table; vectors follow the tier (cold = outside the index)."""
    gone = {m for m, _ in deleted}
    for mem_id in touched:
        conn.execute("DELETE FROM memory_fts WHERE mem_id=?", (mem_id,))
        row = M.get(conn, mem_id)
        if row is None:
            if mem_id in gone:
                for m, rid in deleted:
                    if m == mem_id and rid is not None:
                        svc.embed.index.remove(conn, rid)
                conn.execute("DELETE FROM memory_vec_cold WHERE mem_id=?", (mem_id,))
                conn.execute("DELETE FROM embedding_meta WHERE mem_id=?", (mem_id,))
            continue
        cues = " ".join(json.loads(row["cues_json"])) if row["cues_json"] else ""
        conn.execute("INSERT INTO memory_fts(mem_id, namespace, text, verbatim, cues) VALUES (?,?,?,?,?)",
                     (mem_id, row["namespace"], row["text"], row["verbatim"] or "", cues))
        sync_vector_tier(svc, conn, row)


def sync_vector_tier(svc, conn, row) -> None:
    meta = conn.execute("SELECT in_index FROM embedding_meta WHERE mem_id=?", (row["mem_id"],)).fetchone()
    if meta is None:
        return
    if row["tier"] == "cold" and meta["in_index"]:
        svc.embed.demote(conn, row["mem_id"])
    elif row["tier"] != "cold" and not meta["in_index"]:
        svc.embed.promote(conn, row["mem_id"])


# ---------------------------------------------------------------------- checksums
def checksums(conn: sqlite3.Connection) -> dict[str, str]:
    """Order-independent content hash per tracked table (+ the FTS content and vector placement)."""
    out = {}
    for tbl, cols in KEYS.items():
        h = hashlib.sha256()
        for r in conn.execute(f"SELECT * FROM {tbl} ORDER BY " + ",".join(cols)):
            h.update(_j(dict(r)).encode("utf-8"))
        out[tbl] = h.hexdigest()
    h = hashlib.sha256()
    for r in conn.execute("SELECT mem_id, namespace, text, verbatim, cues FROM memory_fts ORDER BY mem_id"):
        h.update(_j(dict(r)).encode("utf-8"))
    out["memory_fts"] = h.hexdigest()
    h = hashlib.sha256()
    for r in conn.execute("SELECT mem_id, model_id, dim, in_index FROM embedding_meta ORDER BY mem_id"):
        h.update(_j(dict(r)).encode("utf-8"))
    out["embedding_meta"] = h.hexdigest()
    return out


# ---------------------------------------------------------------------- abort thresholds (checked after each job)
def active_base(conn) -> dict[str, int]:
    return {r["namespace"]: r["n"] for r in conn.execute(
        "SELECT namespace, COUNT(*) n FROM memory WHERE status IN ('active','tentative') GROUP BY namespace")}


def check_abort(conn, run_id: str, base: dict[str, int], cfg) -> str | None:
    """Plan 16.2.3. Returns the abort reason or None."""
    if conn.execute("SELECT 1 FROM change_log WHERE run_id=? AND op='delete' LIMIT 1", (run_id,)).fetchone():
        return "the run deleted a row"
    created = {json.loads(r["row_key"])["mem_id"] for r in conn.execute(
        "SELECT row_key FROM change_log WHERE run_id=? AND tbl='memory' AND op='insert'", (run_id,))}
    inval: dict[str, set] = defaultdict(set)
    groups: dict[str, set] = defaultdict(set)          # replacement made by this run -> the items it replaced
    for r in conn.execute("SELECT row_key, before_json, after_json FROM change_log WHERE run_id=? AND tbl='memory' "
                          "AND op='update'", (run_id,)):
        b, a = json.loads(r["before_json"]), json.loads(r["after_json"])
        if b["status"] in ("active", "tentative") and a["status"] in ("superseded", "disputed", "suppressed"):
            if a["status"] == "superseded" and a["superseded_by"] in created:
                groups[a["superseded_by"]].add(a["mem_id"])
            else:
                inval[a["namespace"]].add(a["mem_id"])
    # Ruling: n items merged into one grounded item lose n-1 items of count, not n (their evidence lives on in the new
    # item); a 1 -> 1 rewrite still counts once because the text changed.
    count: dict[str, int] = {ns: len(s) for ns, s in inval.items()}
    for new_id, olds in groups.items():
        ns = conn.execute("SELECT namespace FROM memory WHERE mem_id=?", (next(iter(olds)),)).fetchone()["namespace"]
        count[ns] = count.get(ns, 0) + (len(olds) - 1 if len(olds) > 1 else 1)
    for ns, n in count.items():
        ratio = n / max(base.get(ns, 0), BASE_MIN_ITEMS)
        if ratio > cfg.sleep.max_invalidation_ratio:
            return (f"the run would invalidate {n} of {base.get(ns, 0)} active items in {ns} "
                    f"({ratio:.0%} > {cfg.sleep.max_invalidation_ratio:.0%})")
    # summaries: a rebuild may add children freely but must not drop more than 25 % of the previous ones
    prev: dict[str, set] = {}
    for r in conn.execute("SELECT before_json FROM change_log WHERE run_id=? AND tbl='summary' AND op='update'", (run_id,)):
        b = json.loads(r["before_json"])
        prev[f"{b['level']}:{b['scope_id']}"] = set(json.loads(b["child_ids_json"]))
    for r in conn.execute("SELECT after_json FROM change_log WHERE run_id=? AND tbl='summary' AND op='insert'", (run_id,)):
        a = json.loads(r["after_json"])
        old = prev.get(f"{a['level']}:{a['scope_id']}")
        if old:
            dropped = len(old - set(json.loads(a["child_ids_json"]))) / len(old)
            if dropped > 0.25:
                return f"summary {a['level']}:{a['scope_id']} dropped {dropped:.0%} of its previous children (> 25 %)"
    return None
