"""Explicit memory operations: remember, correct (+tombstone), pin, suppress, closure, feedback (plan 19.2, 22.4)."""
from __future__ import annotations


from memfab import auth, ids, timeutil
from memfab.errors import ApiError, conflict, invalid, not_found, scope_denied
from memfab.observer.schema import SUBTYPE_TYPE
from memfab.store import memory as M, retention

VISIBLE = ("active", "tentative", "disputed", "suppressed", "superseded")


class MemOps:
    def __init__(self, svc):
        self.svc = svc

    # ------------------------------------------------------------------ lookup
    def _row(self, client, ident: str, *, write: bool):
        rows = M.resolve_id(self.svc.db.read(), ident)
        rows = [r for r in rows if (client.can_write(r["namespace"]) if write else client.can_read(r["namespace"]))]
        if not rows:
            raise not_found("memory item", id=ident)
        if len(rows) > 1:
            raise ApiError("ambiguous_id", "short id matches several items", 409, {"candidates": [r["mem_id"] for r in rows[:5]]})
        return rows[0]

    @staticmethod
    def _owner(client) -> bool:
        return bool(client.user_facing)

    # ------------------------------------------------------------------ remember
    def remember(self, client, body: dict, *, bridged_from: str | None = None) -> dict:
        ns = body.get("namespace") or ""
        sub = body.get("subtype") or ""
        text = (body.get("text") or "").strip()
        if not auth.valid_namespace(ns):
            raise invalid(f"invalid namespace {ns!r}")
        if sub not in SUBTYPE_TYPE:
            raise invalid(f"invalid subtype {sub!r}")
        if len(text) < 8 or len(text) > 400:
            raise invalid("text must be 8-400 characters")
        share = bool(body.get("share_to_life"))
        user_origin = body.get("origin") == "user" and client.user_facing
        if ns == "life" or share:
            if not (client.can_write("life") or (client.can_share("life") and user_origin)):
                raise scope_denied("this client may not write to 'life'", namespace="life")
        if ns != "life" and not client.can_write(ns):
            raise scope_denied(f"client {client.client_id!r} may not write namespace {ns!r}", namespace=ns)
        privacy = auth.privacy_for_namespace(ns)
        if privacy == "private" and not self.svc.vault_mode:
            from memfab.errors import vault_locked
            raise vault_locked()
        trust = "S0" if user_origin else "S2"
        importance = float(body.get("importance", 0.8))
        if not 0.0 <= importance <= 1.0:
            raise invalid("importance must be within 0..1")
        verb = body.get("verbatim")
        extractor = "user" if user_origin else f"api:{client.client_id}"

        def _w(conn):
            h = M.text_hash(text)
            if trust != "S0" and conn.execute("SELECT 1 FROM tombstone WHERE namespace=? AND rejected_hash=?", (ns, h)).fetchone():
                raise conflict("this statement was rejected by the owner earlier (tombstone)")
            dup = conn.execute("SELECT mem_id FROM memory WHERE namespace=? AND text_hash=? AND status IN ('active','tentative') "
                               "LIMIT 1", (ns, h)).fetchone()
            if dup:
                M.reinforce(conn, dup["mem_id"], [])
                if trust == "S0":
                    conn.execute("UPDATE memory SET trust='S0', status='active', updated_at=? WHERE mem_id=?",
                                 (timeutil.now_iso(), dup["mem_id"]))
                return dup["mem_id"], False, None
            pairs = []
            for e in body.get("entities") or []:
                eid = M.resolve_entity(conn, ns, e.get("name", ""), e.get("kind", "other"), privacy=privacy)
                if eid:
                    pairs.append((eid, e.get("role", "mention")))
            mid = M.insert_item(conn, namespace=ns, type=SUBTYPE_TYPE[sub], subtype=sub, text=text, verbatim=verb,
                                importance=importance, trust=trust, privacy=privacy, source_module=client.client_id,
                                extractor=extractor, bridged_from=bridged_from, confidence=0.9 if trust == "S0" else 0.7, status="active",
                                entities=pairs, tag_names=body.get("tags") or [], task_id=body.get("task_id"),
                                project_id=body.get("project_id"), cues=body.get("cues") or [], sensitivity=body.get("sensitivity", "normal"),
                                closure_status=body.get("closure_status"))
            life_id = None
            if share and ns != "life":
                life_id = M.insert_item(conn, namespace="life", type=SUBTYPE_TYPE[sub], subtype=sub, text=text,
                                        importance=importance, trust=trust, privacy="personal",
                                        source_module=client.client_id, extractor=extractor, bridged_from=mid,
                                        confidence=0.9 if trust == "S0" else 0.7, entities=[], tag_names=body.get("tags") or [])
            return mid, True, life_id

        mid, created, life_id = self.svc.db.write(_w)
        if created:
            self.svc.bus.publish({"type": "memory_added", "mem_id": mid, "namespace": ns})
        out = self.get(client, mid)
        out["created"] = created
        if life_id:
            out["life_copy"] = life_id
        return out

    def get(self, client, ident: str) -> dict:
        row = self._row(client, ident, write=False)
        ents = [r["name"] for r in self.svc.db.query(
            "SELECT e.name FROM mem_entity me JOIN entity e ON e.entity_id=me.entity_id WHERE me.mem_id=?", (row["mem_id"],))]
        d = M.item_dict(row, entities=ents)
        d["tags"] = [r["tag"] for r in self.svc.db.query("SELECT tag FROM mem_tag WHERE mem_id=?", (row["mem_id"],))]
        return d

    # ------------------------------------------------------------------ correct
    def correct(self, client, ident: str, body: dict) -> dict:
        old = self._row(client, ident, write=True)
        new_text = (body.get("new_text") or "").strip()
        if len(new_text) < 8 or len(new_text) > 400:
            raise invalid("new_text must be 8-400 characters")
        if old["status"] in ("erased", "tombstoned"):
            raise conflict(f"item is {old['status']}")
        trust = "S0" if self._owner(client) else "S2"
        if M.trust_rank(trust) > M.trust_rank(old["trust"]):
            raise scope_denied("a lower-trust client cannot correct a higher-trust item (use the UI)")
        reason = body.get("reason")

        def _w(conn):
            now = timeutil.now_iso()
            mid = M.insert_item(
                conn, namespace=old["namespace"], type=old["type"], subtype=old["subtype"], text=new_text,
                importance=old["importance"], criticality=old["criticality"], trust=trust, privacy=old["privacy"],
                source_module=client.client_id, extractor="user" if trust == "S0" else f"api:{client.client_id}",
                subject_entity_id=old["subject_entity_id"], predicate=old["predicate"], slot_key=old["slot_key"],
                sensitivity=old["sensitivity"], closure_status=old["closure_status"], confidence=0.9 if trust == "S0" else 0.7,
                stream_id=old["stream_id"], task_id=old["task_id"], routine_id=old["routine_id"], project_id=old["project_id"],
                valid_from=now, recorded_at=now,
                entities=[(r["entity_id"], r["role"]) for r in conn.execute("SELECT entity_id, role FROM mem_entity WHERE mem_id=?", (old["mem_id"],))],
                tag_names=[r["tag"] for r in conn.execute("SELECT tag FROM mem_tag WHERE mem_id=?", (old["mem_id"],))])
            M.supersede(conn, old["mem_id"], mid, valid_to=now)
            conn.execute("INSERT INTO tombstone(tomb_id, namespace, slot_key, rejected_text, rejected_hash, reason, "
                         "created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (ids.new_id("tb"), old["namespace"], old["slot_key"], old["text"], M.text_hash(old["text"]),
                          reason, client.client_id, now))
            return mid

        mid = self.svc.db.write(_w)
        self.svc.bus.publish({"type": "memory_added", "mem_id": mid, "namespace": old["namespace"]})
        return self.get(client, mid)

    # ------------------------------------------------------------------ pin / suppress / closure
    def pin(self, client, ident: str, pinned: bool = True) -> dict:
        row = self._row(client, ident, write=True)
        if not self._owner(client):
            raise scope_denied("only the owner (S0 / UI) may pin")
        def _w(conn):
            if pinned:
                conn.execute("UPDATE memory SET tier='pinned', retention_class='core', updated_at=? WHERE mem_id=?",
                             (timeutil.now_iso(), row["mem_id"]))
            else:
                cls = retention.classify(row["subtype"], importance=row["importance"], arousal=row["arousal"],
                                         sensitivity=row["sensitivity"], namespace=row["namespace"],
                                         closure_status=row["closure_status"], pinned=False)
                conn.execute("UPDATE memory SET tier='hot', retention_class=?, updated_at=? WHERE mem_id=?",
                             (cls, timeutil.now_iso(), row["mem_id"]))
        self.svc.db.write(_w)
        return self.get(client, row["mem_id"])

    def suppress(self, client, ident: str, suppressed: bool = True) -> dict:
        row = self._row(client, ident, write=True)
        def _w(conn):
            if suppressed:
                if row["status"] == "suppressed":
                    return
                conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)", (f"prev_status:{row['mem_id']}", row["status"]))
                M.set_status(conn, row["mem_id"], "suppressed")
            else:
                if row["status"] != "suppressed":
                    return
                prev = conn.execute("SELECT v FROM kv WHERE k=?", (f"prev_status:{row['mem_id']}",)).fetchone()
                M.set_status(conn, row["mem_id"], prev["v"] if prev else "active")
                conn.execute("DELETE FROM kv WHERE k=?", (f"prev_status:{row['mem_id']}",))
        self.svc.db.write(_w)
        return self.get(client, row["mem_id"])

    def closure(self, client, ident: str, status: str) -> dict:
        if status not in ("open", "ongoing", "resolved", "do_not_raise"):
            raise invalid("closure_status must be open|ongoing|resolved|do_not_raise")
        row = self._row(client, ident, write=True)
        def _w(conn):
            cls = row["retention_class"]
            if row["retention_class"] != "core" and row["tier"] != "pinned":
                cls = retention.classify(row["subtype"], importance=row["importance"], arousal=row["arousal"],
                                         sensitivity=row["sensitivity"], namespace=row["namespace"], closure_status=status)
            conn.execute("UPDATE memory SET closure_status=?, retention_class=?, updated_at=? WHERE mem_id=?",
                         (status, cls, timeutil.now_iso(), row["mem_id"]))
        self.svc.db.write(_w)
        return self.get(client, row["mem_id"])

    # ------------------------------------------------------------------ feedback
    def feedback(self, client, body: dict) -> dict:
        intent = body.get("intent") or "recall"
        used = [self._row(client, i, write=False)["mem_id"] for i in body.get("used") or []]
        mentioned = [self._row(client, i, write=False)["mem_id"] for i in body.get("mentioned") or []]
        now = timeutil.now_iso()

        def _w(conn):
            for mid in used:
                conn.execute("UPDATE access_log SET used=1 WHERE rowid=(SELECT rowid FROM access_log WHERE mem_id=? AND "
                             "client_id=? AND packed=1 ORDER BY ts DESC LIMIT 1)", (mid, client.client_id))
                conn.execute("UPDATE memory SET use_count=use_count+1, last_used_at=? WHERE mem_id=?", (now, mid))
            for mid in mentioned:
                conn.execute("UPDATE memory SET last_mentioned_at=?, last_used_at=? WHERE mem_id=?", (now, now, mid))
            return len(used), len(mentioned)

        u, m = self.svc.db.write(_w)
        return {"ok": True, "used": u, "mentioned": m, "intent": intent}
