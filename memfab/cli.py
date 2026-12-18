"""`memfab` command line (plan 23.6): serve, doctor, migrate, backup, client, views, ui-code, tap, ..."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from memfab import config as cfgmod
from memfab import paths as pathsmod


def _paths_cfg(args=None):
    ws = getattr(args, "workspace", None)
    p = pathsmod.resolve(workspace_override=ws)
    p.ensure_workspace()
    cfg = cfgmod.load_config(p.workspace)
    return p, cfg


def cmd_serve(args) -> int:
    import uvicorn

    from memfab.api.app import create_app
    from memfab.service import MemoryService

    p, cfg = _paths_cfg(args)
    svc = MemoryService(p, cfg)
    app = create_app(svc)
    config = uvicorn.Config(app, host=cfg.server.host, port=args.port or cfg.server.port, log_level="warning",
                            access_log=False)
    server = uvicorn.Server(config)
    svc.api_url = f"http://127.0.0.1:{config.port}"
    app.state.shutdown_cb = lambda: setattr(server, "should_exit", True)
    (p.logs_dir).mkdir(parents=True, exist_ok=True)
    (p.logs_dir / "memfab-api.port").write_text(str(config.port))
    (p.logs_dir / "memfab-api.pid").write_text(str(os.getpid()))
    print(f"memfab-api listening on http://{cfg.server.host}:{config.port} ({p.mode} mode, workspace {p.workspace})",
          flush=True)
    server.run()
    return 0


def cmd_migrate(args) -> int:
    from memfab.store import db as dbm

    p, _ = _paths_cfg(args)
    v = dbm.migrate(p.memory_db, backup_dir=p.backups_dir / "daily")
    print(f"memory.db at schema version {v}")
    return 0


def cmd_backup(args) -> int:
    from memfab.service import MemoryService

    p, cfg = _paths_cfg(args)
    svc = MemoryService(p, cfg)
    try:
        print(svc.backup())
    finally:
        svc.close()
    return 0


def cmd_client(args) -> int:
    from memfab.auth import DEFAULT_CLIENTS, ClientRegistry
    from memfab.store import db as dbm

    p, _ = _paths_cfg(args)
    dbm.migrate(p.memory_db)
    db = dbm.Database(p.memory_db)
    reg = ClientRegistry(db, p.clients_dir)
    try:
        if args.action == "issue":
            d = DEFAULT_CLIENTS.get(args.client_id, {})
            read = args.read.split(",") if args.read else d.get("read", [])
            write = args.write.split(",") if args.write else d.get("write", [])
            reg.issue(args.client_id, read, write, user_facing=args.user_facing or d.get("user_facing", False),
                      can_admin=d.get("admin", False))
            print(f"issued {args.client_id}: token written to {p.clients_dir / (args.client_id + '.token')}")
        elif args.action == "revoke":
            reg.revoke(args.client_id)
            print("revoked")
        else:
            for c in reg.list():
                print(json.dumps(c))
    finally:
        db.close()
    return 0


def cmd_views(args) -> int:
    from memfab.service import MemoryService

    p, cfg = _paths_cfg(args)
    svc = MemoryService(p, cfg)
    try:
        for f in svc.render_views():
            print(f)
    finally:
        svc.close()
    return 0


def cmd_doctor(args) -> int:
    from memfab.doctor import run_doctor

    p, cfg = _paths_cfg(args)
    return run_doctor(p, cfg, as_json=args.json)


def cmd_setup(args) -> int:
    """First-run provisioning: migrate, seed blocks, issue default client tokens (idempotent)."""
    from memfab.service import MemoryService

    p, cfg = _paths_cfg(args)
    svc = MemoryService(p, cfg)
    try:
        issued = list(svc.first_run_tokens)
        print(f"workspace: {p.workspace}")
        print("issued client tokens: " + (", ".join(c for c in issued if c != "worker") or "(already issued)"))
        print(f"token files: {p.clients_dir}")
    finally:
        svc.close()
    return 0


def cmd_ui_code(args) -> int:
    print("UI is not available yet (Phase 2/6).", file=sys.stderr)
    return 2


def cmd_tap(args) -> int:
    from memfab.taps.cli_bridge import tap_main

    return tap_main(args)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="memfab")
    ap.add_argument("--workspace", help="override workspace dir (default: auto)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--port", type=int); s.set_defaults(fn=cmd_serve)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("setup").set_defaults(fn=cmd_setup)
    sub.add_parser("backup").set_defaults(fn=cmd_backup)
    d = sub.add_parser("doctor"); d.add_argument("--json", action="store_true"); d.set_defaults(fn=cmd_doctor)
    c = sub.add_parser("client"); c.add_argument("action", choices=["issue", "revoke", "list"])
    c.add_argument("client_id", nargs="?"); c.add_argument("--read"); c.add_argument("--write")
    c.add_argument("--user-facing", action="store_true"); c.set_defaults(fn=cmd_client)
    v = sub.add_parser("views"); v.add_argument("action", choices=["render"]); v.set_defaults(fn=cmd_views)
    sub.add_parser("ui-code").set_defaults(fn=cmd_ui_code)
    t = sub.add_parser("tap"); t.add_argument("action", choices=["status", "once"]); t.set_defaults(fn=cmd_tap)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
