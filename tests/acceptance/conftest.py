"""Acceptance harness (docs/E2E_ACCEPTANCE_PLAN.md): a REAL `memfab serve` process on a real socket, real per-client tokens,
real files. Nothing is faked except the embedder (hash) and the absence of Core/GPU (workers are not spawned)."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

MODULE = Path(__file__).resolve().parents[2]
ENV = {"PYTHONUTF8": "1", "MEMFAB_NO_TAP": "1", "MEMFAB_MODELS__EMBEDDER": "hash", "MEMFAB_WORKER__SPAWN": "false",
       "MEMFAB_CORE__ENABLED": "false", "MEMFAB_SLEEP__AUTO_START": "false", "MEMFAB_OBSERVER__MIN_GROUNDING": "0",
       "MEMFAB_SLEEP__NIGHT_WINDOW": "none"}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Real:
    """A running memory-fabric process. `kill()` is a hard kill (no shutdown hooks); `start()` can be called again on the same files."""

    def __init__(self, ws: Path, extra_env: dict | None = None):
        self.ws, self.port, self.proc = ws, free_port(), None
        self.env = {**os.environ, **ENV, **(extra_env or {})}
        subprocess.run([sys.executable, "-m", "memfab.cli", "--workspace", str(ws), "setup"], cwd=MODULE, env=self.env,
                       capture_output=True, check=True, timeout=120)
        self.url = f"http://127.0.0.1:{self.port}"
        self.http = httpx.Client(timeout=30)

    def cli(self, *args, check=True, timeout=300):
        return subprocess.run([sys.executable, "-m", "memfab.cli", "--workspace", str(self.ws), *args], cwd=MODULE, env=self.env,
                              capture_output=True, text=True, check=check, timeout=timeout)

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "memfab.cli", "--workspace", str(self.ws), "serve", "--port", str(self.port)],
                                     cwd=MODULE, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            try:
                if self.http.get(self.url + "/health", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.15)
        raise RuntimeError("server did not come up")

    def _tree(self):
        import psutil
        try:
            root = psutil.Process(self.proc.pid)
            return [root] + root.children(recursive=True)     # the venv launcher is a stub that spawns the real interpreter
        except psutil.NoSuchProcess:
            return []

    def stop(self):
        import psutil
        if self.proc and self.proc.poll() is None:
            procs = self._tree()
            for p in procs:
                try:
                    p.terminate()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(procs, timeout=20)
            for p in alive:
                p.kill()
        self.proc = None

    def kill(self):
        import psutil
        if self.proc and self.proc.poll() is None:
            for p in self._tree():
                try:
                    p.kill()
                except psutil.NoSuchProcess:
                    pass
            self.proc.wait(timeout=20)
        self.proc = None

    def alive(self) -> bool:
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=0.3).close()
            return True
        except OSError:
            return False

    def token(self, who: str) -> str:
        return (self.ws / "clients" / f"{who}.token").read_text().strip()

    def req(self, who: str, method: str, path: str, **kw) -> httpx.Response:
        return self.http.request(method, self.url + path, headers={"Authorization": f"Bearer {self.token(who)}"}, **kw)

    def ok(self, who: str, method: str, path: str, **kw):
        r = self.req(who, method, path, **kw)
        assert r.status_code in (200, 202), f"{who} {method} {path} -> {r.status_code} {r.text[:300]}"
        return r.json()

    def sql(self, query: str, params=()):
        c = sqlite3.connect(f"file:{(self.ws / 'memory.db').as_posix()}?mode=ro", uri=True)
        try:
            return c.execute(query, params).fetchall()
        finally:
            c.close()

    def stream(self, who: str, ns: str, kind: str, **kw) -> str:
        return self.ok(who, "POST", "/v1/streams", json={"namespace": ns, "kind": kind, **kw})["stream_id"]

    def log(self, who: str, sid: str, role: str, content: str, n: int, **kw):
        return self.ok(who, "POST", "/v1/events", json={"stream_id": sid, "role": role, "content": content,
                                                         "idem_key": f"{sid}:{n}", **kw})

    def bytes_hit(self, needle: str) -> list[str]:
        n = needle.encode()
        return [str(p.relative_to(self.ws)) for p in self.ws.rglob("*") if p.is_file() and n in p.read_bytes()]


@pytest.fixture
def real(tmp_path):
    r = Real(tmp_path / "ws").start()
    yield r
    r.stop()
