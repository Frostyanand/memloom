"""DUR (forced-kill durability) and ING (ingest latency) gates, plan 25.6. Real subprocess, real fsync."""
import http.client
import json
import os
import random
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time

import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.slow]
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEV = "Portable_Agentic-dev-kit"
TRIALS = int(os.environ.get("MEMFAB_DUR_TRIALS", "4"))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Server:
    def __init__(self, ws, port):
        self.ws, self.port, self.proc = str(ws), port, None

    def start(self):
        env = {**os.environ, "MEMFAB_WORKSPACE": self.ws, "PYTHONUTF8": "1"}
        env.pop("MEMFAB_SERVER__DURABILITY", None)  # default = fsync
        self.errlog = os.path.join(os.path.dirname(self.ws), "server.err.log")   # kept: a failed start must be explainable
        with open(self.errlog, "ab") as err:
            self.proc = subprocess.Popen([sys.executable, "-m", "memfab.cli", "serve", "--port", str(self.port)],
                                         cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=err)
        for _ in range(1200):
            if self.proc.poll() is not None:                 # the process died during startup: say why, at once
                break                          # 2 min: a loaded laptop (suite + live runs) can take 20+ s
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1)
                c.request("GET", "/health")
                if c.getresponse().status == 200:
                    return
            except (OSError, http.client.HTTPException):   # incl. a TCP self-connect echoing our own request line
                pass
            time.sleep(0.1)
        tail = open(self.errlog, "rb").read()[-3000:].decode("utf-8", "replace")
        raise RuntimeError(f"server did not start (exit={self.proc.poll()}): {tail}")

    def kill(self):
        self.proc.kill()
        self.proc.wait(10)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)


def token(ws):
    return open(os.path.join(ws, "clients", f"{DEV}.token"), encoding="utf-8").read().strip()


def post(conn, tok, path, body):
    conn.request("POST", path, body=json.dumps(body), headers={"Authorization": f"Bearer {tok}",
                                                               "Content-Type": "application/json"})
    r = conn.getresponse()
    data = r.read()
    return r.status, json.loads(data) if data else {}


def test_ingest_latency_gate(tmp_path):
    srv = Server(tmp_path / "ws", free_port())
    srv.start()
    try:
        tok = token(srv.ws)
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        st, s = post(c, tok, "/v1/streams", {"namespace": "dev/lat", "kind": "coding_session"})
        sid = s["stream_id"]
        for i in range(30):  # warm up
            post(c, tok, "/v1/events", {"stream_id": sid, "role": "user", "content": f"w{i}"})
        lat = []
        for i in range(400):
            t0 = time.perf_counter()
            status, _ = post(c, tok, "/v1/events", {"stream_id": sid, "role": "assistant", "kind": "message",
                                                    "content": f"measure {i} " + "lorem ipsum " * 30, "idem_key": f"l{i}"})
            lat.append((time.perf_counter() - t0) * 1000)
            assert status == 202
        lat.sort()
        p50, p95, p99 = statistics.median(lat), lat[int(len(lat) * .95)], lat[int(len(lat) * .99)]
        print(f"\nING latency ms p50={p50:.1f} p95={p95:.1f} p99={p99:.1f} max={lat[-1]:.1f}")
        assert p95 < 20 and p99 < 50, (p50, p95, p99)
    finally:
        srv.stop()


def test_forced_kill_loses_no_acked_events(tmp_path):
    ws = tmp_path / "ws"
    srv = Server(ws, free_port())
    srv.start()
    tok = token(srv.ws)
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    _, s = post(c, tok, "/v1/streams", {"namespace": "dev/dur", "kind": "coding_session", "task_id": "tk_dur"})
    sid = s["stream_id"]
    acked: set[str] = set()
    n = 0
    try:
        for trial in range(TRIALS):
            stop = threading.Event()
            lock = threading.Lock()

            def burst(tid):
                nonlocal n
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
                while not stop.is_set():
                    with lock:
                        n += 1
                        k = f"dur-{n}"
                    try:
                        status, body = post(conn, tok, "/v1/events", {
                            "stream_id": sid, "role": "tool_call", "kind": "tool_call", "idem_key": k,
                            "content": "", "meta": {"tool_name": "write", "args": {"path": f"f{n}.py"}}})
                        if status == 202 and body["results"][0]["status"] in ("stored", "duplicate"):
                            with lock:
                                acked.add(k)
                    except (OSError, http.client.HTTPException, ValueError):
                        return

            threads = [threading.Thread(target=burst, args=(i,), daemon=True) for i in range(4)]
            [t.start() for t in threads]
            time.sleep(random.uniform(0.4, 1.5))
            srv.kill()  # TerminateProcess: no shutdown hooks, no flush
            stop.set()
            [t.join(5) for t in threads]
            srv.start()  # recovery runs in MemoryService.__init__
            conn = sqlite3.connect(f"file:{ws.as_posix()}/memory.db?mode=ro", uri=True)
            rows = conn.execute("SELECT idem_key, COUNT(*) FROM event_index WHERE idem_key LIKE 'dur-%' "
                                "GROUP BY idem_key").fetchall()
            present = {k: c_ for k, c_ in rows}
            conn.close()
            missing = acked - set(present)
            dups = {k: v for k, v in present.items() if v > 1}
            arts = sqlite3.connect(f"file:{ws.as_posix()}/memory.db?mode=ro", uri=True).execute(
                "SELECT COUNT(*) FROM artifact").fetchone()[0]
            print(f"\ntrial {trial}: acked={len(acked)} indexed={len(present)} missing={len(missing)} dups={len(dups)} artifacts={arts}")
            assert not missing, f"acked events lost: {sorted(missing)[:5]}"
            assert not dups, f"duplicates after recovery: {list(dups)[:5]}"
            assert arts >= len(present)  # ledger rows were rebuilt for recovered events too
            # the stream must still accept events with consecutive seq after recovery
            c2 = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
            st, body = post(c2, tok, "/v1/events", {"stream_id": sid, "role": "user", "content": "after", "idem_key": f"after-{trial}"})
            assert st == 202
    finally:
        srv.stop()
