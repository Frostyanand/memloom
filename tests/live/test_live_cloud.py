"""Gear 3 against the REAL cloud router, with a recording tap in between so the payloads that leave can be inspected."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from memfab import auth, paths
from memfab.sched import core_client as cc
from memfab.sched.cloud import resolve_router_url
from memfab.sched.worker import ApiClient, Worker
from tests.live.conftest import CORE_URL
from tests.live.test_live_core import record

pytestmark = pytest.mark.live


class TapProxy:
    """Forwards to the real router and keeps every request body it forwarded."""

    def __init__(self, target: str):
        self.target, self.bodies, self.paths = target.rstrip("/"), [], []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                outer.bodies.append(raw.decode("utf-8", "replace"))
                outer.paths.append(self.path)
                try:
                    r = httpx.post(outer.target + self.path, content=raw, headers={"Content-Type": "application/json"}, timeout=170)
                    code, data = r.status_code, r.content
                except httpx.HTTPError as e:
                    code, data = 502, json.dumps({"error": str(e)}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


SENT = {"personal": "SENTINEL-PERSONAL-grandmother-hospital", "secret": "SENTINEL-SECRET-token-xyz",
        "private": "SENTINEL-PRIVATE-diary-entry"}


def stream(lv, client, ns, text, kind="coding_session"):
    sid = lv.svc.open_stream(client, {"namespace": ns, "kind": kind, "title": "t"})["stream_id"]
    lv.svc.log_events(client, {"events": [{"stream_id": sid, "role": "user", "content": text},
                                          {"stream_id": sid, "role": "assistant", "content": "Understood, noted."}]})
    lv.svc.close_stream(client, sid)
    return sid


def test_priv_real_router_only_the_normal_stream_leaves_the_device(live_svc):
    lv = live_svc
    real = resolve_router_url("auto", paths.resolve().fabric_root)
    tap = TapProxy(real)
    lv.svc.cfg.cloud.router_url = tap.url
    lv.svc.cfg.cloud.timeout_sec = 170
    c = auth.Client("master", ["*"], ["*"], user_facing=True, can_admin=True)
    stream(lv, c, "dev/jarvis", "Decision: the exporter will write CSV files only, and the build must stay under 200 MB of RAM.")
    stream(lv, c, "life", f"{SENT['personal']} is why I was so stressed this week.", kind="chat")
    stream(lv, c, "dev/jarvis", f"deploy with api_key = sk_live_{SENT['secret']}1234567890")
    sp = stream(lv, c, "dev/jarvis", f"{SENT['private']} should stay home")
    lv.svc.db.write(lambda cn: cn.execute("UPDATE event_index SET privacy='private' WHERE stream_id=?", (sp,)))
    lv.svc.db.write(lambda cn: cn.execute("UPDATE job SET min_gear=3, max_gear=3"))      # worst case: every job wants the cloud
    lv.svc.scheduler.state["gears"] = [3]
    api = ApiClient(lv.url, lv.svc.first_run_tokens["worker"])
    w = Worker(api, cc.CoreClient(CORE_URL), lv.svc.cfg, gears=(3,))
    outs = []
    t0 = time.time()
    for _ in range(12):
        o = w.run_once()
        outs.append(o.state)
        if o.state == "idle":
            break
    blob = "\n".join(tap.bodies)
    egress = [json.loads(x) for x in (lv.svc.paths.logs_dir / "egress.log").read_text(encoding="utf-8").splitlines()]
    items = [r["text"] for r in lv.svc.db.query("SELECT text FROM memory")]
    record("priv_real_router", seconds=round(time.time() - t0, 1), outcomes=outs, requests_that_left=len(tap.bodies),
           egress_decisions=[(e["decision"], e["reason"]) for e in egress], items=items)
    tap.stop()
    api.close()
    for s in SENT.values():
        assert s not in blob, s
    assert "sk_live" not in blob
    assert len(tap.bodies) >= 1 and "CSV" in blob                      # the normal stream really did go to the real router
    assert all(p.startswith("/route/") for p in tap.paths)
    decisions = [e["decision"] for e in egress]
    # normal + redacted-secret streams are allowed (a real upstream 504 makes the worker retry, which is checked again);
    # the private stream is denied exactly once; the personal stream never reaches the gate at all
    assert decisions.count("allow") >= 2 and decisions.count("deny") == 1
    assert tap.paths.count("/route/chat") == decisions.count("allow")                 # one real request per approved payload
    assert tap.paths.count("/route/memory_extract") <= 1                              # a 404 slug is memoised, not retried
    assert any("CSV" in t or "200 MB" in t for t in items)             # the real cloud model's output passed the gate
    # nothing for the personal / secret / private streams was approved
    assert not any(SENT[k] in t for k in SENT for t in items)
