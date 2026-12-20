"""FastAPI application factory (plan 19). Blocking service calls run in FastAPI's threadpool (sync handlers)."""
from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from sse_starlette.sse import EventSourceResponse

from memfab import ids
from memfab.api import schemas as S
from memfab.api import ui as uimod
from memfab.auth import Client, ScopeDenied
from memfab.errors import ApiError, scope_denied, unauthorized
from memfab.events import scope_predicate
from memfab.service import MemoryService, __version__, create_service

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def create_app(service: MemoryService | None = None, *, workspace: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc = service or create_service(workspace)
        app.state.svc = svc
        app.state.stop_event = asyncio.Event()
        task = asyncio.create_task(_maintenance(svc, app.state.stop_event))
        loop_tasks = [asyncio.create_task(_embed_loop(svc, app.state.stop_event)),
                      asyncio.create_task(_scheduler_loop(svc, app.state.stop_event))]
        tap_task = None
        if svc.paths.fabric_root is not None and svc.cfg.core.enabled is not None and os.environ.get("MEMFAB_NO_TAP") != "1":
            from memfab.taps.cli_bridge import CliBridgeTap

            svc.tap = CliBridgeTap(svc, svc.paths.fabric_root / "workspaces" / "cli-bridge" / "jobs")
            tap_task = asyncio.create_task(_tap_loop(svc, app.state.stop_event))
        try:
            yield
        finally:
            app.state.stop_event.set()
            task.cancel()
            for t in loop_tasks:
                t.cancel()
            if tap_task:
                tap_task.cancel()
            svc.close()

    app = FastAPI(title="Jarvis Memory Fabric", version=__version__, lifespan=lifespan, openapi_url=None,
                  docs_url=None, redoc_url=None)
    app.state.shutdown_cb = None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        rid = ids.new_id("rv")
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower() if not (request.headers.get("host") or "").startswith("[") \
            else (request.headers.get("host") or "").split("]")[0] + "]"
        if host and host not in LOOPBACK_HOSTS:
            return JSONResponse({"error": {"code": "forbidden_host", "message": "loopback only"}}, status_code=403)
        t0 = time.perf_counter()
        try:
            resp = await call_next(request)
        except ApiError as e:  # pragma: no cover - handled by handler
            resp = JSONResponse(e.body(), status_code=e.status)
        resp.headers["X-Memfab-Request-Id"] = rid
        svc = getattr(request.app.state, "svc", None)
        if svc is not None:
            svc.metrics.record(_metric_name(request), (time.perf_counter() - t0) * 1000)
        return resp

    @app.exception_handler(ApiError)
    async def _api_err(request: Request, e: ApiError):
        return JSONResponse(e.body(), status_code=e.status)

    @app.exception_handler(ScopeDenied)
    async def _scope_err(request: Request, e: ScopeDenied):
        return JSONResponse(scope_denied(str(e), namespace=e.namespace).body(), status_code=403)

    def svc_of(request: Request) -> MemoryService:
        return request.app.state.svc

    def current(request: Request, authorization: str | None = Header(default=None)) -> Client:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise unauthorized()
        c = svc_of(request).authenticate(authorization[7:].strip())
        if c is None:
            raise unauthorized()
        return c

    def admin(client: Client = Depends(current)) -> Client:
        if not client.can_admin:
            raise scope_denied("admin only")
        return client

    def worker_only(client: Client = Depends(current)) -> Client:
        if not client.is_internal:
            raise scope_denied("worker token required")
        return client

    app.include_router(uimod.build_router(svc_of))

    # ---------------------------------------------------------------- internal (worker)
    @app.get("/internal/v1/jobs/next")
    def internal_next(request: Request, gears: str = "1", c: Client = Depends(worker_only)):
        return svc_of(request).next_job([int(g) for g in gears.split(",") if g.strip().isdigit()])

    @app.post("/internal/v1/jobs/{job_id}/heartbeat")
    def internal_hb(job_id: str, request: Request, c: Client = Depends(worker_only)):
        return svc_of(request).job_heartbeat(job_id)

    @app.post("/internal/v1/jobs/{job_id}/fail")
    def internal_fail(job_id: str, body: dict, request: Request, c: Client = Depends(worker_only)):
        return svc_of(request).job_fail(job_id, body)

    @app.get("/internal/v1/stop")
    def internal_stop(request: Request, gear: int = 1, c: Client = Depends(worker_only)):
        return svc_of(request).stop_signal(gear)

    @app.post("/internal/v1/egress/check")
    def egress_check(body: dict, request: Request, c: Client = Depends(worker_only)):
        return svc_of(request).egress_check(body)

    @app.post("/internal/v1/gear2/unavailable")
    def gear2_unavailable(body: dict, request: Request, c: Client = Depends(worker_only)):
        return svc_of(request).gear2_unavailable(body)

    @app.post("/internal/v1/apply/observation")
    def internal_apply(body: dict, request: Request, c: Client = Depends(worker_only)):
        return svc_of(request).apply_observation(body)

    # ---------------------------------------------------------------- health
    @app.get("/health")
    def health(request: Request):
        return svc_of(request).health()

    @app.get("/openapi.json")
    def openapi(request: Request, c: Client = Depends(current)):
        return request.app.openapi()

    # ---------------------------------------------------------------- streams & events
    @app.post("/v1/streams")
    def open_stream(body: S.StreamOpen, request: Request, c: Client = Depends(current)):
        return svc_of(request).open_stream(c, body.model_dump(exclude_none=True))

    @app.post("/v1/streams/{stream_id}/close")
    def close_stream(stream_id: str, body: S.StreamClose, request: Request, c: Client = Depends(current)):
        return svc_of(request).close_stream(c, stream_id, body.status)

    @app.get("/v1/streams/{stream_id}")
    def get_stream(stream_id: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).get_stream(c, stream_id)

    @app.post("/v1/events", status_code=202)
    def post_events(body: S.EventBatch | S.EventIn, request: Request, c: Client = Depends(current)):
        return svc_of(request).log_events(c, body.model_dump(exclude_none=True, exclude_unset=False))

    # ---------------------------------------------------------------- tasks
    @app.post("/v1/tasks")
    def create_task(body: S.TaskCreate, request: Request, c: Client = Depends(current)):
        return svc_of(request).create_task(c, body.model_dump(exclude_none=True))

    @app.get("/v1/tasks")
    def list_tasks(request: Request, namespace: str | None = None, status: str | None = None,
                   c: Client = Depends(current)):
        return {"tasks": svc_of(request).list_tasks(c, namespace, status)}

    @app.get("/v1/tasks/{task_id}")
    def get_task(task_id: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).get_task(c, task_id)

    @app.patch("/v1/tasks/{task_id}")
    def patch_task(task_id: str, body: S.TaskPatch, request: Request, c: Client = Depends(current)):
        return svc_of(request).patch_task(c, task_id, body.model_dump(exclude_none=True))

    @app.post("/v1/tasks/{task_id}/checkpoint")
    def checkpoint(task_id: str, body: S.Checkpoint, request: Request, c: Client = Depends(current)):
        return svc_of(request).checkpoint(c, task_id, body.model_dump(exclude_none=True))

    @app.post("/v1/tasks/{task_id}/handoff")
    def handoff(task_id: str, body: S.Handoff, request: Request, c: Client = Depends(current)):
        return svc_of(request).handoff(c, task_id, body.model_dump(exclude_none=True))

    @app.get("/v1/handoffs/{handoff_id}")
    def get_handoff(handoff_id: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).get_handoff(c, handoff_id)

    # ---------------------------------------------------------------- routines
    @app.post("/v1/routines")
    def create_routine(body: S.RoutineCreate, request: Request, c: Client = Depends(current)):
        return svc_of(request).create_routine(c, body.model_dump(exclude_none=True))

    @app.get("/v1/routines/{routine_id}")
    def get_routine(routine_id: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).get_routine(c, routine_id)

    @app.post("/v1/routines/{routine_id}/runs")
    def start_run(routine_id: str, body: S.RunStart, request: Request, c: Client = Depends(current)):
        return svc_of(request).start_run(c, routine_id, body.model_dump(exclude_none=True))

    @app.post("/v1/routines/{routine_id}/runs/{stream_id}/finish")
    def finish_run(routine_id: str, stream_id: str, body: S.RunFinish, request: Request, c: Client = Depends(current)):
        return svc_of(request).finish_run(c, routine_id, stream_id, body.model_dump(exclude_none=True))

    # ---------------------------------------------------------------- retrieval
    @app.post("/v1/context")
    def context(body: S.ContextReq, request: Request, c: Client = Depends(current)):
        return svc_of(request).context(c, body.model_dump(exclude_none=True))

    @app.post("/v1/recall")
    def recall(body: S.RecallReq, request: Request, c: Client = Depends(current)):
        return svc_of(request).recall(c, body.model_dump(exclude_none=True))

    @app.get("/v1/memories/{ident}")
    def expand(ident: str, request: Request, depth: str = "item", c: Client = Depends(current)):
        return svc_of(request).expand(c, ident, depth)

    @app.post("/v1/memories")
    def remember(body: S.MemoryIn, request: Request, c: Client = Depends(current)):
        return svc_of(request).remember(c, body.model_dump(exclude_none=True))

    @app.delete("/v1/memories/{ident}")
    def erase_memory(ident: str, request: Request, mode: str = "erase", cascade: bool = True, c: Client = Depends(admin)):
        if mode != "erase":
            raise ApiError("invalid", "only mode=erase is supported; use suppress to hide an item", 400)
        return svc_of(request).erase(c, ident, cascade)

    @app.post("/v1/memories/{ident}/correct")
    def correct(ident: str, body: S.MemoryCorrect, request: Request, c: Client = Depends(current)):
        return svc_of(request).correct(c, ident, body.model_dump(exclude_none=True))

    @app.post("/v1/memories/{ident}/pin")
    def pin(ident: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).pin(c, ident, True)

    @app.post("/v1/memories/{ident}/unpin")
    def unpin(ident: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).pin(c, ident, False)

    @app.post("/v1/memories/{ident}/suppress")
    def suppress(ident: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).suppress(c, ident, True)

    @app.post("/v1/memories/{ident}/unsuppress")
    def unsuppress(ident: str, request: Request, c: Client = Depends(current)):
        return svc_of(request).suppress(c, ident, False)

    @app.post("/v1/memories/{ident}/closure")
    def closure(ident: str, body: S.Closure, request: Request, c: Client = Depends(current)):
        return svc_of(request).closure(c, ident, body.closure_status)

    @app.post("/v1/feedback")
    def feedback(body: S.Feedback, request: Request, c: Client = Depends(current)):
        return svc_of(request).feedback(c, body.model_dump())

    # ---------------------------------------------------------------- buddy (plan 18.4, 18.6)
    def buddy_client(c: Client = Depends(current)) -> Client:
        if not c.can_read("buddy"):
            raise scope_denied("this client may not use the buddy endpoints", namespace="buddy")
        return c

    @app.post("/v1/buddy/turn-context")
    def buddy_turn(body: S.BuddyTurn, request: Request, c: Client = Depends(buddy_client)):
        return svc_of(request).buddy.turn_context(c, body.model_dump(exclude_none=True))

    @app.post("/v1/buddy/prefetch")
    def buddy_prefetch(body: S.BuddyPrefetch, request: Request, c: Client = Depends(buddy_client)):
        return svc_of(request).buddy.prefetch(c, body.model_dump(exclude_none=True))

    @app.get("/v1/admin/vault")
    def vault_status(request: Request, c: Client = Depends(admin)):
        v = svc_of(request).vault
        return {"state": v.state(), "key_file": v.key_file.exists(), "recovery_kit_on_disk": v.kit_file.exists(),
                "last_error": v.last_error}

    @app.post("/v1/admin/vault/init")
    def vault_init(body: S.VaultInit, request: Request, c: Client = Depends(admin)):
        return svc_of(request).vault.init(body.recovery_passphrase)

    @app.post("/v1/admin/vault/lock")
    def vault_lock(request: Request, c: Client = Depends(admin)):
        return svc_of(request).vault.lock()

    @app.post("/v1/admin/vault/unlock")
    def vault_unlock(request: Request, c: Client = Depends(admin)):
        return svc_of(request).vault.unlock()

    @app.get("/v1/blocks")
    def blocks(request: Request, scope: str | None = None, c: Client = Depends(current)):
        return {"blocks": svc_of(request).get_blocks(c, scope)}

    @app.put("/v1/blocks/{block_id}")
    def put_block(block_id: str, body: S.BlockPut, request: Request, c: Client = Depends(current)):
        return svc_of(request).put_block(c, block_id, body.text)

    # ---------------------------------------------------------------- SSE
    @app.get("/v1/subscribe")
    async def subscribe(request: Request, scopes: str | None = None, c: Client = Depends(current)):
        svc = svc_of(request)
        wanted = [s.strip() for s in (scopes or "").split(",") if s.strip()]
        base = scope_predicate(c)

        def allowed(ev: dict) -> bool:                      # ?scopes=dev/*,ops/x narrows what the caller may already read
            if not base(ev):
                return False
            ns = ev.get("namespace")
            return not wanted or ns is None or any(fnmatch.fnmatchcase(ns, w) for w in wanted)

        q, entry = svc.bus.subscribe(allowed)

        async def gen():
            try:
                yield {"event": "hello", "data": json.dumps({"ok": True})}
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                        yield {"event": ev.get("type", "message"), "data": json.dumps(ev)}
                    except asyncio.TimeoutError:
                        yield {"event": "ping", "data": "{}"}
            finally:
                svc.bus.unsubscribe(entry)

        return EventSourceResponse(gen())

    # ---------------------------------------------------------------- admin
    @app.get("/v1/stats")
    def stats(request: Request, c: Client = Depends(admin)):
        return svc_of(request).stats()

    @app.post("/v1/admin/clients")
    def issue_client(body: S.ClientIssue, request: Request, c: Client = Depends(admin)):
        token = svc_of(request).registry.issue(body.client_id, body.read, body.write, user_facing=body.user_facing,
                                               can_admin=body.can_admin)
        return {"client_id": body.client_id, "token": token}

    @app.get("/v1/admin/clients")
    def list_clients(request: Request, c: Client = Depends(admin)):
        return {"clients": svc_of(request).registry.list()}

    @app.delete("/v1/admin/clients/{client_id}")
    def revoke_client(client_id: str, request: Request, c: Client = Depends(admin)):
        svc_of(request).registry.revoke(client_id)
        return {"ok": True}

    @app.get("/v1/admin/tap")
    def tap_status(request: Request, c: Client = Depends(admin)):
        tap = getattr(svc_of(request), "tap", None)
        return tap.status() if tap else {"enabled": False}

    @app.post("/v1/admin/backup")
    def backup(request: Request, c: Client = Depends(admin)):
        return {"path": str(svc_of(request).backup())}

    @app.get("/v1/admin/sleep/status")
    def sleep_status(request: Request, c: Client = Depends(admin)):
        return svc_of(request).sleep.status()

    @app.post("/v1/admin/sleep/run")
    def sleep_run(request: Request, body: dict | None = None, c: Client = Depends(admin)):
        body = body or {}
        return {"run_id": svc_of(request).sleep.start(jobs=body.get("jobs"), backup=bool(body.get("backup", True)))}

    @app.get("/v1/admin/runs")
    def list_runs(request: Request, limit: int = 30, c: Client = Depends(admin)):
        return {"runs": svc_of(request).sleep.runs(limit)}

    @app.post("/v1/admin/runs/{run_id}/revert")
    def revert_run(run_id: str, request: Request, c: Client = Depends(admin)):
        return svc_of(request).sleep.revert(run_id)

    @app.post("/v1/admin/views/render")
    def views(request: Request, c: Client = Depends(admin)):
        return {"files": svc_of(request).render_views()}

    @app.post("/v1/admin/shutdown")
    def shutdown(request: Request, c: Client = Depends(admin)):
        cb = request.app.state.shutdown_cb
        if cb:
            cb()
        return {"ok": True}

    return app


def _metric_name(request: Request) -> str:
    p = request.url.path
    if p == "/v1/events":
        return "ingest"
    if p == "/v1/recall":
        return "recall_http"
    if p == "/v1/context":
        return "context_http"
    return "other"


async def _tap_loop(svc: MemoryService, stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        try:
            await asyncio.sleep(2.0)
            await loop.run_in_executor(None, svc.tap.scan_once)
        except asyncio.CancelledError:
            break
        except Exception:
            import logging
            logging.getLogger("memfab.tap").exception("tap scan failed")


async def _maintenance(svc: MemoryService, stop: asyncio.Event) -> None:
    """Delta flush (1 s), spool drain (30 s), idle-stream close + WAL checkpoint + backup (hourly/daily)."""
    loop = asyncio.get_running_loop()
    tick = 0
    last_backup_day = ""
    while not stop.is_set():
        try:
            await asyncio.sleep(1.0)
            tick += 1
            await loop.run_in_executor(None, svc.ingest.flush_deltas)
            vs = svc.vault.stack if getattr(svc, "vault", None) is not None else None
            if vs is not None:
                await loop.run_in_executor(None, vs.ingest.flush_deltas)
            if tick % 30 == 0:
                await loop.run_in_executor(None, svc.drain_spool)
            if tick % 3600 == 0:
                await loop.run_in_executor(None, svc.close_idle_streams)
                await loop.run_in_executor(None, svc.db.checkpoint)
                if vs is not None:
                    await loop.run_in_executor(None, vs.close_idle_streams)
                    await loop.run_in_executor(None, vs.db.checkpoint)
            from memfab import timeutil
            day = timeutil.now().strftime("%Y%m%d")
            if tick % 600 == 0 and day != last_backup_day:
                await loop.run_in_executor(None, svc.backup)
                last_backup_day = day
        except asyncio.CancelledError:
            break
        except Exception:  # keep the loop alive
            import logging
            logging.getLogger("memfab.maint").exception("maintenance tick failed")


async def _embed_loop(svc: MemoryService, stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        try:
            await asyncio.sleep(1.0)
            await loop.run_in_executor(None, svc.embed.run_once)
            vs = svc.vault.stack if getattr(svc, "vault", None) is not None else None
            if vs is not None:
                await loop.run_in_executor(None, vs.embed.run_once)
        except asyncio.CancelledError:
            break
        except Exception:
            import logging
            logging.getLogger("memfab.embed").exception("embed tick failed")


async def _scheduler_loop(svc: MemoryService, stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        try:
            await asyncio.sleep(5.0)
            await loop.run_in_executor(None, svc.scheduler.tick)
        except asyncio.CancelledError:
            break
        except Exception:
            import logging
            logging.getLogger("memfab.sched").exception("scheduler tick failed")
