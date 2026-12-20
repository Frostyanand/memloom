"""L0 capture + L1 deterministic processing (plan 10). All DB work runs on the writer thread."""
from __future__ import annotations

import json
import sqlite3
from typing import Callable

from memfab import auth, ids, timeutil, tokens
from memfab.auth import Client
from memfab.errors import ApiError, backpressure, conflict, invalid, not_found, scope_denied, vault_locked
from memfab.ingest import delta as deltamod
from memfab.ingest import filters, injection, secrets, trust
from memfab.ledgers import tasks as taskled
from memfab.ledgers import tooling
from memfab.store import blocks as blockstore
from memfab.store.db import Database
from memfab.store.raw import RawStore

ROLES = {"user", "assistant", "tool_call", "tool_result", "system", "subagent", "voice_user", "voice_assistant",
         "note", "status"}
KINDS = {"message", "text_delta", "thinking", "tool_call", "tool_result", "status", "checkpoint", "diagnostic",
         "completed", "error"}
STREAM_KINDS = {"coding_session", "cli_job", "routine_run", "browser_task", "chat", "voice", "master", "meeting",
                "generic"}
PREAMBLE_KINDS = {"coding_session", "cli_job", "browser_task"}
MAX_BATCH = 500
MAX_PENDING = 10_000
OBSERVER_ROLES_EXCLUDED_KINDS = {"thinking"}


