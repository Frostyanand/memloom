"""Real check of the dev-kit's C# proxy patch (MemFab logging): compile it, run it against a mock Ollama and a real memory
server, replay a multi-step agent conversation through it, and read back what memory recorded."""
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytestmark = [pytest.mark.e2e]
ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT.parent / "Portable_Agentic-dev-kit" / "scripts" / "src" / "OllamaToolProxy.cs"
CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
NEEDS = pytest.mark.skipif(not (SRC.is_file() and CSC.is_file()), reason="dev-kit proxy source or .NET Framework csc not available")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Upstream(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        Upstream.seen.append(json.loads(body or b"{}"))
        out = json.dumps({"id": "x", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                          "message": {"role": "assistant", "content": "ok"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        self.do_POST()

    def log_message(self, *a):
        pass


def wait_http(port, path="/health", tries=300):
    for _ in range(tries):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            c.request("GET", path)
            c.getresponse().read()
            return True
        except (OSError, http.client.HTTPException):
            time.sleep(0.1)
    return False


def chat(port, messages):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    body = {"model": "qwen3.5:4b", "stream": False, "messages": messages,
            "tools": [{"type": "function", "function": {"name": "shell", "description": "x", "parameters": {"type": "object"}}}]}
    c.request("POST", "/v1/chat/completions", body=json.dumps(body), headers={"Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, r.read()


SYSTEM = {"role": "system", "content": "You are a coding agent.\nWorking directory: C:\\work\\acme-app\nBe brief."}
U1 = {"role": "user", "content": "Add a retry to the uploader and run the tests."}
A1 = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "type": "function",
                                                         "function": {"name": "shell", "arguments": json.dumps({"command": "pytest -q"})}}]}
T1 = {"role": "tool", "tool_call_id": "call_1", "content": "2 failed, 10 passed"}
A2 = {"role": "assistant", "content": "Two tests fail; fixing the retry."}
U2 = {"role": "user", "content": "go ahead"}


@NEEDS
def test_proxy_logs_the_conversation_to_memory_and_survives_memory_being_down(tmp_path):
    exe = tmp_path / "proxy.exe"
    r = subprocess.run([str(CSC), "/nologo", "/target:exe", f"/out:{exe}", "/r:System.Web.Extensions.dll", str(SRC)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and exe.is_file(), r.stdout[-800:]

    ws = tmp_path / "ws"
    mem_port = free_port()
    env = {**os.environ, "MEMFAB_WORKSPACE": str(ws), "PYTHONUTF8": "1", "MEMFAB_NO_TAP": "1"}   # never read real job folders
    srv = subprocess.Popen([sys.executable, "-m", "memfab.cli", "serve", "--port", str(mem_port)], cwd=ROOT, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    up_port, proxy_port = free_port(), free_port()
    up = HTTPServer(("127.0.0.1", up_port), Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    proxy = None
    try:
        assert wait_http(mem_port), "memory server did not start"
        token_file = ws / "clients" / "Portable_Agentic-dev-kit.token"
        assert token_file.is_file()
        penv = {**os.environ, "MEMFAB_URL": f"http://127.0.0.1:{mem_port}", "MEMFAB_TOKEN_FILE": str(token_file)}
        proxy = subprocess.Popen([str(exe), "--port", str(proxy_port), "--upstream", f"http://127.0.0.1:{up_port}"], env=penv,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_http(proxy_port, "/api/version")

        for msgs in ([SYSTEM, U1], [SYSTEM, U1, A1, T1], [SYSTEM, U1, A1, T1, A2, U2], [SYSTEM, U1, A1, T1, A2, U2]):  # last: a repeat
            status, _ = chat(proxy_port, msgs)
            assert status == 200                                                  # the proxy still answers normally
        assert len([b for b in Upstream.seen if b.get("messages")]) == 4        # (the readiness probe is forwarded too)

        deadline = time.time() + 20
        rows = []
        while time.time() < deadline:
            con = sqlite3.connect(f"file:{(ws / 'memory.db').as_posix()}?mode=ro", uri=True)
            rows = con.execute("SELECT e.role, e.kind, e.idem_key, s.namespace, s.kind FROM event_index e JOIN stream s USING(stream_id) "
                               "ORDER BY e.seq").fetchall()
            n_cmd = con.execute("SELECT COUNT(*) FROM command_run").fetchone()[0]
            con.close()
            if len(rows) >= 6:
                break
            time.sleep(0.5)
        roles = [r[0] for r in rows]
        assert roles == ["user", "tool_call", "tool_result", "assistant", "user"], rows            # once each: the repeat added nothing
        assert {r[3] for r in rows} == {"dev/acme-app"} and {r[4] for r in rows} == {"coding_session"}
        assert n_cmd == 1                                                                           # the shell call reached the command ledger

        srv.kill()                                                                                 # memory is gone: the proxy must not care
        srv.wait(10)
        t0 = time.time()
        status, _ = chat(proxy_port, [SYSTEM, U1, A1, T1, A2, U2, {"role": "assistant", "content": "done"}, {"role": "user", "content": "thanks"}])
        assert status == 200 and time.time() - t0 < 3.0
    finally:
        for p in (proxy, srv):
            if p and p.poll() is None:
                p.kill()
        up.shutdown()
