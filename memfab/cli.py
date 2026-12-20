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


def _api_call(args, method: str, path: str, body=None) -> dict:
    import httpx

    p, cfg = _paths_cfg(args)
    tok = (p.clients_dir / "ui.token").read_text(encoding="utf-8").strip()
    r = httpx.request(method, f"http://127.0.0.1:{cfg.server.port}{path}", json=body, timeout=60,
                      headers={"Authorization": f"Bearer {tok}"})
    r.raise_for_status()
    return r.json()


def cmd_sleep(args) -> int:
    import json as _json

    if args.action == "status":
        print(_json.dumps(_api_call(args, "GET", "/v1/admin/sleep/status"), indent=2))
    elif args.action == "run":
        print(_json.dumps(_api_call(args, "POST", "/v1/admin/sleep/run", {"jobs": args.jobs.split(",") if args.jobs else None}), indent=2))
    elif args.action == "runs":
        for r in _api_call(args, "GET", "/v1/admin/runs")["runs"]:
            print(r["run_id"], r["status"], r["started_at"], r.get("abort_reason") or "")
    elif args.action == "revert":
        print(_json.dumps(_api_call(args, "POST", f"/v1/admin/runs/{args.run_id}/revert"), indent=2))
    return 0


def cmd_sim(args) -> int:
    """memfab sim advance --days N : offline time travel on this workspace (use a copy)."""
    import json as _json

    from memfab.service import MemoryService
    from memfab.sleep import sim

    p, cfg = _paths_cfg(args)
    svc = MemoryService(p, cfg)
    try:
        res = sim.advance(svc, args.days, jobs=args.jobs.split(",") if args.jobs else None)
        print(_json.dumps([{k: v for k, v in r.items() if k != "stats"} for r in res], indent=2))
    finally:
        svc.close()
    return 0


def cmd_rebuild(args) -> int:
    """memfab rebuild --from-raw --dest DIR : derived tables rebuilt from raw into a NEW workspace (the source is untouched)."""
    import json as _json
    from pathlib import Path as _P

    from memfab.rebuild import rebuild_from_raw

    p, cfg = _paths_cfg(args)
    print(_json.dumps(rebuild_from_raw(p.workspace, _P(args.dest), cfg, module_dir=p.module_dir, observe=True), indent=2))
    print("observe jobs are queued, not run (they need a model): start the new workspace and the worker re-observes every stream; "
          "run the REB eval for a scripted comparison")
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


def cmd_vault(args) -> int:
    """Offline vault management on the workspace (the server may be stopped). Passphrases come from --passphrase or the prompt."""
    import getpass
    from pathlib import Path
    from memfab.service import MemoryService

    p, cfg = _paths_cfg(args)
    cfg.buddy.auto_unlock = False
    svc = MemoryService(p, cfg)
    try:
        v = svc.vault
        if args.action == "status":
            print(f"vault: {v.state()}  key file: {v.key_file.exists()}  recovery kit on disk: {v.kit_file.exists()}")
        elif args.action == "init":
            pw = args.passphrase or getpass.getpass("recovery passphrase (min 8 chars): ")
            r = v.init(pw)
            print(f"vault created. Recovery kit: {r['recovery_kit']}\nMOVE THAT FILE OFF THIS COMPUTER and remember the passphrase: it is the only way back in if the Windows account is lost.")
        elif args.action == "unlock":
            v.unlock()
            print("unlocked (this process only)")
        elif args.action == "recover":
            if not args.kit:
                print("--kit <file> is required")
                return 2
            pw = args.passphrase or getpass.getpass("recovery passphrase: ")
            v.recover(Path(args.kit).read_text(encoding="utf-8"), pw)
            v.unlock()
            print("recovered: the key is protected for this Windows profile again")
        elif args.action == "lock":
            print("the vault locks when the server stops; to lock a running server use POST /v1/admin/vault/lock")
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
    """Print a one-time login URL for the owner UI (code valid 60 s, single use). Opens only the DB, not the service."""
    from memfab.api import ui as uimod
    from memfab.store import db as dbm

    p, cfg = _paths_cfg(args)
    if not p.memory_db.exists():
        print("error: no memory database yet; start the service once (START.bat)", file=sys.stderr)
        return 2
    db = dbm.Database(p.memory_db, load_vec=False)
    try:
        code = db.write(uimod.issue_code)
    finally:
        db.close()
    port = getattr(args, "port", None) or cfg.server.port
    url = f"http://127.0.0.1:{port}/ui/login?code={code}"
    print(url)
    if getattr(args, "open", False):
        import webbrowser
        webbrowser.open(url)
    return 0


