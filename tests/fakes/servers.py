"""Fake Ollama and fake Core over real sockets (plan 25.2). Used by worker/scheduler tests."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Base:
    def __init__(self):
        self.requests: list[dict] = []
        self.srv = None

    def start(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}") if n else {}

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                try:
                    self.wfile.write(b)
                except OSError:
                    pass

            def do_GET(self):
                outer.requests.append({"m": "GET", "path": self.path})
                code, obj = outer.handle("GET", self.path, {})
                self._send(code, obj)

            def do_POST(self):
                body = self._body()
                outer.requests.append({"m": "POST", "path": self.path, "body": body})
                code, obj = outer.handle("POST", self.path, body)
                self._send(code, obj)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()


class FakeOllama(_Base):
    """`script(messages) -> dict | str | Exception | float(delay)`; default returns noop."""

    def __init__(self, script=None, delay: float = 0.0):
        super().__init__()
        self.script = script or (lambda msgs, body: {"noop": True, "stream_gist": "", "items": [], "ledger_ops": [],
                                                        "tag_proposals": []})
        self.delay = delay

    def handle(self, method, path, body):
        if path.startswith("/api/chat"):
            if self.delay:
                time.sleep(self.delay)
            res = self.script(body.get("messages"), body)
            if isinstance(res, Exception):
                return 500, {"error": str(res)}
            content = res if isinstance(res, str) else json.dumps(res)
            return 200, {"message": {"role": "assistant", "content": content}, "prompt_eval_count": 100,
                         "eval_count": 50, "total_duration": 1}
        if path.startswith("/api/ps"):
            return 200, {"models": []}
        return 404, {"error": "nope"}


class FakeCore(_Base):
    def __init__(self, ollama_url: str = "", p0: bool = False):
        super().__init__()
        self.ollama_url = ollama_url
        self.p0 = p0
        self.busy_on_acquire = False
        self.heartbeats = 0
        self.released: list[str] = []
        self.lease_seq = 0

    def handle(self, method, path, body):
        if path == "/v1/leases":
            leases = [{"lease_id": "L-p0", "module": "audio-engine", "protected_p0": True}] if self.p0 else []
            return 200, {"ok": True, "leases": leases}
        if path == "/v1/system/hardware":
            return 200, {"free_ram_mb": 4000, "total_ram_mb": 16000, "free_vram_mb": 5000}
        if path == "/v1/services":
            return 200, {"ok": True, "services": []}
        if path == "/v1/runtime/acquire":
            if self.busy_on_acquire:
                return 409, {"ok": False, "code": "busy_with_p0", "error": "busy"}
            self.lease_seq += 1
            return 200, {"ok": True, "lease_id": f"L{self.lease_seq}", "endpoint_url": self.ollama_url,
                         "execution_mode": "cpu_ram", "worker_pid": 0}
        if path == "/v1/runtime/heartbeat":
            self.heartbeats += 1
            if self.p0:
                return 409, {"ok": False, "code": "busy_with_p0", "error": "busy"}
            return 200, {"ok": True}
        if path == "/v1/runtime/release":
            self.released.append(body.get("lease_id"))
            return 200, {"ok": True}
        return 404, {"ok": False, "error": "unknown"}
