"""MemoryService: the facade used by the HTTP API, MCP bridge, CLI and tests (plan 5, 19)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from memfab import auth, paths as pathsmod, timeutil
from memfab import config as cfgmod
from memfab.auth import Client, ClientRegistry
from memfab.errors import ApiError, invalid, not_found, scope_denied
from memfab.events import EventBus
from memfab.ingest.pipeline import IngestService
from memfab.ledgers import routines as routled
from memfab.ledgers import tasks as taskled
from memfab.embed.base import load_embedder
from memfab.embed.rerank import load_reranker
from memfab.embed.pipeline import EmbedPipeline
from memfab.memops import MemOps
from memfab.metrics import Metrics
from memfab.retrieval.search import Retriever
from memfab.observer import schema as obs_schema, triggers as obs_triggers
from memfab.observer.service import ObserverService
from memfab.sched.core_client import CoreClient, LocalRuntime
from memfab.sched.scheduler import Scheduler
from memfab.store import jobs as jobstore, tags as tagstore
from memfab.retrieval import context as ctx
from memfab.retrieval import recall as rc
from memfab.store import blocks as blockstore
from memfab.store import memory as M
from memfab.store import db as dbm
from memfab.store.raw import RawStore
from memfab.views import render

__version__ = "0.1.0"


class MemoryService:
    def __init__(self, paths: pathsmod.Paths, cfg: cfgmod.Config):
        self.paths, self.cfg = paths, cfg
        paths.ensure_workspace()
        self.vault_mode = False                       # True on the vault-bound copy (see buddy/vault.py)
        self.started_at = timeutil.now_iso()
        self.metrics = Metrics()
        self.bus = EventBus()
        dbm.migrate(paths.memory_db, backup_dir=paths.backups_dir / "daily")
        self.db = dbm.Database(paths.memory_db)
        self.raw = RawStore(paths.workspace, durability=cfg.server.durability)
        self.ingest = IngestService(self.db, self.raw, cfg, on_event=self.bus.publish)
        self.registry = ClientRegistry(self.db, paths.clients_dir)
        self._lock = threading.Lock()
        self.db.write(blockstore.seed_initial)
        self.db.write(tagstore.seed_tags)
        self.api_url = f"http://127.0.0.1:{cfg.server.port}"
        self.embedder, self.embedder_note = load_embedder(cfg.models.embedder, paths.models_dir)
        self.embed = EmbedPipeline(self.db, self.embedder)
        self.runtime = (CoreClient(cfg.core.url) if (cfg.core.enabled and not cfg.core.ollama_url)
                        else LocalRuntime(cfg.core.ollama_url))
        self.observer = ObserverService(self)
        from memfab.sleep.engine import SleepEngine
        self.sleep = SleepEngine(self)
        from memfab.sched.egress import EgressGuard
        self.egress = EgressGuard(self.db, paths.logs_dir / "egress.log")
        self.retriever = Retriever(self)
        self.retriever.reranker = load_reranker(cfg.models.reranker, paths.models_dir)
        self.memops = MemOps(self)
        self.scheduler = Scheduler(self)
        self.ingest.on_observer_check = lambda conn, info: obs_triggers.check(conn, self.cfg, info["stream_id"],
                                                                              info["trigger"])
        self.tap = None
        self.first_run_tokens: dict[str, str] = {}
        if not self.db.query("SELECT 1 FROM api_client LIMIT 1"):
            self.first_run_tokens = self.registry.issue_defaults()
            self._write_worker_token()
        from memfab.buddy.vault import Vault
        self.vault = Vault(self)
        self._load_overrides()
        from memfab.buddy.service import BuddyService
        self.buddy = BuddyService(self)
        if cfg.buddy.auto_unlock and self.vault.key_file.exists():
            try:
                self.vault.unlock()
            except ApiError:
                pass                                  # stays locked; /health says so and buddy calls return 423
        self.recovery = self.ingest.recover()
        self.spool_drained = self.drain_spool()

    # ------------------------------------------------------------------ lifecycle
    def _write_worker_token(self) -> None:
        tok = self.first_run_tokens.get("worker")
        if tok:
            (self.paths.keys_dir).mkdir(parents=True, exist_ok=True)
            p = self.paths.keys_dir / "worker.token"
            p.write_text(tok, encoding="utf-8")
            auth.restrict_file_to_user(p)

    def close(self) -> None:
        try:
            self.scheduler.stop()
            self.vault.lock()
            for ev in self.ingest.assembler.flush_all():
                pass
            self.db.close()
        finally:
            self.raw.close()

    def raw_text(self, event_id: str) -> str | None:
        """Raw (redacted) content of an event, for verbatim checks beyond the filtered text."""
        if self.vault_mode:
            r = self.db.query_one("SELECT content FROM raw_event WHERE event_id=?", (event_id,))
            return r["content"] if r else None
        row = self.db.query_one("SELECT e.raw_offset, e.raw_length, e.blob_ref, s.raw_path FROM event_index e "
                                "JOIN stream s USING(stream_id) WHERE e.event_id=?", (event_id,))
        if row is None:
            return None
        if row["blob_ref"]:
            return self.raw.get_blob(row["blob_ref"])
        if row["raw_path"] and row["raw_offset"] is not None:
            rec = self.raw.read_at(row["raw_path"], row["raw_offset"], row["raw_length"])
            return rec["content"] if rec else None
        return None

    # ------------------------------------------------------------------ worker-facing (internal API)
    def next_job(self, gears: list[int]) -> dict:
        st = self.scheduler.state
        if st["pause"]:
            return {"job": None, "pause": True, "gears": []}
        usable = [g for g in gears if g in st["gears"]]
        if 2 in usable and not self.scheduler.gear2_recheck():
            usable.remove(2)
        cloud_kinds = list(self.cfg.cloud.allowed_job_kinds) + (["upgrade"] if self.cfg.cloud.upgrade_on_cloud else [])
        vs = self.vault.stack
        for tgt, cloud in ((self, cloud_kinds), (vs, [])):          # the buddy's queue never reaches Gear 3
            if tgt is None or not usable:
                continue
            got = self._next_job_in(tgt, usable, cloud, st)
            if got is not None:
                return got
        return {"job": None, "pause": False, "gears": st["gears"]}

    def _next_job_in(self, tgt, usable: list[int], cloud_kinds: list[str], st: dict) -> dict | None:
        job = tgt.db.write(lambda c: jobstore.lease_next(c, usable, "worker", cloud_kinds=cloud_kinds))
        if job is None:
            return None
        ok = [g for g in usable if job["min_gear"] <= g <= job["max_gear"]
              and (g != 3 or jobstore.gear3_eligible(job, cloud_kinds))]
        if job["kind"] == "observe":
            backlog = tgt.db.query_one("SELECT COALESCE(SUM(unobserved_tokens),0) t FROM stream WHERE status='open'")["t"]
            big = backlog > self.cfg.gear2.backlog_tokens_for_observe
            gear = 2 if (2 in ok and big and job["min_gear"] <= 2) else min(ok)
        else:
            gear = max(ok)
        work = tgt.sleep.prepare(job, gear) if job["kind"].startswith("sleep_") else tgt.observer.prepare(job, gear)
        self.scheduler.note_job_gear(job["job_id"], job["kind"], gear)
        return {"job": {"job_id": job["job_id"], "kind": job["kind"], "priority": job["priority"]}, "work": work,
                "pause": False}

    def _for_job(self, job_id: str):
        """Which store holds a job: the main queue, or the buddy's queue inside the vault."""
        if self.db.query_one("SELECT 1 FROM job WHERE job_id=?", (job_id,)) is not None:
            return self
        vs = self.vault.stack
        if vs is not None and vs.db.query_one("SELECT 1 FROM job WHERE job_id=?", (job_id,)) is not None:
            return vs
        return self

    def apply_observation(self, body: dict) -> dict:
        jid, gear = body.get("job_id"), int(body.get("gear") or 1)
        tgt = self._for_job(jid)
        try:
            row = tgt.db.query_one("SELECT kind FROM job WHERE job_id=?", (jid,))
            engine = tgt.sleep if (row and row["kind"].startswith("sleep_")) else tgt.observer
            summary = engine.apply(jid, gear, body.get("output") or {}, body.get("extractor") or "observer:unknown")
            return {"ok": True, "summary": summary}
        except obs_schema.SchemaError as e:
            st = tgt.observer.fail(jid, f"schema: {e}", gear=gear, kind="incomplete" if str(e).startswith("incomplete") else "schema")
            return {"ok": False, "error": f"schema: {str(e)[:300]}", "status": st["status"]}

    def job_fail(self, job_id: str, body: dict) -> dict:
        tgt = self._for_job(job_id)
        res = tgt.observer.fail(job_id, body.get("error") or "", gear=int(body.get("gear") or 1),
                                kind=body.get("kind") or "error")
        if (body.get("kind") or "error") in ("error", "schema", "timeout", "incomplete"):
            row = tgt.db.query_one("SELECT kind FROM job WHERE job_id=?", (job_id,))
            if row and row["kind"].startswith("sleep_"):
                tgt.sleep.note_error(job_id)
        return res

    def egress_check(self, body: dict) -> dict:
        """Worker -> API: approve (or deny) a Gear-3 payload. Denials are logged and returned, never raised."""
        from memfab.sched.egress import EgressDenied

        try:
            res = self.egress.check(job_id=body.get("job_id") or "", kind=body.get("kind") or "?",
                                    messages=body.get("messages") or [])
            return {"ok": True, **res}
        except EgressDenied as e:
            self.metrics.incr("egress_denied")
            return {"ok": False, "reason": e.reason}

    def gear2_unavailable(self, body: dict) -> dict:
        self.scheduler.block_gear2(float(body.get("seconds") or 1800), body.get("reason") or "")
        return {"ok": True}

    def stop_signal(self, gear: int) -> dict:
        st = self.scheduler.state
        stop = bool(st["pause"]) or (gear == 2 and 2 not in st["gears"])
        return {"stop": stop}

    def job_heartbeat(self, job_id: str) -> dict:
        return {"ok": self._for_job(job_id).db.write(lambda c: jobstore.heartbeat(c, job_id, "worker"))}

    # ------------------------------------------------------------------ auth
    def authenticate(self, token: str) -> Client | None:
        return self.registry.authenticate(token)

    # ------------------------------------------------------------------ streams & events (thin)
    def _for_ns(self, ns: str, client=None):
        """The service that stores a namespace: the vault stack for `buddy` (423 when locked), else this one. The caller's scope is
        checked first so a client with no right to the namespace is told 403, never "locked"."""
        if auth.privacy_for_namespace(ns or "") == "private":
            if client is not None and not (client.can_write(ns) or client.can_read(ns)):
                raise scope_denied(f"client {client.client_id!r} may not use namespace {ns!r}", namespace=ns)
            return self.vault.require()
        return self

    def _for_stream(self, stream_id: str, client=None):
        if str(stream_id or "").startswith("sb_"):
            if client is not None and not (client.can_write("buddy") or client.can_read("buddy")):
                raise scope_denied(f"client {client.client_id!r} may not use buddy streams", namespace="buddy")
            return self.vault.require()
        return self

    def open_stream(self, client, req):
        return self._for_ns(req.get("namespace") or "", client).ingest.open_stream(client, req)

    def close_stream(self, client, stream_id, status="closed"):
        return self._for_stream(stream_id, client).ingest.close_stream(client, stream_id, status)

    def get_stream(self, client, stream_id):
        return self._for_stream(stream_id, client).ingest.get_stream(client, stream_id)

    def log_events(self, client, body):
        events = body["events"] if isinstance(body, dict) and "events" in body else None
        if events is None:
            ev = body if isinstance(body, dict) else {}
            target = (self._for_stream(ev["stream_id"], client) if ev.get("stream_id")
                      else self._for_ns((ev.get("stream") or {}).get("namespace") or "", client))
            return target.ingest.ingest(client, body)
        if not isinstance(events, list) or not events:
            return self.ingest.ingest(client, body)               # let the ingest service produce the validation error
        groups: dict[bool, list[tuple[int, dict]]] = {False: [], True: []}
        for i, ev in enumerate(events):
            ev = ev if isinstance(ev, dict) else {}
            to_vault = (str(ev.get("stream_id") or "").startswith("sb_")
                        or (not ev.get("stream_id") and auth.privacy_for_namespace((ev.get("stream") or {}).get("namespace") or "") == "private"))
            groups[to_vault].append((i, ev))
        out: list = [None] * len(events)
        for to_vault, items in groups.items():
            if not items:
                continue
            if to_vault:
                for _, ev in items:
                    ns = (ev.get("stream") or {}).get("namespace") or "buddy"
                    if not client.can_write(ns):
                        raise scope_denied(f"client {client.client_id!r} may not write namespace {ns!r}", namespace=ns)
            target = self.vault.require() if to_vault else self
            res = target.ingest.ingest(client, {"events": [e for _, e in items]})
            for (i, _), r in zip(items, res["results"]):
                out[i] = r
        return {"results": out}

    # ------------------------------------------------------------------ tasks
    def create_task(self, client: Client, body: dict) -> dict:
        ns = body.get("namespace") or ""
        if not auth.valid_namespace(ns):
            raise invalid(f"invalid namespace {ns!r}")
        if not client.can_write(ns):
            raise scope_denied(f"client {client.client_id!r} may not write namespace {ns!r}", namespace=ns)
        if not body.get("title"):
            raise invalid("title is required")
        project = body.get("project_id") or (ns.split("/", 1)[1] if ns.startswith("dev/") else None)

        def _w(conn):
            tid = taskled.create_task(conn, task_id=body.get("task_id"), namespace=ns, title=body["title"],
                                      intent=body.get("intent"), plan=[p["title"] if isinstance(p, dict) else str(p)
                                                                      for p in body.get("plan") or []],
                                      project_id=project, owner_module=body.get("owner_module") or client.client_id)
            return tid

        tid = self.db.write(_w)
        self.bus.publish({"type": "task_updated", "task_id": tid, "namespace": ns})
        return self.get_task(client, tid)

    def _task_row(self, client: Client, task_id: str, *, write=False):
        row = self.db.query_one("SELECT namespace FROM task WHERE task_id=?", (task_id,))
        if row is None:
            raise not_found("task", task_id=task_id)
        ok = client.can_write(row["namespace"]) if write else client.can_read(row["namespace"])
        if not ok:
            raise scope_denied("task namespace not accessible", namespace=row["namespace"])
        return row

    def _task_ns(self, task_id: str) -> str | None:
        r = self.db.query_one("SELECT namespace FROM task WHERE task_id=?", (task_id,))
        return r["namespace"] if r else None

    def get_task(self, client: Client, task_id: str) -> dict:
        self._task_row(client, task_id)
        return taskled.get_task(self.db.read(), task_id)

    def list_tasks(self, client: Client, namespace: str | None = None, status: str | None = None) -> list[dict]:
        rows = taskled.list_tasks(self.db.read(), status=status, limit=500)
        return [r for r in rows if client.can_read(r["namespace"]) and (not namespace or r["namespace"] == namespace)]

    def patch_task(self, client: Client, task_id: str, body: dict) -> dict:
        self._task_row(client, task_id, write=True)
        ops = body.get("ops") or []
        if not isinstance(ops, list) or not ops:
            raise invalid("ops must be a non-empty list")
        tier = "S0" if (body.get("origin") == "user" and client.user_facing) else "S2"
        self.db.write(lambda c: taskled.apply_ops(c, task_id, ops, actor=client.client_id, trust=tier))
        self.bus.publish({"type": "task_updated", "task_id": task_id, "namespace": self._task_ns(task_id)})
        return taskled.get_task(self.db.read(), task_id)

    def checkpoint(self, client: Client, task_id: str, body: dict) -> dict:
        self._task_row(client, task_id, write=True)
        stream_id = body.get("stream_id")

        def _w(conn):
            snap = taskled.get_task(conn, task_id)
            payload = {"note": body.get("note"), "plan": snap["plan"], "current_step": snap["current_step"],
                       "open_items": [i for i in snap["items"] if i["status"] == "open"],
                       "open_errors": snap["open_errors"], "files": snap["files"][:20],
                       "git_head": next((f["git_head"] for f in snap["files"] if f.get("git_head")), None)}
            taskled._log(conn, task_id, "checkpoint", payload, client.client_id, "S1", None, None)
            if body.get("next_step"):
                taskled.apply_op(conn, task_id, {"op": "add_next_step", "text": body["next_step"]},
                                 actor=client.client_id, trust="S2")
            if self.ingest.on_observer_check and stream_id:
                self.ingest.on_observer_check(conn, {"stream_id": stream_id, "trigger": "checkpoint"})
            return True

        self.db.write(_w)
        packet = ctx.resume_task(self.db.read(), task_id, stream_id=stream_id,
                                 budget=self.cfg.retrieval.budget_local_agent,
                                 margin=self.cfg.retrieval.token_safety_margin)
        return {"packet": packet["packet_text"], "info": packet["info"]}

    def handoff(self, client: Client, task_id: str, body: dict) -> dict:
        self._task_row(client, task_id)
        to = body.get("to_module")
        if not to:
            raise invalid("to_module is required")
        packet = ctx.resume_task(self.db.read(), task_id, stream_id=None, budget=3000,
                                 margin=self.cfg.retrieval.token_safety_margin)
        hid = self.db.write(lambda c: taskled.create_handoff(c, task_id, body.get("from_module") or client.client_id,
                                                              to, body.get("note"), packet["packet_text"]))
        return {"handoff_id": hid, "packet": packet["packet_text"]}

    def get_handoff(self, client: Client, handoff_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,))
        if row is None:
            raise not_found("handoff", handoff_id=handoff_id)
        self._task_row(client, row["task_id"])
        self.db.write(lambda c: c.execute("UPDATE handoff SET accepted_at=COALESCE(accepted_at, ?) WHERE handoff_id=?",
                                          (timeutil.now_iso(), handoff_id)))
        return dict(row)

    # ------------------------------------------------------------------ routines
    def create_routine(self, client: Client, body: dict) -> dict:
        rid = body.get("routine_id") or ""
        ns = routled.routine_namespace(rid)
        if not client.can_write(ns):
            raise scope_denied("routine namespace not writable", namespace=ns)
        instr = body.get("global_instructions")
        if instr is not None and not client.user_facing:
            raise scope_denied("global instructions are owner-authored (S0); this client is not user facing")
        r = self.db.write(lambda c: routled.create_routine(c, rid, body.get("title") or rid, body.get("schedule"), instr))
        return r

    def get_routine(self, client: Client, routine_id: str) -> dict:
        r = routled.get_routine(self.db.read(), routine_id)
        if r is None:
            raise not_found("routine", routine_id=routine_id)
        if not client.can_read(r["namespace"]):
            raise scope_denied("routine not readable", namespace=r["namespace"])
        return r

    def start_run(self, client: Client, routine_id: str, body: dict) -> dict:
        ns = routled.routine_namespace(routine_id)
        if not client.can_write(ns):
            raise scope_denied("routine namespace not writable", namespace=ns)
        if routled.get_routine(self.db.read(), routine_id) is None:
            self.db.write(lambda c: routled.create_routine(c, routine_id, routine_id, None, None))
        s = self.ingest.open_stream(client, {"namespace": ns, "kind": "routine_run", "routine_id": routine_id,
                                             "title": f"{routine_id} run"})
        extra = self.retriever.routine_items(routine_id, client.narrow(None))
        pk = ctx.routine_start(self.db.read(), routine_id, budget=body.get("budget") or self.cfg.retrieval.budget_default,
                               margin=self.cfg.retrieval.token_safety_margin, extra=extra)
        return {"stream_id": s["stream_id"], "packet": pk["packet_text"], "context": pk["packet_text"]}

    def finish_run(self, client: Client, routine_id: str, stream_id: str, body: dict) -> dict:
        ns = routled.routine_namespace(routine_id)
        if not client.can_write(ns):
            raise scope_denied("routine namespace not writable", namespace=ns)
        if body.get("summary"):
            self.db.write(lambda c: c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)",
                                              (f"gist:{stream_id}:run", str(body["summary"])[:300])))
        self.db.write(lambda c: routled.finish_run(c, routine_id, stream_id, body.get("status") or "ok",
                                                   body.get("cursor") or {}, body.get("carry_over") or []))
        self.ingest.close_stream(client, stream_id, "closed")
        self.bus.publish({"type": "routine_finished", "routine_id": routine_id, "namespace": ns})
        return {"ok": True}

    # ------------------------------------------------------------------ context & recall
    def context(self, client: Client, body: dict) -> dict:
        t0 = timeutil.now()
        intent = body.get("intent")
        r = self.cfg.retrieval
        margin = r.token_safety_margin
        conn = self.db.read()
        if intent == "resume_task":
            tid = body.get("task_id")
            if not tid:
                raise invalid("task_id is required for resume_task")
            self._task_row(client, tid)
            task = taskled.get_task(conn, tid)
            extra = self.retriever.task_items(task, client.narrow(None), client_id=client.client_id)
            out = ctx.resume_task(conn, tid, stream_id=body.get("stream_id"),
                                  budget=body.get("budget") or r.budget_local_agent, margin=margin, extra=extra)
        elif intent == "routine_start":
            rid = body.get("routine_id")
            if not rid:
                raise invalid("routine_id is required for routine_start")
            self.get_routine(client, rid)
            extra = self.retriever.routine_items(rid, client.narrow(None))
            out = ctx.routine_start(conn, rid, budget=body.get("budget") or r.budget_default, margin=margin, extra=extra)
        elif intent == "master_brief":
            extra = self.retriever.master_items(client.narrow(None))
            out = ctx.master_brief(conn, client.can_read, budget=body.get("budget") or r.budget_master_brief,
                                   margin=margin, extra=extra)
        else:
            raise invalid(f"unknown intent {intent!r}")
        ms = (timeutil.now() - t0).total_seconds() * 1000
        self.metrics.record("context", ms)
        return {"packet_text": out["packet_text"], "sections": out["sections"], "items": out.get("items", []),
                "timing_ms": {"total": round(ms, 1)}, "info": out["info"]}

    def recall(self, client: Client, body: dict) -> dict:
        t0 = timeutil.now()
        q = body.get("query") or ""
        if not q.strip():
            raise invalid("query is required")
        scopes = client.narrow(body.get("scopes"))
        if body.get("scopes") and not scopes:
            raise scope_denied("none of the requested scopes may be read by this client", namespace=str(body["scopes"][0]))
        vault_scopes = [s for s in scopes if s == "buddy" or s.startswith("buddy/")]
        main_scopes = [s for s in scopes if s not in vault_scopes]
        if vault_scopes and self.vault.stack is None and not body.get("scopes"):
            vault_scopes = []                               # default scopes only: a locked vault is silently skipped, not an error
            if not main_scopes:
                return {"packet_text": "", "items": [], "candidates": 0, "info": {"vault": "locked"},
                        "understanding": {}, "timing_ms": {}}
        kw = dict(query=q, intent="recall", budget=body.get("budget"), types=body.get("types"),
                  subtypes=body.get("subtypes"), time_range=body.get("time_range"),
                  include_cold=bool(body.get("include_cold")), historical=body.get("historical"), client_id=client.client_id)
        if vault_scopes:
            vs = self.vault.require()                       # 423 when locked: the caller asked for buddy memory explicitly
            vres = vs.retriever.search(scopes=vault_scopes, buddy=True, **kw)
            if not main_scopes:
                out = vres
            else:
                mres = self.retriever.search(scopes=main_scopes, buddy=True, **kw)
                out = self._merge_recall(vres, mres, body.get("budget"))
        else:
            out = self.retriever.search(scopes=scopes, **kw)
        out["items"] = [i for i in out["items"] if client.can_read(i["namespace"])]  # defence in depth
        ms = (timeutil.now() - t0).total_seconds() * 1000
        self.metrics.record("recall", ms)
        out["timing_ms"]["total"] = round(ms, 1)
        return out

    @staticmethod
    def _merge_recall(a: dict, b: dict, budget: int | None) -> dict:
        """Two stores answered the same question: interleave by score; the packet is rebuilt from the merged items."""
        from memfab import tokens
        items = sorted(a["items"] + b["items"], key=lambda i: -i["score"])
        cap, used, kept = budget or 1500, 0, []
        for it in items:
            line = f"- {it['text']}"
            cost = tokens.count(line) + 1
            if used + cost > cap:
                break
            kept.append(it)
            used += cost
        return {"packet_text": "[PERSONAL]\n" + "\n".join(f"- {i['text']} (m:{i['mem_id'][-4:]})" for i in kept),
                "items": kept, "candidates": a.get("candidates", 0) + b.get("candidates", 0), "info": {"merged": True},
                "understanding": a.get("understanding") or b.get("understanding"),
                "timing_ms": {k: round(a["timing_ms"].get(k, 0) + b["timing_ms"].get(k, 0), 1) for k in a["timing_ms"]}}

    def raw_recall(self, client: Client, body: dict) -> dict:
        """Phase 1 behaviour (events only), kept for diagnostics and as a fallback."""
        scopes = client.narrow(body.get("scopes"))
        return rc.recall_v0(self.db.read(), body.get("query") or "", scopes, body.get("budget") or self.cfg.retrieval.budget_default,
                            self.cfg.retrieval.token_safety_margin)

    def expand(self, client: Client, ident: str, depth: str = "item") -> dict:
        if depth not in ("item", "versions", "raw"):
            raise invalid("depth must be item|versions|raw")
        if not ident.startswith(("ev:", "ev_")):
            home = self._for_mem(ident)
            if home is not self:
                return home.expand(client, ident, depth)
            mems = [r for r in M.resolve_id(self.db.read(), ident) if client.can_read(r["namespace"])]
            evs = []
            if not ident.startswith(("mem_", "m:")):
                try:
                    evs = [rc.resolve_event(self.db.read(), ident, client.can_read)]
                except ApiError:
                    evs = []
            if mems and evs:
                raise ApiError("ambiguous_id", "short id matches a memory item and an event", 409,
                               {"candidates": [mems[0]["mem_id"], evs[0]["event_id"]]})
            if mems:
                return self._expand_memory(client, ident, mems, depth)
            if ident.startswith(("mem_", "m:")):
                raise not_found("memory item", id=ident)
            if evs:
                return self._expand_event(evs[0], depth)
            raise not_found("memory item or event", id=ident)
        return self._expand_event(rc.resolve_event(self.db.read(), ident, client.can_read), depth)

    def _expand_memory(self, client, ident, rows, depth) -> dict:
        if len(rows) > 1:
            raise ApiError("ambiguous_id", "short id matches several items", 409,
                           {"candidates": [r["mem_id"] for r in rows[:5]]})
        row = rows[0]
        out = self.memops.get(client, row["mem_id"])
        if depth == "versions":
            out["versions"] = [{"mem_id": r["mem_id"], "text": r["text"], "status": r["status"], "trust": r["trust"],
                                "recorded_at": r["recorded_at"], "valid_from": r["valid_from"], "valid_to": r["valid_to"],
                                "superseded_by": r["superseded_by"]} for r in M.chain(self.db.read(), row["mem_id"])
                               if client.can_read(r["namespace"])]
        elif depth == "raw":
            ev = self.db.query("SELECT e.event_id, e.seq, e.ts, e.role, e.trust, e.filtered_text, s.namespace FROM provenance p "
                               "JOIN event_index e ON e.event_id=p.event_id JOIN stream s USING(stream_id) WHERE p.mem_id=? "
                               "ORDER BY e.ts", (row["mem_id"],))
            out["evidence"] = [{"event_id": e["event_id"], "ts": e["ts"], "role": e["role"], "trust": e["trust"],
                                "text": self.raw_text(e["event_id"]) or e["filtered_text"]}
                               for e in ev if client.can_read(e["namespace"])]
        return out

    def _expand_event(self, row, depth) -> dict:
        out = {"event_id": row["event_id"], "stream_id": row["stream_id"], "namespace": row["namespace"],
               "seq": row["seq"], "ts": row["ts"], "role": row["role"], "kind": row["kind"], "trust": row["trust"],
               "text": row["filtered_text"]}
        if depth == "raw":
            rec = self.raw.read_at(row["raw_path"], row["raw_offset"], row["raw_length"]) if row["raw_path"] else None
            content = rec["content"] if rec else row["filtered_text"]
            if row["blob_ref"]:
                content = self.raw.get_blob(row["blob_ref"]) or content
            out["raw"] = {"content": content, "meta": (rec or {}).get("meta")}
        return out

    # ------------------------------------------------------------------ UI data (owner session, all scopes)
    def ui_search(self, *, q="", namespace="", type="", subtype="", status="", tier="", trust="", limit=50) -> dict:
        conn = self.db.read()
        default_status = status in ("", "active", "tentative")
        if q.strip() and default_status and not tier:
            res = self.retriever.search(query=q, scopes=[namespace + "/*" if namespace and not namespace.endswith("*") else (namespace or "*")],
                                        intent="ui", budget=4000, types=[type] if type else None,
                                        subtypes=[subtype] if subtype else None, include_cold=True, historical=False,
                                        client_id="ui", rerank=False, log_access=False)
            ids_ = [i["mem_id"] for i in res["items"] if not i["mem_id"].startswith("ev:")]
            scores = {i["mem_id"]: (i["score"], i["channels"]) for i in res["items"]}
            rows = [M.get(conn, i) for i in ids_]
            out = []
            for r in rows:
                if r is None or (status and r["status"] != status) or (trust and r["trust"] != trust):
                    continue
                d = M.item_dict(r)
                d["score"], d["channels"] = scores[r["mem_id"]]
                out.append(d)
            raw = [i for i in res["items"] if i["mem_id"].startswith("ev:")]
            return {"items": out[:limit], "raw": raw, "understanding": res["understanding"], "timing_ms": res["timing_ms"]}
        where, params = [], []
        for col, v in (("type", type), ("subtype", subtype), ("status", status), ("tier", tier), ("trust", trust)):
            if v:
                where.append(f"m.{col}=?")
                params.append(v)
        if namespace:
            where.append("(m.namespace=? OR m.namespace LIKE ?)")
            params += [namespace.rstrip("*").rstrip("/"), namespace.rstrip("*").rstrip("/") + "/%"]
        if q.strip():
            toks = [t for t in __import__("re").findall(r"\w+", q.lower()) if len(t) > 1]
            if toks:
                where.append("m.mem_id IN (SELECT mem_id FROM memory_fts WHERE memory_fts MATCH ?)")
                params.append(" OR ".join(f'"{t}"' for t in toks[:12]))
        sql = "SELECT m.* FROM memory m" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY m.recorded_at DESC LIMIT ?"
        return {"items": [M.item_dict(r) for r in conn.execute(sql, (*params, limit)).fetchall()], "raw": []}

    def ui_timeline(self, *, namespace="", days=30) -> dict:
        from datetime import timedelta
        since = timeutil.iso(timeutil.now() - timedelta(days=days))
        conn = self.db.read()
        params: list = [since]
        ns = ""
        if namespace:
            ns = " AND (namespace=? OR namespace LIKE ?)"
            params += [namespace.rstrip("*").rstrip("/"), namespace.rstrip("*").rstrip("/") + "/%"]
        items = conn.execute(f"SELECT * FROM memory WHERE recorded_at>=? AND status NOT IN ('erased','tombstoned'){ns} "
                             "ORDER BY recorded_at DESC LIMIT 500", params).fetchall()
        days_map: dict[str, list] = {}
        for r in items:
            days_map.setdefault(r["recorded_at"][:10], []).append(M.item_dict(r))
        streams = conn.execute(f"SELECT stream_id, namespace, kind, title, status, opened_at, closed_at, last_seq FROM stream "
                               f"WHERE opened_at>=?{ns} ORDER BY opened_at DESC LIMIT 100", params).fetchall()
        gists = {r["k"].split(":")[1]: r["v"] for r in conn.execute("SELECT k, v FROM kv WHERE k LIKE 'gist:%'")}
        return {"days": [{"date": d, "items": v} for d, v in days_map.items()],
                "streams": [{**dict(s), "gist": gists.get(s["stream_id"])} for s in streams]}

    # ------------------------------------------------------------------ explicit memory operations
    def _load_overrides(self) -> None:
        """Owner choices made in the UI (bridge toggles) survive restarts."""
        row = self.db.query_one("SELECT v FROM kv WHERE k='bridge_overrides'")
        if row:
            d = json.loads(row["v"])
            self.cfg.bridge.per_module_overrides = dict(d.get("modules", {}))
            if "kinds" in d:
                self.cfg.bridge.source_kinds = list(d["kinds"])

    def _for_mem(self, ident: str):
        """The store that holds a memory item: this one, or the vault when the id is only found there."""
        if M.resolve_id(self.db.read(), ident):
            return self
        vs = self.vault.stack
        if vs is not None and M.resolve_id(vs.db.read(), ident):
            return vs
        return self

    def remember(self, client: Client, body: dict) -> dict:
        tgt = self._for_ns(body.get("namespace") or "", client)
        if tgt is self:
            return self.memops.remember(client, body)
        share = bool(body.get("share_to_life"))
        if share:
            # Check life write/share permission BEFORE writing to the vault so a 403 never leaves a partial commit.
            user_origin = body.get("origin") == "user" and client.user_facing
            if not (client.can_write("life") or (client.can_share("life") and user_origin)):
                raise scope_denied("this client may not write to 'life'", namespace="life")
        out = tgt.memops.remember(client, {**body, "share_to_life": False})
        if share:                                   # a buddy item the owner chose to share: an S0 copy in `life`, linked via bridged_from
            life = self.memops.remember(client, {**body, "namespace": "life", "share_to_life": False},
                                        bridged_from=out["mem_id"])
            out["life_copy"] = life["mem_id"]
        return out

    def erase(self, client: Client, ident: str, cascade: bool = True) -> dict:
        """The only true deletion (plan 22.5). Owner / admin only; works on both stores.

        Cross-store cascade policy for buddy <-> life bridged items:
        - Erasing the private original in `vault` cascades FORWARD to erase its shared `life` copy in `main`
          (and anything derived from it there).
        - Erasing a shared `life` copy in `main` does NOT erase the private original in `vault`: revoking
          sharing from the wider store must not silently destroy the user's private companion memory.
        """
        if not (client.user_facing and client.can_admin):
            raise scope_denied("erase is for the owner (UI/admin) only")
        from memfab import erase as erasemod
        home = self._for_mem(ident)
        vs = self.vault.stack
        if home is self:
            other, follow_up = vs, False
        else:
            other, follow_up = self, False  # vault original -> main copies via bridged_from IN frontier (forward)
        res = erasemod.erase_in_store(home, ident, cascade=cascade, who=client.client_id,
                                      other_store=other, follow_upstream_across=follow_up)
        self.buddy.invalidate()
        self.bus.publish({"type": "memory_erased", "count": len(res["erased"])})
        return res

    def correct(self, client: Client, ident: str, body: dict) -> dict:
        return self._for_mem(ident).memops.correct(client, ident, body)

    def pin(self, client: Client, ident: str, pinned: bool) -> dict:
        return self._for_mem(ident).memops.pin(client, ident, pinned)

    def suppress(self, client: Client, ident: str, suppressed: bool) -> dict:
        return self._for_mem(ident).memops.suppress(client, ident, suppressed)

    def closure(self, client: Client, ident: str, status: str) -> dict:
        return self._for_mem(ident).memops.closure(client, ident, status)

    def feedback(self, client: Client, body: dict) -> dict:
        vs = self.vault.stack
        used, men = list(body.get("used") or []), list(body.get("mentioned") or [])
        if vs is None:
            return self.memops.feedback(client, body)
        parts = {"main": {"used": [], "mentioned": []}, "vault": {"used": [], "mentioned": []}}
        for key, ids_ in (("used", used), ("mentioned", men)):
            for i in ids_:
                parts["main" if self._for_mem(i) is self else "vault"][key].append(i)
        res = {"ok": True, "used": 0, "mentioned": 0, "intent": body.get("intent") or "recall"}
        for name, tgt in (("main", self), ("vault", vs)):
            if parts[name]["used"] or parts[name]["mentioned"]:
                r = tgt.memops.feedback(client, {**body, **parts[name]})
                res["used"] += r["used"]
                res["mentioned"] += r["mentioned"]
        self.buddy.note_mentions(body.get("session_id"), men)
        return res

    # ------------------------------------------------------------------ blocks
    def _can_read_block(self, client: Client, scope: str) -> bool:
        if client.can_admin or scope == "global":
            return True
        if scope.startswith("preamble:"):
            sid = scope.split(":", 1)[1]
            row = self.db.query_one("SELECT namespace FROM stream WHERE stream_id=?", (sid,))
            return bool(row and client.can_read(row["namespace"]))
        return client.can_read(scope)

    def get_blocks(self, client: Client, scope: str | None = None) -> list[dict]:
        q, p = "SELECT block_id, scope, label, text, char_limit, locked, version, updated_by, updated_at FROM block", ()
        if scope:
            q += " WHERE scope=?"
            p = (scope,)
        out = [dict(r) for r in self.db.query(q, p) if self._can_read_block(client, r["scope"])]
        vs = self.vault.stack
        if vs is not None and (client.can_admin or client.can_read("buddy")):
            vq, vp = "SELECT block_id, scope, label, text, char_limit, locked, version, updated_by, updated_at FROM block", ()
            if scope:
                vq += " WHERE scope=?"
                vp = (scope,)
            seen = {(b["scope"], b["label"]) for b in out}
            for r in vs.db.query(vq, vp):
                if (r["scope"], r["label"]) not in seen and self._can_read_block(client, r["scope"]):
                    out.append(dict(r))
        return out

    def put_block(self, client: Client, block_id: str, text: str) -> dict:
        vs = self.vault.stack
        target, row = self, None
        if vs is not None:
            vrow = vs.db.query_one("SELECT * FROM block WHERE block_id=?", (block_id,))
            if vrow is not None:
                target, row = vs, vrow
        if row is None:
            row = self.db.query_one("SELECT * FROM block WHERE block_id=?", (block_id,))
        if row is None:
            raise not_found("block", block_id=block_id)
        if row["locked"] and not (client.user_facing and client.can_admin):
            raise scope_denied("block is locked: only the owner (UI) may change it")
        if not client.can_admin and not client.can_write(row["scope"]):
            raise scope_denied(f"write on block scope {row['scope']!r} denied")
        return target.db.write(lambda c: blockstore.upsert(c, row["scope"], row["label"], text,
                                                           char_limit=row["char_limit"], locked=bool(row["locked"]),
                                                           updated_by=client.client_id))

    # ------------------------------------------------------------------ views, stats, health, backup
    def render_views(self) -> list[str]:
        return [str(p) for p in render.render_all(self.db.read(), self.paths.views_dir)]

    def health(self) -> dict:
        backlog = self.db.query_one("SELECT COALESCE(SUM(unobserved_tokens),0) t FROM stream WHERE status='open'")["t"]
        st = self.scheduler.state
        return {"ok": True, "version": __version__, "vault": self.vault.state(), "worker": st["worker"],
                "backlog_tokens": backlog, "gear_available": [0] + st["gears"], "mode": self.paths.mode,
                "embedder": self.embedder.model_id, "embed_pending": self.embed.pending_count(),
                "jobs": jobstore.counts(self.db.read()), "core": st["core"], "gear2": st["gear2"]}

    def stats(self) -> dict:
        q = self.db.query_one
        counts = {t: q(f"SELECT COUNT(*) c FROM {t}")["c"] for t in
                  ("stream", "event_index", "memory", "task", "artifact", "command_run", "open_error", "routine",
                   "job", "review_item")}
        return {"counts": counts, "writer_queue": self.db.pending_writes, "started_at": self.started_at,
                "metrics": self.metrics.summary(), "health": self.health()}

    def backup(self) -> Path:
        d = self.paths.backups_dir / "daily"
        dest = d / f"memory-{timeutil.now().strftime('%Y%m%d')}.db"
        self.db.backup_to(dest)
        files = sorted(d.glob("memory-2*.db"))
        for old in files[:-7]:
            old.unlink(missing_ok=True)
        if self.vault is not None:
            self.vault.backup()
        return dest

    def close_idle_streams(self, hours: int = 24) -> int:
        from datetime import timedelta
        cutoff = timeutil.iso(timeutil.now() - timedelta(hours=hours))

        def _w(conn):
            rows = conn.execute(
                "SELECT s.stream_id FROM stream s WHERE s.status='open' AND COALESCE((SELECT MAX(ts) FROM event_index "
                "WHERE stream_id=s.stream_id), s.opened_at) < ?", (cutoff,)).fetchall()
            for r in rows:
                conn.execute("UPDATE stream SET status='abandoned', closed_at=? WHERE stream_id=?",
                             (timeutil.now_iso(), r["stream_id"]))
            return len(rows)

        return self.db.write(_w)

    # ------------------------------------------------------------------ spool (plan 10.3)
    def drain_spool(self) -> int:
        n = 0
        for f in sorted(self.paths.spool_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
            client = self._client_by_name(f.name)
            if client is None:
                continue
            ok = True
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    body = json.loads(line)
                    self.log_events(client, body)        # routes buddy/vault lines to the vault, enforces scopes
                    n += 1
                except ApiError as e:
                    if e.status in (404, 403, 409, 400):  # permanent: drop the line, keep going
                        continue
                    ok = False
                    break
                except (ValueError, KeyError):
                    continue
            if ok:
                f.unlink(missing_ok=True)
        return n

    def _client_by_name(self, filename: str) -> Client | None:
        stem = filename[:-len(".jsonl")]
        parts = stem.rsplit("-", 2)  # <client>-<pid>-<ulid>
        cid = parts[0] if len(parts) == 3 else stem
        row = self.db.query_one("SELECT * FROM api_client WHERE client_id=? AND revoked_at IS NULL", (cid,))
        if row is None:
            return None
        return Client(row["client_id"], json.loads(row["read_scopes_json"]), json.loads(row["write_scopes_json"]),
                      bool(row["user_facing"]), bool(row["can_admin"]), bool(row["is_internal"]))


def create_service(workspace: str | None = None, env=None) -> MemoryService:
    env = os.environ if env is None else env
    p = pathsmod.resolve(env=env, workspace_override=workspace)
    cfg = cfgmod.load_config(p.workspace, env=env)
    return MemoryService(p, cfg)
