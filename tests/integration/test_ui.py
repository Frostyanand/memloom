"""Owner UI backend: one-time-code login, cookie session, CSRF, data routes, XSS-safe shell."""
import json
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


# ---------------------------------------------------------------------------------- Phase 6: owner control routes
def ui(h):
    login(h)
    csrf = h.client.cookies.get("memfab_csrf")
    return {"X-CSRF-Token": csrf}


def test_control_routes_need_session_and_csrf(h):
    for method, path in (("GET", "/ui/api/review"), ("GET", "/ui/api/blocks"), ("GET", "/ui/api/tags"), ("GET", "/ui/api/entities"),
                         ("GET", "/ui/api/routines"), ("GET", "/ui/api/privacy"), ("GET", "/ui/api/evals"),
                         ("POST", "/ui/api/reindex"), ("DELETE", "/ui/api/memory/mem_x?confirm=erase")):
        assert h.client.request(method, path).status_code == 401, path
    hdr = ui(h)
    assert h.client.post("/ui/api/reindex").status_code == 403           # session but no CSRF header
    assert h.client.post("/ui/api/reindex", headers=hdr).status_code == 200


def test_review_queue_accept_reject_and_dismiss(h):
    hdr = ui(h)
    a = seed(h, "The user prefers tabs over spaces in all code.", subtype="preference", status="tentative")
    b = seed(h, "The user prefers dark mode in every editor window.", subtype="preference", status="disputed")
    h.svc.db.write(lambda c: M.add_review(c, "tentative", [a], "tentative preference"))
    h.svc.db.write(lambda c: M.add_review(c, "disputed", [b], "disputed preference"))
    r = h.client.get("/ui/api/review").json()
    assert {x["kind"] for x in r["review"]} == {"tentative", "disputed"} and len(r["disputed"]) == 1
    rid = {x["kind"]: x["review_id"] for x in r["review"]}
    assert h.client.post(f"/ui/api/review/{rid['tentative']}", json={"action": "accept"}, headers=hdr).json()["status"] == "accepted"
    assert h.svc.db.query_one("SELECT status FROM memory WHERE mem_id=?", (a,))["status"] == "active"
    assert h.client.post(f"/ui/api/review/{rid['disputed']}", json={"action": "reject"}, headers=hdr).json()["effects"]
    assert h.svc.db.query_one("SELECT status FROM memory WHERE mem_id=?", (b,))["status"] == "suppressed"
    assert h.client.get("/ui/api/review").json()["review"] == []
    assert h.client.post("/ui/api/review/nope", json={"action": "accept"}, headers=hdr).status_code == 404
    assert h.client.post(f"/ui/api/review/{rid['tentative']}", json={"action": "bogus"}, headers=hdr).status_code == 400


def test_run_diff_and_revert_through_the_ui(h):
    from memfab.sleep.guards import RunCtx
    hdr = ui(h)
    run_id = "run_uitest"
    h.svc.db.write(lambda c: c.execute("INSERT INTO run(run_id, kind, started_at, status) VALUES (?, 'sleep', ?, 'committed')", (run_id, timeutil.now_iso())))
    ctx = RunCtx(run_id, h.svc.cfg, job="dedupe")
    h.svc.db.write(lambda c: ctx.new_item(c, namespace="dev/x", type="fact", subtype="decision", text="Sleep made this one item up.", importance=0.5,
                                          trust="S2", privacy="normal", source_module="sleep", extractor="sleep:test"))
    d = h.client.get(f"/ui/api/runs/{run_id}/diff").json()
    assert any(x["tbl"] == "memory" and x["op"] == "insert" for x in d["counts"]) and d["sample"][0]["after"] == "Sleep made this one item up."
    assert h.client.post(f"/ui/api/runs/{run_id}/revert", headers=hdr).status_code == 200
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text LIKE 'Sleep made%'")["c"] == 0
    assert h.client.get("/ui/api/runs/run_nope/diff").status_code == 404


