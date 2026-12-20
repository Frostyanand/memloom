"""Owner control routes of the UI (plan 21, phase 6): review queue, run diff + revert, pins & rules, tags & entities, routines,
privacy and bridge toggles, erase, health/eval. Every route sits behind the UI session + CSRF dependency passed in as `session`."""
from __future__ import annotations

import json
import threading

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from memfab import ids, timeutil
from memfab.errors import ApiError, not_found
from memfab.ledgers import routines as routled
from memfab.sleep import guards
from memfab.store import memory as M, tags as tagstore


class _B(BaseModel):
    model_config = {"extra": "forbid"}


class ResolveReq(_B):
    action: str                                  # accept | reject | dismiss


class BlockReq(_B):
    text: str


class TagReq(_B):
    into: str | None = None
    new_name: str | None = None


class EntityReq(_B):
    into: str | None = None
    name: str | None = None
    alias: str | None = None
    description: str | None = None


class RoutineReq(_B):
    global_instructions: str


class BridgeReq(_B):
    module: str | None = None
    enabled: bool | None = None
    kind: str | None = None
    kind_enabled: bool | None = None


class EvalReq(_B):
    suites: list[str] = ["QA", "ABS", "ACL"]


class ErasePreview(_B):
    cascade: bool = True


class Closure(_B):
    closure_status: str


class Correct(_B):
    new_text: str
    reason: str | None = None


SAFE_EVALS = {"QA", "KU", "ABS", "DEDUP", "VERB", "ACL", "TMP", "KUH"}