def cmd_eval(args) -> int:
    """`memfab eval run [SUITE ...]`: measure the real read/write paths against generated gold (plan 25.2)."""
    import json
    import subprocess
    import tempfile
    from pathlib import Path

    p, cfg = _paths_cfg(args)
    sys.path.insert(0, str(p.module_dir))
    try:
        from evals import runner
    except ImportError as e:
        print(f"error: evaluation harness not found next to the module ({e})", file=sys.stderr)
        return 2
    suites = runner.ALL if not args.suites or args.suites == ["all"] else [s.upper() for s in args.suites]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = p.workspace / "eval" / "results" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    import contextlib
    sleep_tx = out_dir / "sleep_transcript.json" if ("SLEEP" in suites and args.model) else None
    pub_dir = Path(args.public_data) if getattr(args, "public_data", None) else (p.module_dir / "evals" / "public" / "data")
    with tempfile.TemporaryDirectory(prefix="memfab-eval-") as td, contextlib.ExitStack() as stack:
        llm = None
        if args.model:
            from evals.real_model import core_llm
            llm = stack.enter_context(core_llm(args.model, num_ctx=cfg.models.gear2_num_ctx))
        results = runner.run(suites, Path(td), seed=args.seed, n_projects=args.projects, scale=args.scale,
                             embedder=args.embedder, llm=llm, observer_model=args.model, limit_sessions=args.sessions,
                             nights=getattr(args, "nights", None), sleep_transcript_path=sleep_tx,
                             public_data_dir=pub_dir)
    from memfab.embed.base import load_embedder
    emb, note = load_embedder(args.embedder if args.embedder != "auto" else cfg.models.embedder, p.models_dir)
    header = f"embedder: `{emb.model_id}`" + (f" - {note}" if note else "")
    if args.model:
        header += f" | model: `{args.model}`"
    (out_dir / "results.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    (out_dir / "report.md").write_text(runner.report_md(results, seed=args.seed, header=header), encoding="utf-8")
    if sleep_tx and sleep_tx.exists():
        print(f"sleep transcript: {sleep_tx}")
    try:
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=p.module_dir, capture_output=True, text=True,
                             timeout=5).stdout.strip() or None
    except Exception:                                  # noqa: BLE001
        rev = None
    if p.memory_db.exists():
        from memfab import ids as idsmod, timeutil
        from memfab.store import db as dbm

        db = dbm.Database(p.memory_db, load_vec=False)
        try:
            def _w(c):
                for name, r in results.items():
                    if name.startswith("_") or r.get("passed") is None and r.get("skipped"):
                        continue
                    c.execute("INSERT INTO eval_result(eval_id, suite, run_at, metrics_json, passed, git_rev, config_hash) "
                              "VALUES (?,?,?,?,?,?,?)", (idsmod.new_id("evr"), name, timeutil.now_iso(),
                                                         json.dumps(r.get("metrics"), default=str), int(bool(r.get("passed"))),
                                                         rev, None))
            db.write(_w)
        finally:
            db.close()
    print(f"report: {out_dir / 'report.md'}")
    failed = [k for k, v in results.items() if not k.startswith("_") and v.get("passed") is False]
    print("FAILED: " + ", ".join(failed) if failed else "all gated suites passed")
    return 1 if failed else 0


def cmd_bakeoff(args) -> int:
    import json
    import tempfile
    from pathlib import Path

    p, cfg = _paths_cfg(args)
    sys.path.insert(0, str(p.module_dir))
    from evals import runner

    with tempfile.TemporaryDirectory(prefix="memfab-bake-") as td:
        rows = runner.bakeoff(args.embedders, Path(td), seed=args.seed, n_projects=args.projects)
    out = p.workspace / "eval" / "results" / f"bakeoff-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"results: {out}")
    return 0


def cmd_audit(args) -> int:
    """`memfab audit gear2 --hours 48` (exit gate 3: Gear 2 never starts beside another module's lease) and
    `memfab audit egress` (every Gear-3 decision: counts only, never content)."""
    p, _cfg = _paths_cfg(args)
    if args.what == "gear2":
        from memfab.sched.scheduler import audit_gear2

        rep = audit_gear2(p.logs_dir / "gear.log", hours=args.hours)
        print(json.dumps(rep, indent=2))
        return 1 if rep["violations"] else 0
    path = p.logs_dir / "egress.log"
    allow = deny = 0
    reasons: dict[str, int] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("decision") == "allow":
                allow += 1
            else:
                deny += 1
                reasons[r.get("reason", "?")] = reasons.get(r.get("reason", "?"), 0) + 1
    print(json.dumps({"allowed": allow, "denied": deny, "deny_reasons": reasons}, indent=2))
    return 0


