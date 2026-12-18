"""Tap that mirrors cli-bridge job folders into memory streams, exactly once (plan 20.3).

Verified against modules/cli-bridge/scripts/src/CliBridgeDaemon.cs (2026-12-18):
  <jobs>/<job_id>/job.json     summary dict: job_id, backend, workspace, session_id, git_head_before, status, ...
  <jobs>/<job_id>/events.jsonl {"seq","ts","kind","summary","data":{...}} one per line, UTF-8, "\n" terminated.
  kinds: started, session, text_delta, thinking, tool_call(data.tool_name,data.input), tool_result(data.tool_use_id,
  data.is_error - no output text), subagent, diagnostic, completed|error. The prompt is NOT persisted by cli-bridge.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from memfab import timeutil
from memfab.auth import Client
from memfab.errors import ApiError

log = logging.getLogger("memfab.tap")

TOOL_MAP = {"bash": "shell", "command_execution": "shell", "exec": "shell", "shell": "shell", "edit": "edit",
            "multiedit": "edit", "file_change": "edit", "write": "write", "read": "read", "glob": "glob",
            "grep": "grep", "webfetch": "web_fetch", "websearch": "web_search", "task": "subagent_task"}
TAP_CLIENT = Client("cli-bridge", ["dev/*", "user/prefs"], ["dev/*", "agent/cli-bridge"], user_facing=False)


def slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9\-]+", "-", (s or "").lower()).strip("-")
    return s or "unknown"


def canonical_tool(name: str | None) -> str:
    n = (name or "").lower()
    return TOOL_MAP.get(n, n or "unknown")


def normalize_args(tool: str, data: dict) -> dict:
    inp = data.get("input")
    if isinstance(inp, dict):
        return inp
    args: dict = {}
    if isinstance(data.get("command"), str):
        args["command"] = data["command"]
    changes = data.get("changes")
    if isinstance(changes, list):
        paths = [c.get("path") for c in changes if isinstance(c, dict) and c.get("path")]
        if paths:
            args["paths"] = paths
    if isinstance(data.get("path"), str):
        args["path"] = data["path"]
    return args


class CliBridgeTap:
    def __init__(self, service, jobs_dir: Path, *, client: Client = TAP_CLIENT):
        self.svc = service
        self.jobs_dir = Path(jobs_dir)
        self.client = client
        self._msg_counter: dict[str, int] = {}
        self._last_kind: dict[str, str] = {}
        self._pending_tools: dict[str, list[str]] = {}
        self.stats = {"events": 0, "jobs": 0, "errors": 0, "last_scan": None}

    # ------------------------------------------------------------------ cursor
    def _get_cursor(self, path: str):
        return self.svc.db.query_one("SELECT * FROM tap_cursor WHERE path=?", (path,))

    def _set_cursor(self, path: str, offset: int, size: int, mtime: float, stream_id: str | None) -> None:
        self.svc.db.write(lambda c: c.execute(
            "INSERT INTO tap_cursor(path, offset, size, mtime, stream_id, updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET offset=excluded.offset, size=excluded.size, mtime=excluded.mtime, "
            "stream_id=COALESCE(excluded.stream_id, tap_cursor.stream_id), updated_at=excluded.updated_at",
            (path, offset, size, mtime, stream_id, timeutil.now_iso())))

    # ------------------------------------------------------------------ scanning
    def scan_once(self) -> int:
        """One pass over all job folders. Returns number of events ingested."""
        n = 0
        if not self.jobs_dir.is_dir():
            return 0
        for jdir in sorted(p for p in self.jobs_dir.iterdir() if p.is_dir()):
            ev = jdir / "events.jsonl"
            if not ev.is_file():
                continue
            try:
                n += self._tail(jdir, ev)
            except ApiError as e:
                self.stats["errors"] += 1
                log.warning("tap: %s: %s", jdir.name, e.message)
            except OSError as e:
                self.stats["errors"] += 1
                log.warning("tap: io error %s: %s", jdir.name, e)
        self.stats["last_scan"] = timeutil.now_iso()
        return n

    def _job_meta(self, jdir: Path) -> dict:
        try:
            return json.loads((jdir / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _tail(self, jdir: Path, ev: Path) -> int:
        job_id = jdir.name
        key = str(ev.resolve())
        cur = self._get_cursor(key)
        offset = cur["offset"] if cur else 0
        stream_id = cur["stream_id"] if cur else None
        st = ev.stat()
        if st.st_size < offset:  # file was truncated/replaced: start over (idem keys make this safe)
            offset = 0
        if st.st_size == offset:
            return 0
        with open(ev, "rb") as f:
            f.seek(offset)
            data = f.read()
        if not data:
            return 0
        end = data.rfind(b"\n")
        if end < 0:
            return 0  # only a partial line so far
        chunk = data[: end + 1]
        meta = self._job_meta(jdir)
        count = 0
        consumed = 0
        for raw_line in chunk.splitlines(keepends=True):
            consumed += len(raw_line)
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                log.warning("tap: skipping malformed line in %s", job_id)
                continue
            if stream_id is None:
                stream_id = self._open(job_id, meta)
                self._set_cursor(key, offset, st.st_size, st.st_mtime, stream_id)
            count += self._apply(job_id, stream_id, rec, meta)
        self._set_cursor(key, offset + consumed, st.st_size, st.st_mtime, stream_id)
        self.stats["events"] += count
        return count

    # ------------------------------------------------------------------ mapping
    def _open(self, job_id: str, meta: dict) -> str:
        ws = meta.get("workspace") or ""
        project = slug(Path(ws).name) if ws else "cli-jobs"
        backend = meta.get("backend") or "cli"
        r = self.svc.ingest.open_stream(self.client, {
            "namespace": f"dev/{project}", "kind": "cli_job", "external_ref": job_id,
            "task_id": meta.get("task_id") or f"tk_cli_{job_id}",
            "title": f"cli-bridge {backend} job {job_id[:8]}",
            "meta": {"backend": backend, "workspace": ws, "git_head_before": meta.get("git_head_before"),
                     "permission_mode": meta.get("permission_mode")}})
        self.stats["jobs"] += 1
        return r["stream_id"]

    def _post(self, stream_id: str, event: dict) -> dict:
        event["stream_id"] = stream_id
        return self.svc.ingest.ingest(self.client, event)["results"][0]

    def _apply(self, job_id: str, stream_id: str, rec: dict, job_meta: dict) -> int:
        kind = rec.get("kind")
        seq = rec.get("seq")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        ts = rec.get("ts")
        idem = f"cli-bridge:{job_id}:{seq}"
        base = {"idem_key": idem, "ts": ts}
        prev = self._last_kind.get(job_id)
        self._last_kind[job_id] = kind
        if kind == "text_delta":
            if prev != "text_delta":
                self._msg_counter[job_id] = self._msg_counter.get(job_id, 0) + 1
            mid = f"{job_id}:m{self._msg_counter.get(job_id, 1)}"
            text = data.get("text") or ""
            self._post(stream_id, {**base, "role": "assistant", "kind": "text_delta", "content": text,
                                   "meta": {"message_id": mid}})
            return 1
        if kind == "thinking":
            self._post(stream_id, {**base, "role": "assistant", "kind": "thinking", "content": data.get("text") or ""})
            return 1
        if kind == "tool_call":
            tool = canonical_tool(data.get("tool_name") or data.get("type"))
            self._pending_tools.setdefault(job_id, []).append(tool)
            meta = {"tool_name": tool, "args": normalize_args(tool, data), "source": "cli-bridge"}
            if job_meta.get("git_head_before"):
                meta["git_head"] = job_meta["git_head_before"]
            self._post(stream_id, {**base, "role": "tool_call", "kind": "tool_call", "content": "", "meta": meta})
            return 1
        if kind == "tool_result":
            q = self._pending_tools.get(job_id) or []
            tool = q.pop(0) if q else None
            is_err = bool(data.get("is_error"))
            meta = {"tool_call_id": data.get("tool_use_id"), "is_error": is_err}
            if tool:
                meta["tool_name"] = tool
            if tool == "shell":
                meta["exit_code"] = 1 if is_err else 0
            self._post(stream_id, {**base, "role": "tool_result", "kind": "tool_result",
                                   "content": rec.get("summary") or "", "meta": meta})
            return 1
        if kind == "subagent":
            self._post(stream_id, {**base, "role": "subagent", "kind": "message", "content": rec.get("summary") or ""})
            return 1
        if kind in ("started", "session", "diagnostic"):
            self._post(stream_id, {**base, "role": "status", "kind": "diagnostic" if kind == "diagnostic" else "status",
                                   "content": rec.get("summary") or kind,
                                   "meta": {"cli_kind": kind, **({"session_id": data.get("session_id")} if data.get("session_id") else {})}})
            return 1
        if kind in ("completed", "error"):
            ok = kind == "completed"
            txt = (data.get("result_text") if ok else data.get("error")) or rec.get("summary") or kind
            self._post(stream_id, {**base, "role": "status", "kind": kind, "content": str(txt)[:4000],
                                   "meta": {"exit_code": data.get("exit_code"), "cli_kind": kind,
                                            "task_status": "done" if ok else "blocked"}})
            self.svc.ingest.close_stream(self.client, stream_id, "closed" if ok else "abandoned")
            self._last_kind.pop(job_id, None)
            self._pending_tools.pop(job_id, None)
            return 1
        return 0

    def status(self) -> dict:
        rows = self.svc.db.query("SELECT path, offset, size, stream_id, updated_at FROM tap_cursor")
        return {"jobs_dir": str(self.jobs_dir), "cursors": [dict(r) for r in rows], **self.stats}


def tap_main(args) -> int:
    from memfab import paths as pathsmod

    p = pathsmod.resolve(workspace_override=getattr(args, "workspace", None))
    jobs = Path(args.jobs_dir) if getattr(args, "jobs_dir", None) else (
        (p.fabric_root / "workspaces" / "cli-bridge" / "jobs") if p.fabric_root else None)
    info = {"jobs_dir": str(jobs) if jobs else None, "exists": bool(jobs and jobs.is_dir()),
            "job_folders": len([x for x in jobs.iterdir() if x.is_dir()]) if jobs and jobs.is_dir() else 0}
    if args.action == "status":
        print(json.dumps(info))
        return 0
    # `once`: ingest what is on disk now. The running API already tails this folder itself, so a second writer is refused.
    from memfab import config as cfgmod
    from memfab.doctor import api_healthy

    p.ensure_workspace()
    cfg = cfgmod.load_config(p.workspace)
    if api_healthy(cfg):
        info["note"] = "the memory API is running and tails this folder itself; nothing to do"
        print(json.dumps(info))
        return 0
    if jobs is None or not jobs.is_dir():
        print(json.dumps({**info, "error": "no jobs folder"}))
        return 1
    from memfab.service import MemoryService

    svc = MemoryService(p, cfg)
    try:
        n = CliBridgeTap(svc, jobs).scan_once()
    finally:
        svc.close()
    print(json.dumps({**info, "ingested_events": n}))
    return 0