def test_blocks_are_versioned_and_locked_blocks_are_owner_editable(h):
    hdr = ui(h)
    b = h.client.get("/ui/api/blocks").json()["blocks"]
    rules = next(x for x in b if x["label"] == "user_rules")
    assert rules["locked"]
    r = h.client.put(f"/ui/api/blocks/{rules['block_id']}", json={"text": "Always answer in British English."}, headers=hdr)
    assert r.status_code == 200 and r.json()["version"] == rules["version"] + 1
    hist = h.client.get(f"/ui/api/blocks/{rules['block_id']}/history").json()["history"]
    assert hist[0]["text"] == "Always answer in British English." and hist[0]["updated_by"] == "ui"
    assert h.req("PUT", f"/v1/blocks/{rules['block_id']}", json={"text": "x"}).status_code == 403       # a module may not


def test_pin_suppress_closure_correct_and_erase_round_trip(h):
    hdr = ui(h)
    m = seed(h, "Decided to run backups at three in the morning daily.")
    assert h.client.post(f"/ui/api/memory/{m}/pin", headers=hdr).json()["tier"] == "pinned"
    assert any(p["mem_id"] == m for p in h.client.get("/ui/api/blocks").json()["pins"])
    assert h.client.post(f"/ui/api/memory/{m}/unpin", headers=hdr).json()["tier"] != "pinned"
    assert h.client.post(f"/ui/api/memory/{m}/suppress", headers=hdr).json()["status"] == "suppressed"
    assert h.client.post(f"/ui/api/memory/{m}/unsuppress", headers=hdr).json()["status"] == "active"
    rc = h.client.post(f"/ui/api/memory/{m}/closure", json={"closure_status": "resolved"}, headers=hdr)
    assert rc.status_code == 200 and rc.json()["closure_status"] == "resolved", rc.text
    new = h.client.post(f"/ui/api/memory/{m}/correct", json={"new_text": "Decided to run backups at four in the morning daily."}, headers=hdr).json()["mem_id"]
    pv = h.client.get(f"/ui/api/memory/{new}/erase-preview").json()
    assert pv["items"] == 2 and "text" not in json.dumps(pv).lower()
    assert h.client.delete(f"/ui/api/memory/{new}", headers=hdr).status_code == 400                  # needs confirm=erase
    r = h.client.delete(f"/ui/api/memory/{new}?confirm=erase", headers=hdr)
    assert r.status_code == 200 and set(r.json()["erased"]) == {m, new}
    assert h.client.get(f"/ui/api/memory/{new}").status_code == 404


def test_tags_accept_merge_rename_and_entities_merge_edit(h):
    hdr = ui(h)
    m = seed(h, "Decided to use the proxy for local models always.", tags=None) if False else seed(h, "Decided to use the proxy for local models always.")
    h.svc.db.write(lambda c: tagstore_propose(c))
    tg = {t["tag"]: t for t in h.client.get("/ui/api/tags").json()["tags"]}
    assert tg["gpu-notes"]["status"] == "proposed"
    assert h.client.post("/ui/api/tags/gpu-notes/accept", headers=hdr).status_code == 200
    h.svc.db.write(lambda c: tagstore_propose(c, "vram-notes"))
    assert h.client.post("/ui/api/tags/vram-notes/merge", json={"into": "gpu-notes"}, headers=hdr).status_code == 200
    tags = {t["tag"]: t for t in h.client.get("/ui/api/tags").json()["tags"]}
    assert tags["vram-notes"]["status"] == "merged" and tags["vram-notes"]["merged_into"] == "gpu-notes"
    assert h.client.post("/ui/api/tags/gpu-notes/rename", json={"new_name": "gpu"}, headers=hdr).status_code == 200
    assert any(t["tag"] == "gpu" for t in h.client.get("/ui/api/tags").json()["tags"])
    e1 = h.svc.db.write(lambda c: M.resolve_entity(c, "dev/jarvis", "Ollama", "tool"))
    e2 = h.svc.db.write(lambda c: M.resolve_entity(c, "dev/jarvis", "Ollama server", "tool"))
    assert h.client.post(f"/ui/api/entities/{e2}/merge", json={"into": e1}, headers=hdr).status_code == 200
    ents = {e["entity_id"]: e for e in h.client.get("/ui/api/entities?q=ollama").json()["entities"]}
    assert e2 not in ents and "Ollama server" in ents[e1]["aliases"]
    assert h.client.post(f"/ui/api/entities/{e1}/edit", json={"alias": "ollama-local", "description": "local model runtime"}, headers=hdr).status_code == 200


