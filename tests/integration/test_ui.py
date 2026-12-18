"""Owner UI backend: one-time-code login, cookie session, CSRF, data routes, XSS-safe shell."""
import re
import time

import pytest

from memfab import timeutil
from memfab.api import ui as uimod
from memfab.observer.schema import SUBTYPE_TYPE
from memfab.store import memory as M
from tests.conftest import Http
from tests.integration.test_retrieval import seed


@pytest.fixture
def h(tmp_path, frozen_clock):
    x = Http(tmp_path)
    x.clock = frozen_clock
    yield x
    x.close()


def login(h):
    code = h.svc.db.write(uimod.issue_code)
    r = h.client.get(f"/ui/login?code={code}", follow_redirects=False)
    assert r.status_code == 303, r.text
    return code, r


def test_ui_shell_is_served_without_data(h):
    for path, ct in (("/ui/", "text/html"), ("/ui/app.js", "javascript"), ("/ui/style.css", "text/css")):
        r = h.client.get(path)
        assert r.status_code == 200 and ct in r.headers["content-type"] and r.headers["cache-control"] == "no-store"
    js = h.client.get("/ui/app.js").text
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "eval(" not in js     # untrusted text stays text


def test_data_requires_session(h):
    assert h.client.get("/ui/api/me").status_code == 401
    assert h.client.get("/ui/api/search?q=x").status_code == 401
    # a normal API bearer token does not unlock the UI API
    assert h.req("GET", "/ui/api/me").status_code == 401


def test_one_time_code_single_use_and_expiry(h):
    code, r = login(h)
    assert r.headers["location"] == "/ui/"
    cookies = r.headers.get_list("set-cookie")
    sess = next(c for c in cookies if c.startswith("memfab_session="))
    assert "HttpOnly" in sess and "SameSite=strict" in sess.replace("Strict", "strict")
    assert not any("HttpOnly" in c for c in cookies if c.startswith("memfab_csrf="))
    again = h.client.get(f"/ui/login?code={code}", follow_redirects=False)
    assert again.status_code == 401                                          # single use
    assert h.client.get("/ui/login?code=nope", follow_redirects=False).status_code == 401
    assert h.client.get("/ui/login", follow_redirects=False).status_code == 401
    old = h.svc.db.write(uimod.issue_code)
    h.clock.advance(seconds=61)
    assert h.client.get(f"/ui/login?code={old}", follow_redirects=False).status_code == 401   # expired
    # codes are stored hashed
    assert not h.svc.db.query("SELECT 1 FROM kv WHERE k LIKE '%' || ? || '%'", (old,))


def test_session_reads_and_csrf_on_writes(h):
    login(h)
    assert h.client.get("/ui/api/me").json() == {"ok": True}
    assert h.client.post("/ui/api/logout").status_code == 403           # missing CSRF header
    assert h.client.post("/ui/api/logout", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    tok = h.client.cookies.get("memfab_csrf")
    assert h.client.post("/ui/api/logout", headers={"X-CSRF-Token": tok, "Origin": "http://evil.example"}).status_code == 403
    assert h.client.post("/ui/api/logout", headers={"X-CSRF-Token": tok}).status_code == 200
    assert h.client.get("/ui/api/me").status_code == 401                # session destroyed server-side


def test_session_expires(h):
    login(h)
    assert h.client.get("/ui/api/me").status_code == 200
    h.clock.advance(hours=13)
    assert h.client.get("/ui/api/me").status_code == 401


def test_search_timeline_tasks_health_pages_show_all_scopes(h):
    seed(h, "Decided to use SQLite with a single writer thread for the storage layer.", verbatim="use SQLite")
    seed(h, "The user has an anatomy exam next Tuesday.", ns="life", subtype="commitment", trust="S0", importance=0.9)
    seed(h, "Decided to keep tabs <script>alert(1)</script> in the formatter.", subtype="decision")
    h.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Build exporter", "task_id": "tk_u", "plan": ["a", "b"]})
    login(h)
    c = h.client
    r = c.get("/ui/api/search", params={"q": "storage layer SQLite writer"}).json()
    assert r["items"][0]["text"].startswith("Decided to use SQLite") and r["items"][0]["score"] > 0
    life = c.get("/ui/api/search", params={"q": "anatomy exam"}).json()                    # the owner sees life
    assert life["items"] and life["items"][0]["namespace"] == "life"
    ns = c.get("/ui/api/search", params={"namespace": "life"}).json()
    assert [i["namespace"] for i in ns["items"]] == ["life"]
    flt = c.get("/ui/api/search", params={"subtype": "commitment", "trust": "S0"}).json()
    assert len(flt["items"]) == 1
    assert c.get("/ui/api/search", params={"status": "superseded"}).json()["items"] == []
    tl = c.get("/ui/api/timeline", params={"days": 7}).json()
    assert tl["days"] and sum(len(d["items"]) for d in tl["days"]) == 3
    tasks = c.get("/ui/api/tasks").json()["tasks"]
    assert [t["task_id"] for t in tasks] == ["tk_u"]
    t = c.get("/ui/api/tasks/tk_u").json()
    assert t["title"] == "Build exporter" and t["handoffs"] == []
    assert c.get("/ui/api/tasks/tk_nope").status_code == 404
    hz = c.get("/ui/api/health").json()
    assert hz["counts"]["memory"] == 3 and "health" in hz
    nsl = c.get("/ui/api/namespaces").json()["namespaces"]
    assert {"namespace": "life", "items": 1} in nsl
    item = c.get("/ui/api/memory/" + r["items"][0]["mem_id"][-8:], params={"depth": "versions"}).json()
    assert item["versions"][0]["mem_id"] == r["items"][0]["mem_id"]
    # hostile text is returned as data (JSON), never interpreted by the API
    x = c.get("/ui/api/search", params={"q": "tabs formatter"}).json()
    assert "<script>" in x["items"][0]["text"]


def test_ui_disabled_by_config(tmp_path, frozen_clock):
    x = Http(tmp_path, env={"MEMFAB_UI__ENABLED": "false"})
    try:
        code = x.svc.db.write(uimod.issue_code)
        assert x.client.get(f"/ui/login?code={code}", follow_redirects=False).status_code == 404
    finally:
        x.close()
