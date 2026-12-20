"""Owner UI backend (plan 21): one-time-code login, session cookie + CSRF double-submit, read-only data routes."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from memfab import timeutil
from memfab.auth import Client
from memfab.errors import ApiError, unauthorized
from memfab.ledgers import tasks as taskled

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
CODE_TTL = 60
COOKIE, CSRF_COOKIE = "memfab_session", "memfab_csrf"
UI_CLIENT = Client("ui", ["*"], ["*"], user_facing=True, can_admin=True)


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def issue_code(conn) -> str:
    """Called by `memfab ui-code` (writer connection). 128-bit, valid 60 s, single use."""
    code = secrets.token_urlsafe(16)
    exp = timeutil.iso(timeutil.now() + timedelta(seconds=CODE_TTL))
    conn.execute("DELETE FROM kv WHERE k LIKE 'ui_code:%' AND v < ?", (timeutil.now_iso(),))
    conn.execute("INSERT INTO kv(k, v) VALUES (?,?)", ("ui_code:" + _h(code), exp))
    return code


def redeem_code(conn, code: str) -> bool:
    row = conn.execute("SELECT v FROM kv WHERE k=?", ("ui_code:" + _h(code),)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM kv WHERE k=?", ("ui_code:" + _h(code),))        # single use, valid or not
    return row["v"] >= timeutil.now_iso()


def make_session(conn, hours: int) -> tuple[str, str]:
    sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    exp = timeutil.iso(timeutil.now() + timedelta(hours=hours))
    conn.execute("DELETE FROM kv WHERE k LIKE 'ui_session:%' AND v < ?", (timeutil.now_iso(),))
    conn.execute("INSERT INTO kv(k, v) VALUES (?,?)", ("ui_session:" + _h(sid), exp + "|" + _h(csrf)))
    return sid, csrf


def build_router(svc_of) -> APIRouter:
    r = APIRouter()

    def session(request: Request) -> Client:
        sid = request.cookies.get(COOKIE)
        if not sid:
            raise unauthorized("login required: run MEMORY_UI.bat")
        row = svc_of(request).db.query_one("SELECT v FROM kv WHERE k=?", ("ui_session:" + _h(sid),))
        if row is None:
            raise unauthorized("session expired: run MEMORY_UI.bat")
        exp, csrf_hash = row["v"].split("|", 1)
        if exp < timeutil.now_iso():
            raise unauthorized("session expired: run MEMORY_UI.bat")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            tok = request.headers.get("x-csrf-token", "")
            if not tok or not hmac.compare_digest(_h(tok), csrf_hash) or not _same_origin(request):
                raise ApiError("forbidden", "CSRF check failed", 403)
        return UI_CLIENT

    # ------------------------------------------------------------------ static shell (contains no data)
    @r.get("/ui")
    @r.get("/ui/")
    def index():
        return FileResponse(UI_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @r.get("/ui/app.js")
    def js():
        return FileResponse(UI_DIR / "app.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @r.get("/ui/style.css")
    def css():
        return FileResponse(UI_DIR / "style.css", media_type="text/css", headers={"Cache-Control": "no-store"})

    @r.get("/ui/login")
    def login(request: Request, code: str = ""):
        svc = svc_of(request)
        if not svc.cfg.ui.enabled:
            raise ApiError("not_found", "ui disabled", 404)
        ok = svc.db.write(lambda c: redeem_code(c, code)) if code else False
        if not ok:
            return JSONResponse({"error": {"code": "unauthorized", "message": "invalid or expired code: run MEMORY_UI.bat again"}},
                                status_code=401)
        hours = svc.cfg.ui.session_hours
        sid, csrf = svc.db.write(lambda c: make_session(c, hours))
        resp = RedirectResponse("/ui/", status_code=303)
        resp.set_cookie(COOKIE, sid, max_age=hours * 3600, httponly=True, samesite="strict", path="/")
        resp.set_cookie(CSRF_COOKIE, csrf, max_age=hours * 3600, httponly=False, samesite="strict", path="/")
        return resp

    @r.post("/ui/api/logout")
    def logout(request: Request, c: Client = Depends(session)):
        sid = request.cookies.get(COOKIE)
        svc_of(request).db.write(lambda cn: cn.execute("DELETE FROM kv WHERE k=?", ("ui_session:" + _h(sid),)))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        resp.delete_cookie(CSRF_COOKIE, path="/")
        return resp

    # ------------------------------------------------------------------ data (read-only in Phase 2)
    @r.get("/ui/api/me")
    def me(c: Client = Depends(session)):
        return {"ok": True}

    @r.get("/ui/api/health")
    def health(request: Request, c: Client = Depends(session)):
        return svc_of(request).stats()

    @r.get("/ui/api/namespaces")
    def namespaces(request: Request, c: Client = Depends(session)):
        db = svc_of(request).db
        rows = db.query("SELECT namespace, COUNT(*) n FROM memory WHERE status NOT IN ('erased') GROUP BY namespace "
                        "UNION SELECT namespace, 0 FROM task UNION SELECT namespace, 0 FROM stream")
        agg: dict[str, int] = {}
        for x in rows:
            agg[x["namespace"]] = max(agg.get(x["namespace"], 0), x["n"])
        return {"namespaces": [{"namespace": k, "items": v} for k, v in sorted(agg.items())]}

    @r.get("/ui/api/search")
    def search(request: Request, q: str = "", namespace: str = "", type: str = "", subtype: str = "", status: str = "",
               tier: str = "", trust: str = "", limit: int = 50, c: Client = Depends(session)):
        return svc_of(request).ui_search(q=q, namespace=namespace, type=type, subtype=subtype, status=status, tier=tier,
                                         trust=trust, limit=min(max(limit, 1), 200))

    @r.get("/ui/api/timeline")
    def timeline(request: Request, namespace: str = "", days: int = 30, c: Client = Depends(session)):
        return svc_of(request).ui_timeline(namespace=namespace, days=min(max(days, 1), 3650))

    @r.get("/ui/api/tasks")
    def tasks(request: Request, status: str = "", c: Client = Depends(session)):
        db = svc_of(request).db
        return {"tasks": taskled.list_tasks(db.read(), status=status or None, limit=300)}

    @r.get("/ui/api/tasks/{task_id}")
    def task(task_id: str, request: Request, c: Client = Depends(session)):
        t = taskled.get_task(svc_of(request).db.read(), task_id)
        if t is None:
            raise ApiError("not_found", "task not found", 404)
        t["handoffs"] = [dict(h) for h in svc_of(request).db.query(
            "SELECT handoff_id, from_module, to_module, note, created_at, accepted_at FROM handoff WHERE task_id=? "
            "ORDER BY created_at DESC", (task_id,))]
        return t

    @r.get("/ui/api/memory/{ident}")
    def memory(ident: str, request: Request, depth: str = "versions", c: Client = Depends(session)):
        return svc_of(request).expand(c, ident, depth)

    from memfab.api import ui_control
    r.include_router(ui_control.build(svc_of, session))
    return r


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True            # same-origin fetches from the page may omit it; SameSite=Strict + CSRF header still apply
    host = request.headers.get("host", "")
    return origin.split("://", 1)[-1] == host
