"""/v1/subscribe over a real socket: ACL filtering and the `scopes` narrowing parameter."""
import json
import threading
import time

import httpx
import pytest

from tests.conftest import Live


@pytest.fixture
def lv(tmp_path):
    x = Live(tmp_path)
    x.svc.cfg.worker.spawn = False
    yield x
    x.stop()


def listen(lv, token, scopes=None, seconds=3.0):
    got, ready = [], threading.Event()

    def run():
        params = {"scopes": scopes} if scopes else {}
        with httpx.stream("GET", lv.url + "/v1/subscribe", params=params, headers={"Authorization": f"Bearer {token}"},
                          timeout=30) as r:
            ev = None
            t0 = time.time()
            for line in r.iter_lines():
                if line.startswith("event:"):
                    ev = line.split(":", 1)[1].strip()
                elif line.startswith("data:") and ev:
                    if ev == "hello":
                        ready.set()
                    elif ev != "ping":
                        got.append(json.loads(line.split(":", 1)[1]))
                if time.time() - t0 > seconds:
                    break

    th = threading.Thread(target=run, daemon=True)
    th.start()
    assert ready.wait(5)
    return th, got


def test_scopes_param_narrows_and_acl_still_applies(lv):
    master = lv.svc.first_run_tokens["master"]
    post = lambda ns: httpx.post(lv.url + "/v1/tasks", json={"namespace": ns, "title": "t"}, headers={"Authorization": f"Bearer {master}"})
    th_all, all_ev = listen(lv, master)
    th_dev, dev_ev = listen(lv, master, scopes="dev/*")
    th_none, none_ev = listen(lv, lv.svc.first_run_tokens["Portable_Agentic-dev-kit"])      # may read dev/* only
    assert post("dev/alpha").status_code in (200, 201)
    assert post("ops/beta").status_code in (200, 201)
    for t in (th_all, th_dev, th_none):
        t.join(timeout=12)
    ns = lambda evs: sorted({e["namespace"] for e in evs if e.get("namespace")})
    assert ns(all_ev) == ["dev/alpha", "ops/beta"]
    assert ns(dev_ev) == ["dev/alpha"]                    # narrowed by ?scopes=
    assert ns(none_ev) == ["dev/alpha"]                   # a client without read access to ops/* never hears about it
