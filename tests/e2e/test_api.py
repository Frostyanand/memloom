import pytest

pytestmark = pytest.mark.e2e
DEV = "Portable_Agentic-dev-kit"


def open_stream(http, ns="dev/jarvis", **kw):
    r = http.req("POST", "/v1/streams", json={"namespace": ns, "kind": "coding_session", **kw})
    assert r.status_code == 200, r.text
    return r.json()["stream_id"]


def log(http, sid, role, content="", who=DEV, **kw):
    kind = kw.pop("kind", "tool_call" if role == "tool_call" else "tool_result" if role == "tool_result" else "message")
    r = http.req("POST", "/v1/events", who=who, json={"stream_id": sid, "role": role, "kind": kind,
                                                      "content": content, **kw})
    assert r.status_code == 202, r.text
    return r.json()["results"][0]


def test_health_open_and_auth_required(http):
    assert http.client.get("/health").json()["ok"] is True
    assert http.client.post("/v1/streams", json={"namespace": "dev/x", "kind": "generic"}).status_code == 401
    assert http.client.get("/v1/stats", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert "X-Memfab-Request-Id" in http.client.get("/health").headers


def test_non_loopback_host_rejected(http):
    r = http.client.get("/health", headers={"Host": "evil.example.com"})
    assert r.status_code == 403


def test_full_resume_flow(http):
    t = http.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Memory phase 1", "task_id": "tk_P1",
                                            "intent": "Build ingest", "plan": ["schema", "ingest", "tap"]}).json()
    assert t["current_step"] == "s1"
    sid = open_stream(http, task_id="tk_P1")
    log(http, sid, "user", "Build the ingest path. Durability before features.")
    log(http, sid, "tool_call", meta={"tool_name": "edit", "args": {"file_path": "memfab/ingest/pipeline.py"},
                                      "git_head": "a1b2c3"})
    log(http, sid, "tool_call", meta={"tool_name": "shell", "args": {"command": "pytest tests/test_tap.py"}})
    log(http, sid, "tool_result", "FAILED test_tap.py::test_truncated\nAssertionError: x", meta={"tool_name": "shell", "exit_code": 1})
    r = http.req("PATCH", "/v1/tasks/tk_P1", json={"ops": [{"op": "complete_plan_step", "step_id": "s1"},
                                                          {"op": "add_user_priority", "text": "durability before features"},
                                                          {"op": "add_next_step", "text": "handle truncated lines"}]})
    assert r.json()["current_step"] == "s2"
    ctx = http.req("POST", "/v1/context", json={"intent": "resume_task", "task_id": "tk_P1", "stream_id": sid}).json()
    text = ctx["packet_text"]
    assert "[TASK tk_P1 · Memory phase 1 · status in_progress · step 2/3 \"ingest\"]" in text
    assert "s1 ✓ schema | s2 ▶ ingest | s3 ○ tap" in text
    assert "[UNRESOLVED ERRORS]" in text and "AssertionError: x" in text
    assert "memfab/ingest/pipeline.py (modified @a1b2c3)" in text
    assert "[PREAMBLE]" in text and "Durability before features" in text
    assert "[RULES]" in text and "[RECENT]" in text
    assert "durability before features" in text and "handle truncated lines" in text
    assert ctx["info"]["tokens"] <= 2500


def test_context_respects_budget(http):
    http.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "T", "task_id": "tk_B", "plan": ["a"]})
    sid = open_stream(http, task_id="tk_B")
    for i in range(60):
        log(http, sid, "assistant", f"long message number {i} " + "word " * 80)
        log(http, sid, "tool_call", meta={"tool_name": "write", "args": {"path": f"src/file_{i}.py"}})
    for budget in (200, 400, 1000):
        c = http.req("POST", "/v1/context", json={"intent": "resume_task", "task_id": "tk_B", "budget": budget}).json()
        assert c["info"]["tokens"] <= budget * 0.9 + 1, (budget, c["info"])
        assert "[TASK tk_B" in c["packet_text"]


def test_recall_and_expand_raw(http):
    sid = open_stream(http)
    big = "alpha\n" * 3000 + "needle-token-zeta\n" + "omega\n" * 10
    res = log(http, sid, "tool_result", big, meta={"tool_name": "shell", "exit_code": 0})
    log(http, sid, "user", "We decided to use SQLite WAL for the memory store.")
    r = http.req("POST", "/v1/recall", json={"query": "what did we decide about the SQLite store?"}).json()
    assert "SQLite WAL" in r["packet_text"] and r["items"][0]["namespace"] == "dev/jarvis"
    short = r["items"][0]["mem_id"][-8:]
    e = http.req("GET", f"/v1/memories/ev:{short}", params={"depth": "raw"}).json()
    assert "SQLite WAL" in e["raw"]["content"]
    full = http.req("GET", f"/v1/memories/{res['event_id']}", params={"depth": "raw"}).json()
    assert "needle-token-zeta" in full["raw"]["content"]  # full blob content recovered