def cmd_erase(args) -> int:
    """`memfab erase restore-backup --backup <file> --dest <file> [--log <jsonl>] [--vault] [--force]`."""
    from pathlib import Path

    from memfab import erase as erasemod

    p, _cfg = _paths_cfg(args)
    backup = Path(args.backup)
    dest = Path(args.dest)
    if not backup.is_file():
        print(f"error: backup file not found: {backup}", file=sys.stderr)
        return 2
    if dest.exists() and not args.force:
        print(f"error: destination already exists: {dest} (pass --force to overwrite)", file=sys.stderr)
        return 2
    log_path = Path(args.log) if args.log else (p.workspace / ("erase.vault.log.jsonl" if args.vault else "erase.log.jsonl"))
    entries = erasemod.load_log_file(log_path)
    key_hex = None
    if args.vault:
        from memfab.buddy import keys as K

        kf = p.keys_dir / "vault.key.dpapi"
        if not kf.is_file():
            print(f"error: vault key file not found: {kf} (recover vault first with `memfab vault recover`)", file=sys.stderr)
            return 2
        key_hex = K.key_hex(K.dpapi_unprotect(kf.read_bytes()))
    res = erasemod.restore_backup(backup, dest, entries, key_hex=key_hex)
    print(json.dumps({**res, "log_file": str(log_path), "log_file_exists": log_path.is_file()}, indent=2))
    return 0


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
    rb = sub.add_parser("rebuild"); rb.add_argument("--from-raw", action="store_true", required=True)
    rb.add_argument("--dest", required=True); rb.set_defaults(fn=cmd_rebuild)
    erz = sub.add_parser("erase")
    erz_sub = erz.add_subparsers(dest="erase_cmd", required=True)
    erb = erz_sub.add_parser("restore-backup", help="copy a backup, re-apply the hash-only erase log, and VACUUM")
    erb.add_argument("--backup", required=True, help="source backup .db file")
    erb.add_argument("--dest", required=True, help="destination .db file (must not exist unless --force)")
    erb.add_argument("--log", help="erase log JSONL (default: <workspace>/erase[.vault].log.jsonl)")
    erb.add_argument("--vault", action="store_true", help="restore an encrypted buddy vault backup using DPAPI key")
    erb.add_argument("--force", action="store_true", help="allow overwriting an existing destination file")
    erb.set_defaults(fn=cmd_erase)
    sl = sub.add_parser("sleep"); sl.add_argument("action", choices=["status", "run", "runs", "revert"])
    sl.add_argument("run_id", nargs="?"); sl.add_argument("--jobs"); sl.set_defaults(fn=cmd_sleep)
    sm = sub.add_parser("sim"); sm.add_argument("action", choices=["advance"]); sm.add_argument("--days", type=int, required=True)
    sm.add_argument("--jobs"); sm.set_defaults(fn=cmd_sim)
    vl = sub.add_parser("vault"); vl.add_argument("action", choices=["status", "init", "unlock", "recover", "lock"])
    vl.add_argument("--passphrase"); vl.add_argument("--kit"); vl.set_defaults(fn=cmd_vault)
    d = sub.add_parser("doctor"); d.add_argument("--json", action="store_true"); d.set_defaults(fn=cmd_doctor)
    c = sub.add_parser("client"); c.add_argument("action", choices=["issue", "revoke", "list"])
    c.add_argument("client_id", nargs="?"); c.add_argument("--read"); c.add_argument("--write")
    c.add_argument("--user-facing", action="store_true"); c.set_defaults(fn=cmd_client)
    v = sub.add_parser("views"); v.add_argument("action", choices=["render"]); v.set_defaults(fn=cmd_views)
    ev = sub.add_parser("eval")
    ev_sub = ev.add_subparsers(dest="eval_cmd", required=True)
    er = ev_sub.add_parser("run")
    er.add_argument("suites", nargs="*", help="QA KU ABS DEDUP VERB ACL XM RT CRX LAT EXT SLEEP DRIFT TIER REB BUD OP BRIDGE BLAT PRIV DRILL ERASE SCALE PUB (default: all)")
    er.add_argument("--seed", type=int, default=1)
    er.add_argument("--projects", type=int, default=30)
    er.add_argument("--scale", type=int, default=20000, help="items for LAT (100000) or SCALE (200000)")
    er.add_argument("--embedder", default="auto")
    er.add_argument("--model", help="real model for EXT, SLEEP, or PUB reader, served through a Core Gear-2 lease (e.g. qwen3.5:4b)")
    er.add_argument("--sessions", type=int, help="limit EXT to the first N generated sessions")
    er.add_argument("--nights", type=int, help="number of nights for SLEEP (default: 1 with --model, 14 scripted)")
    er.add_argument("--public-data", help="folder holding LongMemEval-S / LoCoMo JSON files for PUB")
    er.set_defaults(fn=cmd_eval)
    eb = ev_sub.add_parser("bakeoff", help="compare embedders (folders under models/embedders/) on the golden QA set")
    eb.add_argument("embedders", nargs="*", default=["hash"])
    eb.add_argument("--seed", type=int, default=1)
    eb.add_argument("--projects", type=int, default=30)
    eb.set_defaults(fn=cmd_bakeoff)
    uc = sub.add_parser("ui-code")
    uc.add_argument("--open", action="store_true", help="open the login URL in the default browser")
    uc.add_argument("--port", type=int)
    uc.set_defaults(fn=cmd_ui_code)
    au = sub.add_parser("audit"); au.add_argument("what", choices=["gear2", "egress"])
    au.add_argument("--hours", type=float, default=48.0); au.set_defaults(fn=cmd_audit)
    t = sub.add_parser("tap"); t.add_argument("action", choices=["status", "once"])
    t.add_argument("--jobs-dir", help="cli-bridge jobs folder (default: <fabric>/workspaces/cli-bridge/jobs)")
    t.set_defaults(fn=cmd_tap)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