class IngestService:
    def __init__(self, db: Database, raw: RawStore, cfg, *, on_event: Callable[[dict], None] | None = None):
        self.db, self.raw, self.cfg = db, raw, cfg
        self.vault_mode = False          # True for the encrypted buddy store: raw goes to raw_event, never to files
        self.assembler = deltamod.DeltaAssembler()
        self.on_event = on_event or (lambda e: None)
        self.on_observer_check: Callable[[sqlite3.Connection, dict], None] | None = None  # Phase 2 hook

    # ================================================================= streams
    def open_stream(self, client: Client, req: dict) -> dict:
        ns = req.get("namespace") or ""
        kind = req.get("kind") or ""
        if not auth.valid_namespace(ns):
            raise invalid(f"invalid namespace {ns!r}")
        if kind not in STREAM_KINDS:
            raise invalid(f"invalid stream kind {kind!r}")
        if not client.can_write(ns):
            raise scope_denied(f"client {client.client_id!r} may not write namespace {ns!r}", namespace=ns)
        privacy = auth.privacy_for_namespace(ns)
        if (privacy == "private") != self.vault_mode:
            raise vault_locked() if privacy == "private" else invalid("only buddy streams live in the vault")
        return self.db.write(lambda c: self._open_stream(c, client, req, ns, kind, privacy))

    def _open_stream(self, conn, client, req, ns, kind, privacy) -> dict:
        ext = req.get("external_ref")
        if ext:
            row = conn.execute("SELECT * FROM stream WHERE module=? AND external_ref=?", (client.client_id, ext)).fetchone()
            if row is not None:
                if row["status"] != "open":  # the session resumed: reopen the same stream (unique external_ref)
                    conn.execute("UPDATE stream SET status='open', closed_at=NULL WHERE stream_id=?", (row["stream_id"],))
                tid = row["task_id"]
                if not tid and req.get("task_id"):   # a task was created after the stream opened: bind it now
                    tid = req["task_id"]
                    if conn.execute("SELECT 1 FROM task WHERE task_id=?", (tid,)).fetchone() is None:
                        taskled.create_task(conn, task_id=tid, namespace=ns, title=req.get("title") or tid,
                                            project_id=row["project_id"], owner_module=client.client_id)
                    conn.execute("UPDATE stream SET task_id=? WHERE stream_id=?", (tid, row["stream_id"]))
                return {"stream_id": row["stream_id"], "task_id": tid, "existing": True}
        now = timeutil.now_iso()
        stream_id = ids.new_id("sb" if self.vault_mode else "st")      # "sb_" ids route to the vault
        task_id = req.get("task_id")
        routine_id = req.get("routine_id")
        project_id = req.get("project_id")
        if not project_id and ns.startswith("dev/"):
            project_id = ns.split("/", 1)[1]
        if task_id and conn.execute("SELECT 1 FROM task WHERE task_id=?", (task_id,)).fetchone() is None:
            taskled.create_task(conn, task_id=task_id, namespace=ns, title=req.get("title") or task_id,
                                project_id=project_id, owner_module=client.client_id)
        incognito = bool(req.get("incognito"))
        raw_path = None if (incognito or self.vault_mode) else RawStore.rel_path_for(stream_id, now)
        conn.execute("INSERT INTO stream(stream_id, module, namespace, kind, task_id, routine_id, project_id, title, "
                     "status, privacy, incognito, external_ref, opened_at, raw_path, meta_json) "
                     "VALUES (?,?,?,?,?,?,?,?, 'open', ?,?,?,?,?,?)",
                     (stream_id, client.client_id, ns, kind, task_id, routine_id, project_id, req.get("title"),
                      privacy, int(incognito), ext, now, raw_path,
                      json.dumps(req.get("meta") or {}) if req.get("meta") else None))
        return {"stream_id": stream_id, "task_id": task_id, "incognito": incognito}

    def close_stream(self, client: Client, stream_id: str, status: str = "closed") -> dict:
        if status not in ("closed", "abandoned"):
            raise invalid("status must be closed|abandoned")

        def _w(conn):
            st = self._require_stream(conn, client, stream_id, need_open=False)
            for ev in self.assembler.flush_stream(stream_id):
                if st["status"] == "open":
                    self._ingest_one(conn, self._delta_client(ev, client), st, ev)
            if st["status"] == "open":
                conn.execute("UPDATE stream SET status=?, closed_at=? WHERE stream_id=?",
                             (status, timeutil.now_iso(), stream_id))
                self._observer_check(conn, stream_id, trigger="close")
            return {"ok": True, "stream_id": stream_id, "status": status, "namespace": st["namespace"]}

        r = self.db.write(_w)
        self.on_event({"type": "stream_closed", "stream_id": stream_id, "namespace": r.pop("namespace")})
        return r

    def get_stream(self, client: Client, stream_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM stream WHERE stream_id=?", (stream_id,))
        if row is None:
            raise not_found("stream", stream_id=stream_id)
        if not client.can_read(row["namespace"]):
            raise scope_denied("stream not readable", namespace=row["namespace"])
        return dict(row)

    def _require_stream(self, conn, client: Client, stream_id: str, *, need_open: bool = True):
        st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (stream_id,)).fetchone()
        if st is None:
            raise not_found("stream", stream_id=stream_id)
        if not client.can_write(st["namespace"]):
            raise scope_denied(f"client {client.client_id!r} may not write namespace {st['namespace']!r}",
                               namespace=st["namespace"])
        if need_open and st["status"] != "open":
            raise conflict(f"stream {stream_id} is {st['status']}")
        return st

    # ================================================================= events
    def ingest(self, client: Client, body: dict) -> dict:
        single = not (isinstance(body, dict) and "events" in body)
        events = [body] if single else body["events"]
        if not isinstance(events, list) or not events:
            raise invalid("body must be an event or {events:[...]}")
        if len(events) > MAX_BATCH:
            raise ApiError("too_large", f"batch exceeds {MAX_BATCH} events", 413)
        if self.db.pending_writes > MAX_PENDING:
            raise backpressure()
        for ev in events:
            self._validate(ev)

        def _w(conn):
            out = []
            for ev in events:
                if single:
                    out.append(self._ingest_with_open(conn, client, ev))
                    continue
                try:
                    out.append(self._ingest_with_open(conn, client, ev))
                except ApiError as e:
                    out.append({"status": "error", "error": e.body()["error"]})
            return out

        results = self.db.write(_w)
        ns_cache: dict[str, str | None] = {}
        for ev, r in zip(events, results):
            if r.get("status") == "stored":
                sid = ev.get("stream_id")
                if sid not in ns_cache:
                    row = self.db.query_one("SELECT namespace FROM stream WHERE stream_id=?", (sid,)) if sid else None
                    ns_cache[sid] = row["namespace"] if row else None
                if ns_cache[sid]:
                    self.on_event({"type": "event", "event_id": r["event_id"], "stream_id": sid,
                                   "namespace": ns_cache[sid]})
        return {"results": results}

    @staticmethod
    def _delta_client(ev: dict, fallback: Client) -> Client:
        """An assembled message keeps the trust of the client that SENT the deltas, never the one that flushed them."""
        return Client(ev.get("module") or fallback.client_id, write_scopes=["*"], user_facing=bool(ev.pop("_user_facing", False)))

    def flush_deltas(self) -> int:
        """Called by the maintenance ticker: flush assembled messages whose 3 s window expired."""
        evs = self.assembler.flush_expired()
        if not evs:
            return 0

        def _w(conn):
            n = 0
            for ev in evs:
                row = conn.execute("SELECT * FROM stream WHERE stream_id=?", (ev["stream_id"],)).fetchone()
                if row is not None and row["status"] == "open":
                    self._ingest_one(conn, Client(ev.get("module") or row["module"], write_scopes=["*"],
                                                  user_facing=bool(ev.pop("_user_facing", False))), row, ev)
                    n += 1
            return n

        return self.db.write(_w)

    @staticmethod
    def _validate(ev: dict) -> None:
        if not isinstance(ev, dict):
            raise invalid("event must be an object")
        if not ev.get("stream_id") and not ev.get("stream"):
            raise invalid("stream_id is required")
        if ev.get("role") not in ROLES:
            raise invalid(f"invalid role {ev.get('role')!r}")
        if ev.get("kind", "message") not in KINDS:
            raise invalid(f"invalid kind {ev.get('kind')!r}")
        if not isinstance(ev.get("content", ""), str):
            raise invalid("content must be a string")
        if ev.get("ts") is not None and timeutil.try_parse_iso(ev["ts"]) is None:
            raise invalid("ts must be ISO-8601")
        if ev.get("meta") is not None and not isinstance(ev["meta"], dict):
            raise invalid("meta must be an object")

    def _ingest_with_open(self, conn, client, ev) -> dict:
        if not ev.get("stream_id") and ev.get("stream"):
            req = dict(ev["stream"])
            ns, kind = req.get("namespace") or "", req.get("kind") or ""
            if not auth.valid_namespace(ns) or kind not in STREAM_KINDS:
                raise invalid("invalid auto-open stream block")
            if not client.can_write(ns):
                raise scope_denied("namespace not writable", namespace=ns)
            privacy = auth.privacy_for_namespace(ns)
            if (privacy == "private") != self.vault_mode:
                raise vault_locked() if privacy == "private" else invalid("only buddy streams live in the vault")
            ev = dict(ev)
            ev["stream_id"] = self._open_stream(conn, client, req, ns, kind, privacy)["stream_id"]
        st = self._require_stream(conn, client, ev["stream_id"])
        return self._ingest_one(conn, client, st, ev)

    # ----------------------------------------------------------------- one event (writer thread)
    def _ingest_one(self, conn: sqlite3.Connection, client: Client, st, ev: dict) -> dict:
        stream_id = st["stream_id"]
        kind = ev.get("kind", "message")
        role = ev["role"]
        if st["incognito"]:
            return {"status": "discarded", "stored": False}
        meta = dict(ev.get("meta") or {})
        from_asm = bool(ev.pop("_from_assembler", False))
        if from_asm:
            import hashlib
            mid = str(meta.get("message_id") or "")
            sig_src = (ev.get("content", "") + "\0" + (ev.get("ts") or "")).encode("utf-8")
            sig = hashlib.sha256(sig_src).hexdigest()[:12]
            idem = f"delta:{mid}:{sig}"
        else:
            idem = ev.get("idem_key")
        if idem:
            dup = conn.execute("SELECT event_id, seq FROM event_index WHERE stream_id=? AND idem_key=?",
                               (stream_id, idem)).fetchone()
            if dup:
                return {"event_id": dup["event_id"], "seq": dup["seq"], "status": "duplicate"}
        if kind == "text_delta":
            mid = str(meta.get("message_id") or "")
            if not mid:
                raise invalid("text_delta needs meta.message_id")
            flushed = self.assembler.add(stream_id, mid, role, ev.get("content", ""), ev.get("ts"), meta,
                                         module=client.client_id, user_facing=client.user_facing)
            if flushed is not None:
                return self._ingest_one(conn, self._delta_client(flushed, client), st, flushed)
            return {"status": "buffered", "event_id": None}
        # a non-delta event first flushes this stream's assembled deltas (keeps order)
        for assembled in self.assembler.flush_stream(stream_id):
            self._ingest_one(conn, self._delta_client(assembled, client), st, assembled)
            st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (stream_id,)).fetchone()

        # ---- redaction (before anything is written)
        content, n1 = secrets.redact(ev.get("content", ""))
        meta, n2 = secrets.redact_obj(meta)
        flags: list[str] = []
        if n1 + n2:
            flags.append("secret_redacted")

        # ---- blob split
        blob_ref = None
        full_content = content
        blob_sha8 = None
        if len(content) > filters.BLOB_THRESHOLD and not self.vault_mode:     # the vault keeps big payloads inline (encrypted)
            blob_ref, sha = self.raw.put_blob(content)
            blob_sha8 = sha[:8]
            content = content[: filters.BLOB_PREVIEW]
            flags.append("blob")

        # ---- time, ids, seq
        ingested_at = timeutil.now_iso()
        ts = timeutil.iso(timeutil.parse_iso(ev["ts"])) if ev.get("ts") else ingested_at
        event_id = ev.get("event_id") or ids.new_id("ev")
        seq = st["last_seq"] + 1

        # ---- trust, injection, filtered text
        tool_name = meta.get("tool_name")
        tier = trust.tier_for(role, kind, meta, client_id=client.client_id, user_facing=client.user_facing,
                              tool_name=tool_name)
        if injection.is_suspect(full_content, tier):
            flags.append("injection_suspect")
        if kind == "thinking":
            flags.append("thinking")
        ftext, stubbed = filters.filtered_text(role, kind, full_content, meta,
                                               include_thinking=self.cfg.observer.include_thinking,
                                               blob_sha8=blob_sha8)
        if stubbed:
            flags.append("stubbed")
        if kind == "status" and ftext:
            prev = conn.execute("SELECT filtered_text, ts FROM event_index WHERE stream_id=? AND kind='status' "
                                "ORDER BY seq DESC LIMIT 1", (stream_id,)).fetchone()
            if prev and prev["filtered_text"] == ftext and _secs_between(prev["ts"], ts) < 60:
                ftext = ""  # heartbeat-like: raw keeps it, observer does not see it
        ftoks = tokens.count(ftext)

        # ---- raw append (privacy private handled by vault in Phase 5)
        raw_offset = raw_length = None
        if st["raw_path"]:
            record = {"v": 1, "event_id": event_id, "stream_id": stream_id, "seq": seq, "ts": ts,
                      "ingested_at": ingested_at, "module": client.client_id, "role": role, "kind": kind,
                      "trust": tier, "privacy": st["privacy"], "content": content, "blob_ref": blob_ref,
                      "meta": meta, "idem_key": idem}
            raw_offset, raw_length = self.raw.append(st["raw_path"], record)
        elif self.vault_mode and not st["incognito"]:
            conn.execute("INSERT INTO raw_event(event_id, stream_id, seq, ts, role, kind, content, meta_json, idem_key) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (event_id, stream_id, seq, ts, role, kind, full_content,
                                                        json.dumps(meta) if meta else None, idem))

        rec = {"event_id": event_id, "stream_id": stream_id, "seq": seq, "ts": ts, "ingested_at": ingested_at,
               "role": role, "kind": kind, "trust": tier, "privacy": st["privacy"], "tool_name": tool_name,
               "blob_ref": blob_ref, "meta": meta, "idem_key": idem, "content": content}
        self._index_event(conn, st, rec, full_content, flags, ftext, ftoks, raw_offset, raw_length,
                          client_id=client.client_id)
        return {"event_id": event_id, "seq": seq, "status": "stored"}

    # ----------------------------------------------------------------- stage B: index + ledgers (also used by recovery)
    def _index_event(self, conn, st, rec: dict, full_content: str, flags: list[str], ftext: str, ftoks: int,
                     raw_offset, raw_length, *, client_id: str) -> None:
        stream_id, event_id, seq = st["stream_id"], rec["event_id"], rec["seq"]
        role, kind, meta, ts = rec["role"], rec["kind"], rec["meta"] or {}, rec["ts"]
        tier, tool_name, blob_ref, idem = rec["trust"], rec.get("tool_name"), rec.get("blob_ref"), rec.get("idem_key")
        ingested_at = rec["ingested_at"]
        conn.execute("INSERT INTO event_index(event_id, stream_id, seq, ts, ingested_at, role, kind, trust, privacy, "
                     "tool_name, tool_call_id, filtered_text, tokens, blob_ref, raw_offset, raw_length, flags, "
                     "idem_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (event_id, stream_id, seq, ts, ingested_at, role, kind, tier, st["privacy"], tool_name,
                      meta.get("tool_call_id"), ftext, ftoks, blob_ref, raw_offset, raw_length, ",".join(flags), idem))
        if ftext:
            conn.execute("INSERT INTO event_fts(event_id, stream_id, filtered_text) VALUES (?,?,?)",
                         (event_id, stream_id, ftext))
        # ---- ledgers
        task_id = st["task_id"]
        if role == "tool_call":
            tooling.record_tool_call(conn, stream_id=stream_id, task_id=task_id, event_id=event_id, ts=ts, meta=meta,
                                     content=full_content)
        elif role == "tool_result":
            tooling.record_tool_result(conn, stream_id=stream_id, task_id=task_id, event_id=event_id, ts=ts,
                                       meta=meta, content=full_content)
        elif meta.get("paths"):
            tooling.record_artifacts(conn, stream_id=stream_id, task_id=task_id, event_id=event_id, ts=ts, tool=None,
                                     args=None, meta=meta, content=full_content)
        if task_id and (meta.get("task_status") or meta.get("plan_step")):
            self._explicit_task_meta(conn, task_id, meta, tier, client_id, event_id)
            if meta.get("task_status"):
                self._observer_check(conn, stream_id, trigger="task_status")

        # ---- preamble
        if st["kind"] in PREAMBLE_KINDS and role == "user" and kind == "message" and ftext:
            self._capture_preamble(conn, st, event_id, ftext)
        elif meta.get("pin_preamble") and kind == "status":
            blockstore.upsert(conn, f"preamble:{stream_id}", "preamble", full_content, char_limit=8000, locked=True,
                              updated_by=client_id)

        # ---- stream counters
        add_tok = 0 if (kind in OBSERVER_ROLES_EXCLUDED_KINDS and not self.cfg.observer.include_thinking) else ftoks
        conn.execute("UPDATE stream SET last_seq=?, unobserved_tokens=unobserved_tokens+? WHERE stream_id=?",
                     (seq, add_tok, stream_id))
        self._observer_check(conn, stream_id, trigger="event")

    # ----------------------------------------------------------------- crash recovery (plan 23.4)
    def recover(self) -> dict:
        """Re-index raw JSONL lines that have no event_index row (crash between raw write and DB commit)."""
        stats = {"streams": 0, "reindexed": 0, "torn_repaired": 0}
        streams = self.db.query("SELECT stream_id FROM stream WHERE raw_path IS NOT NULL")
        for srow in streams:
            sid = srow["stream_id"]

            def _w(conn, sid=sid):
                st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (sid,)).fetchone()
                if st is None or not st["raw_path"]:
                    return 0, 0
                repaired = 1 if self.raw.repair_torn_tail(st["raw_path"]) else 0
                last = conn.execute("SELECT COALESCE(MAX(raw_offset + raw_length), 0) o FROM event_index "
                                    "WHERE stream_id=?", (sid,)).fetchone()["o"]
                n = 0
                for off, length, rec in self.raw.iter_lines(st["raw_path"], last):
                    if not rec or rec.get("erased") or not rec.get("event_id"):
                        continue
                    if conn.execute("SELECT 1 FROM event_index WHERE event_id=?", (rec["event_id"],)).fetchone():
                        continue
                    st = conn.execute("SELECT * FROM stream WHERE stream_id=?", (sid,)).fetchone()
                    self._reindex_record(conn, st, rec, off, length)
                    n += 1
                return n, repaired

            n, rep = self.db.write(_w)
            stats["reindexed"] += n
            stats["torn_repaired"] += rep
            stats["streams"] += 1
        return stats

    def _reindex_record(self, conn, st, rec: dict, off: int, length: int) -> None:
        meta = rec.get("meta") or {}
        full = rec.get("content", "")
        if rec.get("blob_ref"):
            full = self.raw.get_blob(rec["blob_ref"]) or full
        flags = []
        if rec.get("blob_ref"):
            flags.append("blob")
        if rec["kind"] == "thinking":
            flags.append("thinking")
        if injection.is_suspect(full, rec.get("trust", "S2")):
            flags.append("injection_suspect")
        sha8 = rec["blob_ref"].rsplit("/", 1)[-1][:8] if rec.get("blob_ref") else None
        ftext, stubbed = filters.filtered_text(rec["role"], rec["kind"], full, meta,
                                               include_thinking=self.cfg.observer.include_thinking, blob_sha8=sha8)
        if stubbed:
            flags.append("stubbed")
        r = {"event_id": rec["event_id"], "seq": rec["seq"], "ts": rec["ts"],
             "ingested_at": rec.get("ingested_at") or rec["ts"], "role": rec["role"], "kind": rec["kind"],
             "trust": rec.get("trust", "S2"), "privacy": st["privacy"], "tool_name": meta.get("tool_name"),
             "blob_ref": rec.get("blob_ref"), "meta": meta, "idem_key": rec.get("idem_key"),
             "content": rec.get("content", ""), "stream_id": st["stream_id"]}
        self._index_event(conn, st, r, full, flags, ftext, tokens.count(ftext), off, length,
                          client_id=rec.get("module") or st["module"])

    # ----------------------------------------------------------------- helpers
    def _observer_check(self, conn, stream_id: str, trigger: str) -> None:
        if self.on_observer_check is not None:
            self.on_observer_check(conn, {"stream_id": stream_id, "trigger": trigger})

    def _explicit_task_meta(self, conn, task_id, meta, tier, actor, event_id) -> None:
        ops = []
        ts_ = meta.get("task_status")
        if ts_ in taskled.TASK_STATUSES:
            ops.append({"op": "set_task_status", "status": ts_})
        step = meta.get("plan_step")
        if isinstance(step, str) and step:
            row = conn.execute("SELECT plan_json FROM task WHERE task_id=?", (task_id,)).fetchone()
            if row and any(s["step_id"] == step for s in json.loads(row["plan_json"] or "[]")):
                ops.append({"op": "set_current_step", "step_id": step})
        for op in ops:
            try:
                taskled.apply_op(conn, task_id, op, actor=actor, trust=tier, event_id=event_id)
            except ApiError:
                pass

    def _capture_preamble(self, conn, st, event_id: str, text: str) -> None:
        sid = st["stream_id"]
        if conn.execute("SELECT 1 FROM event_index WHERE stream_id=? AND role='tool_call' LIMIT 1", (sid,)).fetchone():
            return
        scope = f"preamble:{sid}"
        row = blockstore.get(conn, scope, "preamble")
        n_prev = conn.execute("SELECT COUNT(*) c FROM event_index WHERE stream_id=? AND role='user' AND seq<"
                              "(SELECT seq FROM event_index WHERE event_id=?)", (sid, event_id)).fetchone()["c"]
        if n_prev >= 3:
            return
        cur = row["text"] if row else ""
        if tokens.count(cur + "\n" + text) > 2000:
            text = tokens.truncate(text, max(0, 2000 - tokens.count(cur)))
        if text.strip():
            blockstore.upsert(conn, scope, "preamble", (cur + "\n" + text).strip(), char_limit=12000, locked=True,
                              updated_by="system")


def _secs_between(a: str, b: str) -> float:
    return abs((timeutil.parse_iso(b) - timeutil.parse_iso(a)).total_seconds())
