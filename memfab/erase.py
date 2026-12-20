"""Erase with cascade (plan 22.5): the only true deletion in the fabric. Owner/UI/admin only.

What goes: the item, everything derived from it (its supersession chain, bridged copies, summaries citing it, review items,
change-log rows, usage rows, edges, vectors, entity/tag links) and the raw evidence it cites (JSONL lines overwritten in place
with an erase marker, vault rows deleted, blobs deleted when nothing else uses them). What stays: a hash-only tombstone so the same
content cannot be learned again, and a hash-only erase log (`kv['erase_log']` and `erase.log.jsonl`) that re-applies the erase
to any older backup that is restored.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from memfab import ids, timeutil
from memfab.errors import not_found
from memfab.store import memory as M

TOMB_TEXT = "[erased]"


def _in(n: int) -> str:
    return ",".join("?" * n)


def _scrub_blocks(conn: sqlite3.Connection, texts: list[str] | None = None, line_hashes: set[str] | None = None) -> list[str]:
    """Blocks (preambles, task state, ...) quote item text. Drop the lines that carry erased text, in the block and its history.
    `texts` at erase time (substring match); `line_hashes` when re-applying a log to an old backup (hash match). Returns the hashes
    of the lines removed, for the erase log."""
    removed: list[str] = []
    needles = [t for t in (texts or []) if t]

    def hit(line: str) -> bool:
        return any(n in line for n in needles) or (line_hashes is not None and M.text_hash(line) in line_hashes)

    for tbl, key in (("block", "block_id"), ("block_history", "rowid")):
        for r in conn.execute(f"SELECT {key} AS k, text FROM {tbl}").fetchall():
            lines = r["text"].split("\n")
            keep = [ln for ln in lines if not hit(ln)]
            if len(keep) != len(lines):
                removed += [M.text_hash(ln) for ln in lines if hit(ln)]
                conn.execute(f"UPDATE {tbl} SET text=? WHERE {key}=?", ("\n".join(keep), r["k"]))
    return sorted(set(removed))


def collect(conn: sqlite3.Connection, mem_id: str, cascade: bool, *,
            other_conn: sqlite3.Connection | None = None,
            follow_upstream_across: bool = True) -> list[str]:
    """The item plus (with cascade) its whole supersession chain and every bridged copy/original of any of them.

    When `other_conn` is provided, cross-store `bridged_from` links are also followed:
    - forward (`other.bridged_from IN frontier`) is always followed when `cascade=True`.
    - upstream (`self.bridged_from` found in `other_conn`) is followed only when `follow_upstream_across=True`.
    """
    if not M.get(conn, mem_id):
        return []
    found = {r["mem_id"] for r in M.chain(conn, mem_id, limit=500)} if cascade else {mem_id}
    found.add(mem_id)
    if cascade:
        frontier = set(found)
        while frontier:
            q = _in(len(frontier))
            params = tuple(frontier)
            more = {r[0] for r in conn.execute(f"SELECT mem_id FROM memory WHERE bridged_from IN ({q})", params)}
            home_up = {r[0] for r in conn.execute(
                f"SELECT bridged_from FROM memory WHERE mem_id IN ({q}) AND bridged_from IS NOT NULL", params)}
            if home_up:
                uq = _in(len(home_up))
                more |= {r[0] for r in conn.execute(f"SELECT mem_id FROM memory WHERE mem_id IN ({uq})", tuple(home_up))}
            if other_conn is not None:
                more |= {r[0] for r in other_conn.execute(f"SELECT mem_id FROM memory WHERE bridged_from IN ({q})", params)}
                if follow_upstream_across and home_up:
                    uq = _in(len(home_up))
                    more |= {r[0] for r in other_conn.execute(f"SELECT mem_id FROM memory WHERE mem_id IN ({uq})", tuple(home_up))}
                # Expand chains/bridges inside other_conn too for any newly discovered cross-store items
                other_hits = {r[0] for r in other_conn.execute(f"SELECT mem_id FROM memory WHERE mem_id IN ({_in(len(more))})", tuple(more))} if more else set()
                for om in other_hits - found:
                    more |= {r["mem_id"] for r in M.chain(other_conn, om, limit=500)}
            frontier = more - found
            found |= more
    return sorted(found)


def _erase_ids_in_store(store, mids_in_store: list[str], *, who: str = "owner") -> dict:
    """Erase an explicit list of `mem_id`s from `store` (already collected). Writes its own erase log & vacuums."""
    db = store.db
    state: dict = {}

    def _w(conn):
        mids = sorted(set(mids_in_store))
        if not mids:
            return None
        q = _in(len(mids))
        rows = conn.execute(f"SELECT mem_id, rowid AS rid, namespace, text, text_hash, tier FROM memory WHERE mem_id IN ({q})", mids).fetchall()
        if not rows:
            return None
        mids = sorted(r["mem_id"] for r in rows)
        q = _in(len(mids))
        hashes = [(r["mem_id"], r["namespace"], r["text_hash"] or M.text_hash(r["text"])) for r in rows]
        events = sorted({r[0] for r in conn.execute(f"SELECT event_id FROM provenance WHERE mem_id IN ({q})", mids)})
        # summaries citing any erased item are rebuilt from items next night: drop them now
        sums = [r["sum_id"] for r in conn.execute("SELECT sum_id, child_ids_json FROM summary")
                if set(json.loads(r["child_ids_json"])) & set(mids)]
        # ---- derived rows
        for r in rows:
            try:
                store.embed.index.remove(conn, r["rid"])
            except Exception:    # noqa: BLE001  no index table yet
                pass
        conn.execute(f"DELETE FROM memory_fts WHERE mem_id IN ({q})", mids)
        for tbl in ("embedding_meta", "memory_vec_cold", "mem_entity", "mem_tag", "access_log", "provenance"):
            conn.execute(f"DELETE FROM {tbl} WHERE mem_id IN ({q})", mids)
        conn.execute(f"DELETE FROM edge WHERE source_mem_id IN ({q})", mids)
        conn.execute(f"UPDATE task_item SET mem_id=NULL WHERE mem_id IN ({q})", mids)
        conn.execute(f"UPDATE memory SET superseded_by=NULL WHERE superseded_by IN ({q})", mids)
        for sid in sums:
            conn.execute("DELETE FROM summary WHERE sum_id=?", (sid,))
        conn.execute("DELETE FROM review_item WHERE " + " OR ".join(["ref_ids_json LIKE ?"] * len(mids)), [f'%"{m}"%' for m in mids])
        conn.execute("DELETE FROM change_log WHERE " + " OR ".join(["row_key LIKE ? OR before_json LIKE ? OR after_json LIKE ?"] * len(mids)),
                     [x for m in mids for x in (f"%{m}%",) * 3])
        line_hashes = _scrub_blocks(conn, [r["text"] for r in rows])
        conn.execute(f"DELETE FROM memory WHERE mem_id IN ({q})", mids)
        # ---- evidence: events cited by the erased items (and by nobody else is not required: the text is the point)
        spans, blobs = [], []
        for eid in events:
            e = conn.execute("SELECT stream_id, raw_offset, raw_length, blob_ref FROM event_index WHERE event_id=?", (eid,)).fetchone()
            if e is None:
                v = conn.execute("SELECT 1 FROM sqlite_master WHERE name='raw_event'").fetchone()
                if v:
                    conn.execute("DELETE FROM raw_event WHERE event_id=?", (eid,))
                    conn.execute("DELETE FROM turn_vec WHERE event_id=?", (eid,))
                continue
            st = conn.execute("SELECT raw_path FROM stream WHERE stream_id=?", (e["stream_id"],)).fetchone()
            if st and st["raw_path"] and e["raw_offset"] is not None:
                spans.append((st["raw_path"], e["raw_offset"], e["raw_length"], eid))
            if e["blob_ref"]:
                blobs.append((e["blob_ref"], eid))
            conn.execute("DELETE FROM event_fts WHERE event_id=?", (eid,))
            conn.execute("DELETE FROM provenance WHERE event_id=?", (eid,))
            conn.execute("DELETE FROM event_index WHERE event_id=?", (eid,))
            v = conn.execute("SELECT 1 FROM sqlite_master WHERE name='raw_event'").fetchone()
            if v:
                conn.execute("DELETE FROM raw_event WHERE event_id=?", (eid,))
                conn.execute("DELETE FROM turn_vec WHERE event_id=?", (eid,))
        for ref, _eid in blobs:                                    # shared only through a content hash: keep if still referenced
            if conn.execute("SELECT 1 FROM event_index WHERE blob_ref=? LIMIT 1", (ref,)).fetchone() is None:
                state.setdefault("blobs", []).append(ref)
        # ---- hash-only tombstones (anti-resurrection) + the erase log
        now = timeutil.now_iso()
        hs = [h for _m, _n, h in hashes]
        conn.execute(f"UPDATE tombstone SET rejected_text=?, slot_key=NULL WHERE rejected_hash IN ({_in(len(hs))}) AND rejected_text<>?",
                     [TOMB_TEXT, *hs, TOMB_TEXT])                   # earlier corrections keep the text of what they replaced
        for mid, ns, h in hashes:
            conn.execute("INSERT INTO tombstone(tomb_id, namespace, slot_key, rejected_text, rejected_hash, reason, created_by, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?)", (ids.new_id("tb"), ns, None, TOMB_TEXT, h, "erased", who, now))
        entry = {"ts": now, "mem_ids": mids, "event_ids": events, "hashes": [h for _m, _n, h in hashes], "namespaces": sorted({n for _m, n, _h in hashes}),
                 "line_hashes": line_hashes}
        log = json.loads((conn.execute("SELECT v FROM kv WHERE k='erase_log'").fetchone() or {"v": "[]"})["v"])
        log.append(entry)
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('erase_log', ?)", (json.dumps(log),))
        for fts in ("memory_fts", "event_fts"):                    # merge the FTS segments so old terms leave the index
            conn.execute(f"INSERT INTO {fts}({fts}) VALUES('optimize')")
        state.update(mids=mids, events=events, spans=spans, summaries=len(sums), entry=entry)
        return None

    db.write(_w)
    if not state:
        return {"erased": [], "raw_spans_erased": 0, "events_erased": 0, "summaries_dropped": 0}
    # ---- raw files and blobs (outside the transaction; offsets stay valid)
    by_file: dict[str, list] = {}
    for rel, off, ln, eid in state["spans"]:
        by_file.setdefault(rel, []).append((off, ln, eid))
    blanked = 0
    raw = getattr(store, "raw", None)
    if raw is not None:
        for rel, sp in by_file.items():
            blanked += raw.erase_spans(rel, sp)
        for ref in state.get("blobs", []):
            raw.delete_blob(ref)
        _append_log_file(store.paths.workspace, state["entry"])
    elif store.paths is not None:
        _append_log_file(store.paths.workspace, state["entry"], vault=True)
    db.vacuum()
    store.erase_cleanup(state["mids"]) if hasattr(store, "erase_cleanup") else None
    return {"erased": state["mids"], "raw_spans_erased": blanked, "events_erased": len(state["events"]),
            "summaries_dropped": state["summaries"]}


def erase_in_store(store, mem_id: str, *, cascade: bool = True, who: str = "owner",
                   other_store=None, follow_upstream_across: bool = True) -> dict:
    """Erase one item from `store` (and cascaded cross-store `bridged_from` matches in `other_store`). Returns counts, never text."""
    home_conn = store.db.read()
    other_conn = other_store.db.read() if (other_store is not None and cascade) else None
    all_ids = collect(home_conn, mem_id, cascade, other_conn=other_conn, follow_upstream_across=follow_upstream_across)
    if not all_ids:
        raise not_found("memory item", id=mem_id)
    q = _in(len(all_ids))
    home_ids = [r[0] for r in home_conn.execute(f"SELECT mem_id FROM memory WHERE mem_id IN ({q})", all_ids)]
    other_ids = (
        [r[0] for r in other_conn.execute(f"SELECT mem_id FROM memory WHERE mem_id IN ({q})", all_ids)]
        if other_conn is not None else []
    )
    res = _erase_ids_in_store(store, home_ids, who=who)
    if other_store is not None and other_ids:
        ores = _erase_ids_in_store(other_store, other_ids, who=who)
        res["erased"] = sorted(set(res["erased"]) | set(ores["erased"]))
        res["raw_spans_erased"] += ores["raw_spans_erased"]
        res["events_erased"] += ores["events_erased"]
        res["summaries_dropped"] += ores["summaries_dropped"]
        res["other_erased"] = ores["erased"]
    return res


def _append_log_file(workspace: Path, entry: dict, vault: bool = False) -> None:
    p = Path(workspace) / ("erase.vault.log.jsonl" if vault else "erase.log.jsonl")
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def load_log_file(path: Path) -> list[dict]:
    """Read a hash-only erase log (`erase.log.jsonl` or `erase.vault.log.jsonl`). Missing file -> []."""
    p = Path(path)
    if not p.is_file():
        return []
    entries: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        entries.append(json.loads(s))
    return entries


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def reapply_log(conn: sqlite3.Connection, log: list[dict]) -> int:
    """Re-apply a (hash-only) erase log to a database restored from an older backup. Returns items removed."""
    n = 0
    has_raw = _has_table(conn, "raw_event")
    has_turn_vec = _has_table(conn, "turn_vec")
    has_vault_vec = _has_table(conn, "vault_vec")
    has_mem_vec = _has_table(conn, "memory_vec")
    lh = {h for e in log for h in e.get("line_hashes", [])}
    if lh:
        _scrub_blocks(conn, None, lh)
    for e in log:
        if e.get("hashes"):
            conn.execute(f"UPDATE tombstone SET rejected_text=?, slot_key=NULL WHERE rejected_hash IN ({_in(len(e['hashes']))})",
                         [TOMB_TEXT, *e["hashes"]])
        mids = [m for m in e["mem_ids"] if conn.execute("SELECT 1 FROM memory WHERE mem_id=?", (m,)).fetchone()]
        if mids:
            q = _in(len(mids))
            rids = [r[0] for r in conn.execute(f"SELECT rowid FROM memory WHERE mem_id IN ({q})", mids)]
            conn.execute(f"DELETE FROM memory_fts WHERE mem_id IN ({q})", mids)
            for tbl in ("embedding_meta", "memory_vec_cold", "mem_entity", "mem_tag", "access_log", "provenance"):
                conn.execute(f"DELETE FROM {tbl} WHERE mem_id IN ({q})", mids)
            conn.execute(f"DELETE FROM edge WHERE source_mem_id IN ({q})", mids)
            conn.execute(f"UPDATE task_item SET mem_id=NULL WHERE mem_id IN ({q})", mids)
            conn.execute(f"UPDATE memory SET superseded_by=NULL WHERE superseded_by IN ({q})", mids)
            for r in conn.execute("SELECT sum_id, child_ids_json FROM summary").fetchall():
                if set(json.loads(r["child_ids_json"])) & set(mids):
                    conn.execute("DELETE FROM summary WHERE sum_id=?", (r["sum_id"],))
            conn.execute("DELETE FROM review_item WHERE " + " OR ".join(["ref_ids_json LIKE ?"] * len(mids)), [f'%"{m}"%' for m in mids])
            conn.execute("DELETE FROM change_log WHERE " + " OR ".join(["row_key LIKE ? OR before_json LIKE ? OR after_json LIKE ?"] * len(mids)),
                         [x for m in mids for x in (f"%{m}%",) * 3])
            conn.execute(f"DELETE FROM memory WHERE mem_id IN ({q})", mids)
            n += len(mids)
            for rid in rids:
                if has_mem_vec:
                    try:
                        conn.execute("DELETE FROM memory_vec WHERE mem_rowid=?", (rid,))
                    except Exception:    # noqa: BLE001
                        pass
                if has_vault_vec:
                    conn.execute("DELETE FROM vault_vec WHERE mem_rowid=?", (rid,))
        for eid in e.get("event_ids", []):
            conn.execute("DELETE FROM event_fts WHERE event_id=?", (eid,))
            conn.execute("DELETE FROM event_index WHERE event_id=?", (eid,))
            if has_raw:
                conn.execute("DELETE FROM raw_event WHERE event_id=?", (eid,))
            if has_turn_vec:
                conn.execute("DELETE FROM turn_vec WHERE event_id=?", (eid,))
    for fts in ("memory_fts", "event_fts"):
        conn.execute(f"INSERT INTO {fts}({fts}) VALUES('optimize')")
    return n


def restore_backup(backup: Path, dest: Path, log: list[dict], *, key_hex: str | None = None) -> dict:
    """Copy a backup to `dest` and re-apply the erase log, then VACUUM so nothing erased survives in free pages.
    Pass `key_hex` (64 hex chars) when restoring an encrypted buddy vault backup."""
    import shutil
    from memfab.store.db import connect

    backup = Path(backup)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(backup, dest)
    conn = connect(dest, load_vec=(key_hex is None), key=key_hex)
    try:
        conn.execute("BEGIN")
        n = reapply_log(conn, log)
        conn.execute("COMMIT")
        conn.execute("VACUUM")
    finally:
        conn.close()
    return {"restored": str(dest), "items_removed": n, "log_entries": len(log), "encrypted": key_hex is not None}
