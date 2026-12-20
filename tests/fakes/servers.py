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
        self.gpu_fraction = 1.0           # share of the model resident in VRAM (Gear 2 verification)
        self.loaded: str | None = None

    def handle(self, method, path, body):
        if path.startswith("/api/generate"):
            self.loaded = body.get("model")
            return 200, {"model": self.loaded, "done": True}
        if path.startswith("/api/chat"):
            self.loaded = body.get("model") or self.loaded
            if self.delay:
                time.sleep(self.delay)
            res = self.script(body.get("messages"), body)
            if isinstance(res, Exception):
                return 500, {"error": str(res)}
            content = res if isinstance(res, str) else json.dumps(res)
            return 200, {"message": {"role": "assistant", "content": content}, "prompt_eval_count": 100,
                         "eval_count": 50, "total_duration": 1}
        if path.startswith("/api/ps"):
            if not self.loaded:
                return 200, {"models": []}
            size = 4_000_000_000
            return 200, {"models": [{"name": self.loaded, "model": self.loaded, "size": size,
                                     "size_vram": int(size * self.gpu_fraction)}]}
        return 404, {"error": "nope"}


class FakeCore(_Base):
    def __init__(self, ollama_url: str = "", p0: bool = False):
        super().__init__()
        self.ollama_url = ollama_url
        self.p0 = p0
        self.busy_on_acquire = False
        self.heartbeats = 0
        self.released: list[str] = []
        self.release_times: list[float] = []
        self.lease_seq = 0
        self.other_leases: list[dict] = []        # non-memory, non-P0 leases (e.g. image-gen)
        self.active_requests: dict[str, int] = {}
        self.free_vram_mb = 5600
        self.acquired: dict[str, dict] = {}       # lease_id -> acquire body (live leases of memory-fabric)
        self.gpu_pct: float | None = None         # reported in the acquire response when set
        self.acquire_error: tuple[int, dict] | None = None

    def handle(self, method, path, body):
        if path == "/v1/leases":
            leases = [{"lease_id": "L-p0", "module": "audio-engine", "protected_p0": True}] if self.p0 else []
            leases += list(self.other_leases)
            for lid, b in self.acquired.items():
                leases.append({"lease_id": lid, "module": "memory-fabric", "protected_p0": False,
                               "actual_vram_mb": 0, "vram_est_mb": 0 if b.get("runtime_preference") == "cpu_ram" else 4800,
                               "execution_mode": "cpu_ram" if b.get("runtime_preference") == "cpu_ram" else "gpu"})
            return 200, {"ok": True, "leases": leases}
        if path == "/v1/system/hardware":
            return 200, {"free_ram_mb": 4000, "total_ram_mb": 16000, "free_vram_mb": self.free_vram_mb}
        if path.split("?", 1)[0] == "/v1/services":
            return 200, {"ok": True, "services": [{"module": m, "active_requests": n} for m, n in self.active_requests.items()]}
        if path == "/v1/runtime/acquire":
            if self.busy_on_acquire:
                return 409, {"ok": False, "code": "busy_with_p0", "error": "busy"}
            if self.acquire_error:
                return self.acquire_error
            self.lease_seq += 1
            lid = f"L{self.lease_seq}"
            self.acquired[lid] = body
            gpu = body.get("runtime_preference") != "cpu_ram"
            out = {"ok": True, "lease_id": lid, "endpoint_url": self.ollama_url,
                   "execution_mode": "gpu" if gpu else "cpu_ram", "worker_pid": 0}
            if gpu and self.gpu_pct is not None:
                out["gpu_pct"] = self.gpu_pct
            return 200, out
        if path == "/v1/runtime/heartbeat":
            self.heartbeats += 1
            if self.p0:
                return 409, {"ok": False, "code": "busy_with_p0", "error": "busy"}
            return 200, {"ok": True}
        if path == "/v1/runtime/release":
            self.released.append(body.get("lease_id"))
            self.release_times.append(time.monotonic())
            self.acquired.pop(body.get("lease_id"), None)
            return 200, {"ok": True}
        return 404, {"ok": False, "error": "unknown"}


class FakeCloudRouter(_Base):
    """Cloud-router stand-in (plan 25.2): stores EVERY request body so tests can prove what left the device."""

    def __init__(self, script=None, missing_slugs: tuple[str, ...] = ()):
        super().__init__()
        self.script = script or (lambda msgs: {"noop": True, "stream_gist": "", "items": [], "ledger_ops": [],
                                                  "tag_proposals": []})
        self.bodies: list[dict] = []
        self.missing_slugs = set(missing_slugs)
        self.fence = False

    def handle(self, method, path, body):
        if method == "POST" and path.startswith("/route/"):
            slug = path.split("/route/", 1)[1]
            self.bodies.append(body)
            if slug in self.missing_slugs:
                return 404, {"error": "unknown route"}
            res = self.script(body.get("messages"))
            if isinstance(res, Exception):
                return 500, {"error": str(res)}
            content = res if isinstance(res, str) else json.dumps(res)
            if self.fence:
                content = "```json\n" + content + "\n```"
            return 200, {"model": "cloud-x", "choices": [{"message": {"role": "assistant", "content": content}}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        return 404, {"error": "nope"}

    def all_text(self) -> str:
        return json.dumps(self.bodies, ensure_ascii=False)
