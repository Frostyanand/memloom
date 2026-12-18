"""`memfab doctor` (plan 23.6): environment, paths, DB integrity, extensions, Core reachability, tokens."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import urllib.request


def _check(results, name, fn):
    try:
        ok, detail = fn()
    except Exception as e:  # noqa: BLE001
        ok, detail = False, f"{type(e).__name__}: {e}"
    results.append({"check": name, "ok": bool(ok), "detail": detail})


def run_doctor(p, cfg, as_json: bool = False) -> int:
    from memfab.store import db as dbm

    results: list[dict] = []
    _check(results, "python", lambda: (sys.version_info[:2] == (3, 12), sys.version.split()[0]))
    _check(results, "mode", lambda: (True, f"{p.mode} (workspace {p.workspace})"))
    _check(results, "sqlite+fts5", lambda: (sqlite3.connect(":memory:").execute(
        "create virtual table t using fts5(x)") is not None, sqlite3.sqlite_version))

    def vec():
        c = dbm.connect(":memory:")
        return True, c.execute("select vec_version()").fetchone()[0]

    _check(results, "sqlite-vec", vec)

    def sqlcipher():
        import sqlcipher3  # noqa: F401
        return True, "sqlcipher3 importable"

    _check(results, "sqlcipher3", sqlcipher)

    def db_ok():
        if not p.memory_db.exists():
            return False, "memory.db missing (run SETUP.bat / memfab migrate)"
        c = dbm.connect(p.memory_db, load_vec=False, read_only=True)
        r = c.execute("PRAGMA quick_check").fetchone()[0]
        v = dbm.current_version(c)
        return r == "ok", f"quick_check={r}, schema v{v}"

    _check(results, "memory.db", db_ok)
    _check(results, "clients", lambda: (any(p.clients_dir.glob("*.token")), f"{len(list(p.clients_dir.glob('*.token')))} token files"))

    def core():
        if not cfg.core.enabled or p.mode != "fabric":
            return True, "skipped (standalone or disabled)"
        with urllib.request.urlopen(cfg.core.url + "/v1/status", timeout=2) as r:
            return r.status == 200, f"Core reachable at {cfg.core.url}"

    _check(results, "core", lambda: core())

    def api():
        with urllib.request.urlopen(f"http://{cfg.server.host}:{cfg.server.port}/health", timeout=2) as r:
            d = json.loads(r.read())
            return d.get("ok"), f"api up v{d.get('version')} backlog={d.get('backlog_tokens')}"

    _check(results, "api", api)

    def latency():
        t0 = time.perf_counter()
        urllib.request.urlopen(f"http://{cfg.server.host}:{cfg.server.port}/health", timeout=2).read()
        ms = (time.perf_counter() - t0) * 1000
        return ms < 250, f"health round trip {ms:.1f} ms"

    _check(results, "latency", latency)
    # Non-fatal checks: Core and a running API are not required for the doctor to pass in dev
    soft = {"core", "api", "latency", "clients", "sqlcipher3"}
    failed = [r for r in results if not r["ok"] and r["check"] not in soft]
    warned = [r for r in results if not r["ok"] and r["check"] in soft]
    if as_json:
        print(json.dumps({"ok": not failed, "results": results}, indent=2))
    else:
        for r in results:
            mark = "OK  " if r["ok"] else ("WARN" if r["check"] in soft else "FAIL")
            print(f"[{mark}] {r['check']}: {r['detail']}")
        print("doctor:", "all required checks passed" if not failed else f"{len(failed)} required check(s) failed",
              f"({len(warned)} warning(s))" if warned else "")
    return 0 if not failed else 1


def api_healthy(cfg) -> bool:
    """True when a memory API is already answering on the configured port."""
    try:
        with urllib.request.urlopen(f"http://{cfg.server.host}:{cfg.server.port}/health", timeout=1.5) as r:
            return bool(json.loads(r.read()).get("ok"))
    except Exception:  # noqa: BLE001
        return False