def tagstore_propose(c, name="gpu-notes"):
    from memfab.store import tags as T
    T.seed_tags(c)
    parent = c.execute("SELECT tag FROM tag WHERE status='active' LIMIT 1").fetchone()["tag"]
    assert T.propose(c, name, parent, "d")


def test_routine_instructions_edit_and_privacy_page_and_bridge_toggle_persists(h):
    hdr = ui(h)
    from memfab.ledgers import routines as R
    h.svc.db.write(lambda c: R.create_routine(c, "rt-x", "Morning triage", "daily 08:00", None))
    assert h.client.put("/ui/api/routines/rt-x", json={"global_instructions": "Skip weekends."}, headers=hdr).status_code == 200
    assert h.client.get("/ui/api/routines").json()["routines"][0]["global_instructions"] == "Skip weekends."
    assert h.client.put("/ui/api/routines/rt_nope", json={"global_instructions": "x"}, headers=hdr).status_code == 404
    p = h.client.get("/ui/api/privacy").json()
    assert p["vault"]["state"] == "not_initialised" and p["bridge"]["enabled"] and {c["client_id"] for c in p["clients"]} >= {"buddy", "ui"}
    r = h.client.post("/ui/api/privacy/bridge", json={"module": "audio-engine", "enabled": False}, headers=hdr).json()
    assert r["modules"]["audio-engine"] is False
    h.client.post("/ui/api/privacy/bridge", json={"kind": "voice", "kind_enabled": False}, headers=hdr)
    h.svc.cfg.bridge.per_module_overrides, h.svc.cfg.bridge.source_kinds = {}, ["master", "voice"]
    h.svc._load_overrides()                                                                          # as after a restart
    assert h.svc.cfg.bridge.per_module_overrides == {"audio-engine": False} and "voice" not in h.svc.cfg.bridge.source_kinds


def test_privacy_vault_lock_unlock_revoke_and_egress_log(h):
    hdr = ui(h)
    h.svc.vault.init("correct horse battery staple")
    assert h.client.post("/ui/api/privacy/vault/lock", headers=hdr).json()["state"] == "locked"
    assert h.req("POST", "/v1/buddy/turn-context", who="buddy", json={"text": "hi"}).status_code == 423
    assert h.client.post("/ui/api/privacy/vault/unlock", headers=hdr).json()["state"] == "unlocked"
    (h.svc.paths.logs_dir).mkdir(parents=True, exist_ok=True)
    (h.svc.paths.logs_dir / "egress.log").write_text(json.dumps({"ts": "2026-01-01T00:00:00Z", "decision": "deny", "reason": "private"}) + "\n")
    assert h.client.get("/ui/api/privacy").json()["egress"][0]["decision"] == "deny"
    assert h.client.post("/ui/api/privacy/clients/cli-bridge/revoke", headers=hdr).status_code == 200
    assert h.req("POST", "/v1/recall", who="cli-bridge", json={"query": "x"}).status_code == 401
    assert h.client.post("/ui/api/privacy/clients/ui/revoke", headers=hdr).status_code == 400


def test_health_eval_run_and_reindex(h):
    hdr = ui(h)
    assert h.client.post("/ui/api/evals/run", json={"suites": ["XM"]}, headers=hdr).status_code == 400       # only cheap suites from the UI
    assert h.client.post("/ui/api/evals/run", json={"suites": ["ABS"]}, headers=hdr).json()["started"] == ["ABS"]
    for _ in range(120):
        time.sleep(1)
        r = h.client.get("/ui/api/evals").json()
        if not r["running"]:
            break
    assert any(x["suite"] == "ABS" for x in r["results"])
    assert "embedded" in h.client.post("/ui/api/reindex", headers=hdr).json()["main"]