def test_acl_isolation(http):
    sid = open_stream(http, ns="dev/jarvis")
    log(http, sid, "user", "private project detail zebra")
    # audio-engine cannot read dev/*, cannot write dev/*
    r = http.req("POST", "/v1/streams", who="audio-engine", json={"namespace": "dev/jarvis", "kind": "generic"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "scope_denied"
    r = http.req("POST", "/v1/recall", who="audio-engine", json={"query": "zebra"}).json()
    assert r["items"] == []
    assert http.req("GET", "/v1/tasks", who="audio-engine").json()["tasks"] == []
    # dev-kit cannot touch buddy or life
    for ns in ("buddy", "life"):
        assert http.req("POST", "/v1/streams", json={"namespace": ns, "kind": "chat"}).status_code == 403
    # non-admin cannot read stats or issue clients
    assert http.req("GET", "/v1/stats").status_code == 403
    assert http.req("POST", "/v1/admin/clients", json={"client_id": "x"}).status_code == 403
    # events into someone else's stream
    r = http.req("POST", "/v1/events", who="audio-engine", json={"stream_id": sid, "role": "user", "content": "x"})
    assert r.status_code == 403
    # master can read dev namespace; stats works for ui
    assert http.req("POST", "/v1/recall", who="master", json={"query": "zebra"}).json()["items"]
    assert http.req("GET", "/v1/stats", who="ui").json()["counts"]["event_index"] >= 1


def test_buddy_namespace_not_yet_available(http):
    r = http.req("POST", "/v1/streams", who="buddy", json={"namespace": "buddy", "kind": "chat"})
    assert r.status_code == 423 and r.json()["error"]["code"] == "vault_locked"


def test_routine_cycle_over_http(http):
    http.req("POST", "/v1/routines", who="master", json={"routine_id": "morning-triage", "title": "Triage",
                                                         "global_instructions": "Triage new issues."})
    # scheduler is not user facing: cannot set instructions
    assert http.req("POST", "/v1/routines", who="scheduler", json={"routine_id": "morning-triage",
                                                                 "global_instructions": "evil"}).status_code == 403
    for day in range(1, 4):
        run = http.req("POST", "/v1/routines/morning-triage/runs", who="scheduler", json={}).json()
        assert "Triage new issues." in run["packet"]
        if day == 1:
            assert "first run" in run["packet"] and "{}" in run["packet"]
        else:
            assert f'"last_issue_id": {4400 + day - 1}' in run["packet"]
            assert "#41 awaiting owner reply" in run["packet"]
        log(http, run["stream_id"], "assistant", f"processed day {day}", who="scheduler")
        f = http.req("POST", f"/v1/routines/morning-triage/runs/{run['stream_id']}/finish", who="scheduler",
                     json={"status": "ok", "cursor": {"last_issue_id": 4400 + day},
                           "carry_over": [{"text": "#41 awaiting owner reply"}]})
        assert f.json()["ok"]
    r = http.req("GET", "/v1/routines/morning-triage", who="master").json()
    assert r["run_count"] == 3 and r["cursor"] == {"last_issue_id": 4403}


def test_handoff_between_modules(http):
    http.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Handoff me", "task_id": "tk_H", "plan": ["x"]})
    sid = open_stream(http, task_id="tk_H")
    log(http, sid, "tool_call", meta={"tool_name": "write", "args": {"path": "a.py"}})
    h = http.req("POST", "/v1/tasks/tk_H/handoff", json={"to_module": "cli-bridge", "note": "continue"}).json()
    assert "[TASK tk_H" in h["packet"] and "a.py" in h["packet"]
    got = http.req("GET", f"/v1/handoffs/{h['handoff_id']}", who="cli-bridge").json()
    assert got["to_module"] == "cli-bridge" and got["packet_text"] == h["packet"]
    cp = http.req("POST", "/v1/tasks/tk_H/checkpoint", json={"stream_id": sid, "note": "mid", "next_step": "verify"}).json()
    assert "verify" in cp["packet"]


def test_master_brief(http):
    http.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Brief me", "task_id": "tk_M", "plan": ["a", "b"]})
    http.req("POST", "/v1/routines", who="master", json={"routine_id": "nightly", "title": "Nightly"})
    b = http.req("POST", "/v1/context", who="master", json={"intent": "master_brief"}).json()["packet_text"]
    assert "Brief me" in b and "Nightly" in b
    # dev-kit's brief does not list routines it cannot read
    b2 = http.req("POST", "/v1/context", json={"intent": "master_brief"}).json()["packet_text"]
    assert "Nightly" not in b2 and "Brief me" in b2


def test_admin_issue_and_revoke_client(http):
    r = http.req("POST", "/v1/admin/clients", who="ui", json={"client_id": "newmod", "read": ["agent/newmod"],
                                                              "write": ["agent/newmod"]})
    tok = r.json()["token"]
    h = {"Authorization": f"Bearer {tok}"}
    ok = http.client.post("/v1/streams", headers=h, json={"namespace": "agent/newmod", "kind": "generic"})
    assert ok.status_code == 200
    assert http.client.post("/v1/streams", headers=h, json={"namespace": "dev/x", "kind": "generic"}).status_code == 403
    http.req("DELETE", "/v1/admin/clients/newmod", who="ui")
    assert http.client.post("/v1/streams", headers=h, json={"namespace": "agent/newmod", "kind": "generic"}).status_code == 401


def test_views_and_backup(http):
    http.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "View me", "plan": ["one", "two"]})
    files = http.req("POST", "/v1/admin/views/render", who="ui").json()["files"]
    assert any(f.endswith("PLAN.md") for f in files)
    txt = open([f for f in files if f.endswith("PLAN.md")][0], encoding="utf-8").read()
    assert "generated by memory-fabric" in txt and "one" in txt
    b = http.req("POST", "/v1/admin/backup", who="ui").json()["path"]
    import os
    assert os.path.exists(b)


def test_openapi_requires_auth(http):
    assert http.client.get("/openapi.json").status_code == 401
    spec = http.req("GET", "/openapi.json").json()
    assert "/v1/events" in spec["paths"] and "/v1/context" in spec["paths"]