def build(svc_of, session) -> APIRouter:
    r = APIRouter()

    # ------------------------------------------------------------------ review queue
    @r.get("/ui/api/review")
    def review(request: Request, c=Depends(session)):
        svc = svc_of(request)
        q = svc.db.query
        items = [dict(x) for x in q("SELECT * FROM review_item WHERE status='open' ORDER BY created_at DESC LIMIT 200")]
        for x in items:
            x["ref_ids"] = json.loads(x.pop("ref_ids_json"))
            x["refs"] = []
            for mid in x["ref_ids"][:6]:
                m = M.get(svc.db.read(), mid)
                if m:
                    x["refs"].append({"mem_id": mid, "text": m["text"], "status": m["status"], "namespace": m["namespace"], "trust": m["trust"]})
        disputed = [M.item_dict(m) for m in q("SELECT * FROM memory WHERE status='disputed' ORDER BY recorded_at DESC LIMIT 100")]
        tentative = [M.item_dict(m) for m in q("SELECT * FROM memory WHERE status='tentative' AND (namespace LIKE 'user/%' OR namespace='life') "
                                               "ORDER BY recorded_at DESC LIMIT 100")]
        last = q("SELECT run_id, status, started_at, finished_at, abort_reason, stats_json FROM run WHERE kind='sleep' ORDER BY started_at DESC LIMIT 10")
        return {"review": items, "disputed": disputed, "tentative": tentative, "runs": [dict(x) for x in last]}

    @r.post("/ui/api/review/{review_id}")
    def resolve(review_id: str, body: ResolveReq, request: Request, c=Depends(session)):
        svc = svc_of(request)
        if body.action not in ("accept", "reject", "dismiss"):
            raise ApiError("invalid", "action must be accept, reject or dismiss", 400)
        row = svc.db.query_one("SELECT * FROM review_item WHERE review_id=?", (review_id,))
        if row is None:
            raise not_found("review item", id=review_id)
        refs = json.loads(row["ref_ids_json"])
        status = {"accept": "accepted", "reject": "rejected", "dismiss": "dismissed"}[body.action]
        effects = []
        for mid in refs:
            m = svc.db.query_one("SELECT status FROM memory WHERE mem_id=?", (mid,))
            if m is None or body.action == "dismiss":
                continue
            if m["status"] in ("disputed", "tentative") and body.action == "accept":
                svc.db.write(lambda cn, mid=mid: cn.execute("UPDATE memory SET status='active', updated_at=? WHERE mem_id=?", (timeutil.now_iso(), mid)))
                effects.append(f"{mid}:active")
            elif m["status"] in ("disputed", "tentative") and body.action == "reject":
                svc.suppress(c, mid, True)
                effects.append(f"{mid}:suppressed")
        svc.db.write(lambda cn: cn.execute("UPDATE review_item SET status=?, resolved_at=? WHERE review_id=?", (status, timeutil.now_iso(), review_id)))
        return {"ok": True, "status": status, "effects": effects}

    @r.post("/ui/api/memory/{ident}/decide")
    def decide(ident: str, body: ResolveReq, request: Request, c=Depends(session)):
        """Accept / reject a disputed or tentative item directly (no review row)."""
        svc = svc_of(request)
        home = svc._for_mem(ident)
        row = M.resolve_id(home.db.read(), ident)
        if not row:
            raise not_found("memory item", id=ident)
        mid = row[0]["mem_id"]
        if body.action == "accept":
            home.db.write(lambda cn: cn.execute("UPDATE memory SET status='active', updated_at=? WHERE mem_id=? AND status IN ('disputed','tentative')",
                                                (timeutil.now_iso(), mid)))
        elif body.action == "reject":
            home.memops.suppress(c, mid, True)
        else:
            raise ApiError("invalid", "action must be accept or reject", 400)
        return {"ok": True}

    @r.get("/ui/api/runs/{run_id}/diff")
    def run_diff(run_id: str, request: Request, c=Depends(session)):
        svc = svc_of(request)
        run = svc.db.query_one("SELECT * FROM run WHERE run_id=?", (run_id,))
        if run is None:
            raise not_found("run", id=run_id)
        counts = [dict(x) for x in svc.db.query("SELECT tbl, op, COUNT(*) n FROM change_log WHERE run_id=? GROUP BY tbl, op ORDER BY tbl, op", (run_id,))]
        sample = []
        for x in svc.db.query("SELECT tbl, op, row_key, before_json, after_json FROM change_log WHERE run_id=? AND tbl='memory' ORDER BY change_id LIMIT 40", (run_id,)):
            b = json.loads(x["before_json"]) if x["before_json"] else {}
            a = json.loads(x["after_json"]) if x["after_json"] else {}
            sample.append({"op": x["op"], "mem_id": x["row_key"], "before": b.get("text"), "after": a.get("text"), "status": a.get("status")})
        return {"run": dict(run), "counts": counts, "sample": sample}

    @r.post("/ui/api/runs/{run_id}/revert")
    def run_revert(run_id: str, request: Request, c=Depends(session)):
        return guards.revert(svc_of(request), run_id)

    # ------------------------------------------------------------------ pins & rules
    @r.get("/ui/api/blocks")
    def blocks(request: Request, c=Depends(session)):
        svc = svc_of(request)
        out = [dict(x) for x in svc.db.query("SELECT block_id, scope, label, text, char_limit, locked, version, updated_by, updated_at FROM block "
                                             "WHERE scope NOT LIKE 'preamble:%' ORDER BY scope, label")]
        vs = svc.vault.stack
        if vs is not None:
            out += [{**dict(x), "vault": True} for x in vs.db.query(
                "SELECT block_id, scope, label, text, char_limit, locked, version, updated_by, updated_at FROM block ORDER BY scope, label")]
        pins = [M.item_dict(m) for m in svc.db.query("SELECT * FROM memory WHERE tier='pinned' AND status IN ('active','tentative') ORDER BY recorded_at DESC LIMIT 200")]
        return {"blocks": out, "pins": pins}

    @r.put("/ui/api/blocks/{block_id}")
    def put_block(block_id: str, body: BlockReq, request: Request, c=Depends(session)):
        svc = svc_of(request)
        home = svc if svc.db.query_one("SELECT 1 FROM block WHERE block_id=?", (block_id,)) else (svc.vault.stack or svc)
        return home.put_block(c, block_id, body.text)

    @r.get("/ui/api/blocks/{block_id}/history")
    def block_history(block_id: str, request: Request, c=Depends(session)):
        svc = svc_of(request)
        home = svc if svc.db.query_one("SELECT 1 FROM block WHERE block_id=?", (block_id,)) else (svc.vault.stack or svc)
        return {"history": [dict(x) for x in home.db.query("SELECT version, text, updated_by, updated_at FROM block_history WHERE block_id=? ORDER BY version DESC LIMIT 30", (block_id,))]}

    @r.post("/ui/api/memory/{ident}/pin")
    def pin(ident: str, request: Request, c=Depends(session)):
        return svc_of(request).pin(c, ident, True)

    @r.post("/ui/api/memory/{ident}/unpin")
    def unpin(ident: str, request: Request, c=Depends(session)):
        return svc_of(request).pin(c, ident, False)

    @r.post("/ui/api/memory/{ident}/suppress")
    def suppress(ident: str, request: Request, c=Depends(session)):
        return svc_of(request).suppress(c, ident, True)

    @r.post("/ui/api/memory/{ident}/unsuppress")
    def unsuppress(ident: str, request: Request, c=Depends(session)):
        return svc_of(request).suppress(c, ident, False)

    @r.post("/ui/api/memory/{ident}/closure")
    def closure(ident: str, body: Closure, request: Request, c=Depends(session)):
        return svc_of(request).closure(c, ident, body.closure_status)

    @r.post("/ui/api/memory/{ident}/correct")
    def correct(ident: str, body: Correct, request: Request, c=Depends(session)):
        return svc_of(request).correct(c, ident, body.model_dump(exclude_none=True))

    @r.delete("/ui/api/memory/{ident}")
    def erase(ident: str, request: Request, cascade: bool = True, confirm: str = "", c=Depends(session)):
        if confirm != "erase":
            raise ApiError("invalid", "confirmation required: confirm=erase", 400)
        return svc_of(request).erase(c, ident, cascade)

    @r.get("/ui/api/memory/{ident}/erase-preview")
    def erase_preview(ident: str, request: Request, cascade: bool = True, c=Depends(session)):
        """What an erase would remove (ids and counts only, no text)."""
        from memfab import erase as erasemod
        svc = svc_of(request)
        home = svc._for_mem(ident)
        conn = home.db.read()
        row = M.resolve_id(conn, ident)
        if not row:
            raise not_found("memory item", id=ident)
        mids = erasemod.collect(conn, row[0]["mem_id"], cascade)
        q = ",".join("?" * len(mids))
        ev = conn.execute(f"SELECT COUNT(DISTINCT event_id) FROM provenance WHERE mem_id IN ({q})", mids).fetchone()[0]
        sm = sum(1 for s in conn.execute("SELECT child_ids_json FROM summary") if set(json.loads(s[0])) & set(mids))
        return {"items": len(mids), "mem_ids": mids, "raw_events": ev, "summaries": sm}

    # ------------------------------------------------------------------ tags & entities
    @r.get("/ui/api/tags")
    def tags(request: Request, c=Depends(session)):
        svc = svc_of(request)
        return {"tags": [dict(x) for x in svc.db.query("SELECT tag, parent, description, usage, status, merged_into FROM tag ORDER BY status, tag")],
                "aliases": [dict(x) for x in svc.db.query("SELECT alias, tag FROM tag_alias ORDER BY tag")]}

    @r.post("/ui/api/tags/{tag}/accept")
    def tag_accept(tag: str, request: Request, c=Depends(session)):
        svc = svc_of(request)
        n = svc.db.write(lambda cn: cn.execute("UPDATE tag SET status='active' WHERE tag=? AND status='proposed'", (tag,)).rowcount)
        if not n:
            raise not_found("proposed tag", tag=tag)
        return {"ok": True}

    @r.post("/ui/api/tags/{tag}/merge")
    def tag_merge(tag: str, body: TagReq, request: Request, c=Depends(session)):
        svc = svc_of(request)
        if not body.into or body.into == tag:
            raise ApiError("invalid", "`into` must be another tag", 400)

        def _w(cn):
            tgt = tagstore.resolve(cn, body.into)
            if tgt is None or not cn.execute("SELECT 1 FROM tag WHERE tag=?", (tag,)).fetchone():
                raise not_found("tag", tag=tag)
            cn.execute("UPDATE OR IGNORE mem_tag SET tag=? WHERE tag=?", (tgt, tag))
            cn.execute("DELETE FROM mem_tag WHERE tag=?", (tag,))
            cn.execute("INSERT OR REPLACE INTO tag_alias(alias, tag) VALUES (?,?)", (tag, tgt))
            cn.execute("UPDATE tag SET status='merged', merged_into=? WHERE tag=?", (tgt, tag))
            cn.execute("UPDATE tag SET usage=(SELECT COUNT(*) FROM mem_tag WHERE tag=?) WHERE tag=?", (tgt, tgt))
        svc.db.write(_w)
        return {"ok": True}

    @r.post("/ui/api/tags/{tag}/rename")
    def tag_rename(tag: str, body: TagReq, request: Request, c=Depends(session)):
        new = (body.new_name or "").strip().lower().replace(" ", "-")
        if not new:
            raise ApiError("invalid", "new_name required", 400)

        def _w(cn):
            if cn.execute("SELECT 1 FROM tag WHERE tag=?", (new,)).fetchone():
                raise ApiError("conflict", "a tag with that name exists: merge instead", 409)
            if not cn.execute("SELECT 1 FROM tag WHERE tag=?", (tag,)).fetchone():
                raise not_found("tag", tag=tag)
            cn.execute("INSERT INTO tag(tag, parent, description, usage, status, merged_into, created_at) "
                       "SELECT ?, parent, description, usage, status, merged_into, created_at FROM tag WHERE tag=?", (new, tag))
            cn.execute("UPDATE tag SET parent=? WHERE parent=?", (new, tag))
            cn.execute("UPDATE mem_tag SET tag=? WHERE tag=?", (new, tag))
            cn.execute("UPDATE tag_alias SET tag=? WHERE tag=?", (new, tag))
            cn.execute("UPDATE tag SET merged_into=? WHERE merged_into=?", (new, tag))
            cn.execute("DELETE FROM tag WHERE tag=?", (tag,))
            cn.execute("INSERT OR REPLACE INTO tag_alias(alias, tag) VALUES (?,?)", (tag, new))
        svc_of(request).db.write(_w)
        return {"ok": True}

    @r.get("/ui/api/entities")
    def entities(request: Request, q: str = "", namespace: str = "", limit: int = 100, c=Depends(session)):
        svc = svc_of(request)
        where, params = ["e.merged_into IS NULL"], []
        if q:
            where.append("(e.norm_name LIKE ? OR e.aliases_json LIKE ?)")
            params += [f"%{q.lower()}%", f"%{q}%"]
        if namespace:
            where.append("e.namespace LIKE ?")
            params.append(namespace.rstrip("*") + "%")
        rows = svc.db.query(f"SELECT e.entity_id, e.namespace, e.name, e.kind, e.aliases_json, e.description, "
                            f"(SELECT COUNT(*) FROM mem_entity me WHERE me.entity_id=e.entity_id) AS items FROM entity e WHERE {' AND '.join(where)} "
                            f"ORDER BY items DESC, e.name LIMIT ?", (*params, min(limit, 300)))
        out = []
        for x in rows:
            d = dict(x)
            d["aliases"] = json.loads(d.pop("aliases_json") or "[]")
            out.append(d)
        return {"entities": out}

    @r.post("/ui/api/entities/{entity_id}/merge")
    def entity_merge(entity_id: str, body: EntityReq, request: Request, c=Depends(session)):
        svc = svc_of(request)

        def _w(cn):
            a = cn.execute("SELECT * FROM entity WHERE entity_id=? AND merged_into IS NULL", (entity_id,)).fetchone()
            b = cn.execute("SELECT * FROM entity WHERE entity_id=? AND merged_into IS NULL", (body.into or "",)).fetchone()
            if a is None or b is None or a["entity_id"] == b["entity_id"]:
                raise ApiError("invalid", "both entities must exist and differ", 400)
            if a["namespace"] != b["namespace"]:
                raise ApiError("invalid", "entities live in different namespaces", 400)
            cn.execute("UPDATE OR IGNORE mem_entity SET entity_id=? WHERE entity_id=?", (b["entity_id"], a["entity_id"]))
            cn.execute("DELETE FROM mem_entity WHERE entity_id=?", (a["entity_id"],))
            cn.execute("UPDATE OR IGNORE entity_alias SET entity_id=? WHERE entity_id=?", (b["entity_id"], a["entity_id"]))
            cn.execute("INSERT OR IGNORE INTO entity_alias(namespace, norm_alias, entity_id) VALUES (?,?,?)", (b["namespace"], a["norm_name"], b["entity_id"]))
            al = sorted(set(json.loads(b["aliases_json"] or "[]")) | {a["name"]} | set(json.loads(a["aliases_json"] or "[]")))
            cn.execute("UPDATE entity SET aliases_json=?, updated_at=? WHERE entity_id=?", (json.dumps(al), timeutil.now_iso(), b["entity_id"]))
            cn.execute("UPDATE entity SET merged_into=?, updated_at=? WHERE entity_id=?", (b["entity_id"], timeutil.now_iso(), a["entity_id"]))
        svc.db.write(_w)
        return {"ok": True}

    @r.post("/ui/api/entities/{entity_id}/edit")
    def entity_edit(entity_id: str, body: EntityReq, request: Request, c=Depends(session)):
        svc = svc_of(request)

        def _w(cn):
            e = cn.execute("SELECT * FROM entity WHERE entity_id=? AND merged_into IS NULL", (entity_id,)).fetchone()
            if e is None:
                raise not_found("entity", id=entity_id)
            now = timeutil.now_iso()
            if body.name:
                cn.execute("UPDATE entity SET name=?, norm_name=?, updated_at=? WHERE entity_id=?", (body.name.strip(), M.norm_loose(body.name) if hasattr(M, "norm_loose") else body.name.strip().lower(), now, entity_id))
            if body.alias:
                al = sorted(set(json.loads(e["aliases_json"] or "[]")) | {body.alias.strip()})
                cn.execute("UPDATE entity SET aliases_json=?, updated_at=? WHERE entity_id=?", (json.dumps(al), now, entity_id))
                cn.execute("INSERT OR IGNORE INTO entity_alias(namespace, norm_alias, entity_id) VALUES (?,?,?)", (e["namespace"], body.alias.strip().lower(), entity_id))
            if body.description is not None:
                cn.execute("UPDATE entity SET description=?, updated_at=? WHERE entity_id=?", (body.description[:300], now, entity_id))
        svc.db.write(_w)
        return {"ok": True}

    # ------------------------------------------------------------------ routines
    @r.get("/ui/api/routines")
    def routines(request: Request, c=Depends(session)):
        db = svc_of(request).db
        return {"routines": [routled.get_routine(db.read(), x["routine_id"]) for x in db.query("SELECT routine_id FROM routine ORDER BY title")]}

    @r.put("/ui/api/routines/{routine_id}")
    def routine_edit(routine_id: str, body: RoutineReq, request: Request, c=Depends(session)):
        svc = svc_of(request)
        n = svc.db.write(lambda cn: cn.execute("UPDATE routine SET global_instructions=?, updated_at=? WHERE routine_id=?",
                                               (body.global_instructions[:4000], timeutil.now_iso(), routine_id)).rowcount)
        if not n:
            raise not_found("routine", id=routine_id)
        return {"ok": True}

    # ------------------------------------------------------------------ privacy
    @r.get("/ui/api/privacy")
    def privacy(request: Request, c=Depends(session)):
        svc = svc_of(request)
        egress = []
        p = svc.paths.logs_dir / "egress.log"
        if p.exists():
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()[-100:]:
                try:
                    egress.append(json.loads(ln))
                except ValueError:
                    pass
        b = svc.cfg.bridge
        mods = sorted({x["module"] for x in svc.db.query("SELECT DISTINCT module FROM stream")} | set(b.per_module_overrides))
        return {"vault": {"state": svc.vault.state(), "last_error": svc.vault.last_error},
                "bridge": {"enabled": b.enabled, "source_kinds": b.source_kinds, "all_kinds": ["master", "routine_run", "voice", "chat", "browser_task", "meeting"],
                           "modules": [{"module": m, "enabled": b.per_module_overrides.get(m, True)} for m in mods],
                           "excluded_namespaces": b.source_namespaces_excluded},
                "clients": svc.registry.list(), "egress": egress[::-1],
                "cloud": {"upgrade_on_cloud": svc.cfg.cloud.upgrade_on_cloud, "allowed_job_kinds": svc.cfg.cloud.allowed_job_kinds}}

    @r.post("/ui/api/privacy/vault/{action}")
    def vault_action(action: str, request: Request, c=Depends(session)):
        v = svc_of(request).vault
        if action == "lock":
            return v.lock()
        if action == "unlock":
            return v.unlock()
        raise ApiError("invalid", "action must be lock or unlock", 400)

    @r.post("/ui/api/privacy/bridge")
    def bridge(body: BridgeReq, request: Request, c=Depends(session)):
        svc = svc_of(request)
        b = svc.cfg.bridge
        if body.module is not None and body.enabled is not None:
            b.per_module_overrides[body.module] = body.enabled
        if body.kind is not None and body.kind_enabled is not None:
            kinds = [k for k in b.source_kinds if k != body.kind]
            if body.kind_enabled:
                kinds.append(body.kind)
            b.source_kinds = kinds
        svc.db.write(lambda cn: cn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('bridge_overrides', ?)",
                                           (json.dumps({"modules": b.per_module_overrides, "kinds": b.source_kinds}),)))
        return {"ok": True, "modules": b.per_module_overrides, "kinds": b.source_kinds}

    @r.post("/ui/api/privacy/clients/{client_id}/revoke")
    def revoke(client_id: str, request: Request, c=Depends(session)):
        if client_id == "ui":
            raise ApiError("invalid", "the UI client cannot be revoked from the UI", 400)
        svc_of(request).registry.revoke(client_id)
        return {"ok": True}

    # ------------------------------------------------------------------ health / eval
    @r.get("/ui/api/evals")
    def evals(request: Request, c=Depends(session)):
        rows = svc_of(request).db.query("SELECT suite, run_at, metrics_json, passed FROM eval_result ORDER BY run_at DESC LIMIT 200")
        out = []
        for x in rows:
            d = dict(x)
            d["metrics"] = json.loads(d.pop("metrics_json"))
            out.append(d)
        return {"results": out, "running": bool(getattr(svc_of(request), "_eval_running", False))}

    @r.post("/ui/api/evals/run")
    def eval_run(body: EvalReq, request: Request, c=Depends(session)):
        svc = svc_of(request)
        suites = [s.upper() for s in body.suites]
        if not suites or any(s not in SAFE_EVALS for s in suites):
            raise ApiError("invalid", f"suites must be among {sorted(SAFE_EVALS)}", 400)
        if getattr(svc, "_eval_running", False):
            raise ApiError("conflict", "an eval is already running", 409)
        svc._eval_running = True

        def _go():
            # a separate process: the harness swaps the process clock, which must never happen inside the live server
            import subprocess
            import sys
            try:
                subprocess.run([sys.executable, "-m", "memfab.cli", "--workspace", str(svc.paths.workspace), "eval", "run", *suites,
                                "--embedder", "hash", "--projects", "8"], cwd=str(svc.paths.module_dir), capture_output=True, timeout=1800,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:    # noqa: BLE001
                pass
            finally:
                svc._eval_running = False
        threading.Thread(target=_go, daemon=True).start()
        return {"started": suites}

    @r.post("/ui/api/reindex")
    def reindex(request: Request, c=Depends(session)):
        svc = svc_of(request)
        out = {"main": svc.embed.drain(batch=128)}
        if svc.vault.stack is not None:
            out["vault"] = svc.vault.stack.embed.drain(batch=128)
        return out

    return r
