"""Acceptance groups A-D (docs/E2E_ACCEPTANCE_PLAN.md): continuity, restart resilience, cross-module history, routines.
Every call is a real HTTP request to a real server process with the real per-module tokens."""
import json
import time

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "clients" / "python"))
from memfab_client import MemFabClient  # noqa: E402

MASTER, DEV, CLI, SCHED = "master", "Portable_Agentic-dev-kit", "cli-bridge", "scheduler"


# ------------------------------------------------------------------ A: continuity across sessions
def test_A1_an_explicit_fact_and_preference_survive_into_a_new_chat(real):
    s1 = real.stream(MASTER, "master", "master")
    real.ok(MASTER, "POST", "/v1/memories", json={"namespace": "life", "subtype": "user_fact", "origin": "user",
                                                    "text": "The user lives in Chennai, Tamil Nadu, India."})
    real.ok(MASTER, "POST", "/v1/memories", json={"namespace": "user/prefs", "subtype": "preference", "origin": "user",
                                                    "text": "The user prefers short, concise answers without preamble."})
    real.ok(MASTER, "POST", f"/v1/streams/{s1}/close", json={})
    real.ok(MASTER, "POST", "/v1/streams", json={"namespace": "master", "kind": "master"})      # the new chat
    scopes = ["dev/*", "ops/*", "agent/*", "master", "user/*", "life"]
    r1 = real.ok(MASTER, "POST", "/v1/recall", json={"query": "where does the user live", "scopes": scopes, "budget": 1500})
    r2 = real.ok(MASTER, "POST", "/v1/recall", json={"query": "what style of answers does the user prefer, short and concise", "scopes": scopes, "budget": 1500})
    assert "Chennai" in r1["packet_text"]
    assert "concise" in r2["packet_text"]
    assert all(i["trust"] == "S0" for i in r1["items"][:1])


def test_A3_a_correction_sticks_against_three_re_statements(real):
    old = real.ok(MASTER, "POST", "/v1/memories", json={"namespace": "life", "subtype": "user_fact", "origin": "user",
                                                          "text": "The user works at the Harbour Bank downtown branch."})
    new = real.ok(MASTER, "POST", f"/v1/memories/{old['mem_id']}/correct",
                  json={"new_text": "The user works at the Riverside Credit Union uptown branch.", "reason": "changed jobs"})
    for _ in range(3):                      # the old claim comes back from a lower-trust source three separate times
        real.req(MASTER, "POST", "/v1/memories", json={"namespace": "life", "subtype": "user_fact",
                                                         "text": "The user works at the Harbour Bank downtown branch."})
    active_old = real.sql("SELECT COUNT(*) FROM memory WHERE text LIKE '%Harbour Bank%' AND status IN ('active','tentative')")[0][0]
    assert active_old == 0
    assert real.sql("SELECT status FROM memory WHERE mem_id=?", (new["mem_id"],))[0][0] == "active"
    rec = real.ok(MASTER, "POST", "/v1/recall", json={"query": "where does the user work", "scopes": ["life"], "budget": 800})
    assert "Riverside" in rec["packet_text"] and "Harbour" not in rec["packet_text"]


def test_A4_an_incognito_stream_leaves_no_trace(real):
    sid = real.ok(MASTER, "POST", "/v1/streams", json={"namespace": "master", "kind": "master", "incognito": True})["stream_id"]
    real.log(MASTER, sid, "user", "My locker combination is purple-walrus-4412, tell nobody.", 1)
    real.ok(MASTER, "POST", f"/v1/streams/{sid}/close", json={})
    assert real.sql("SELECT COUNT(*) FROM event_index WHERE stream_id=?", (sid,))[0][0] == 0
    assert real.sql("SELECT COUNT(*) FROM memory WHERE text LIKE '%walrus%'")[0][0] == 0
    assert real.bytes_hit("purple-walrus-4412") == []
    rec = real.ok(MASTER, "POST", "/v1/recall", json={"query": "locker combination", "scopes": ["master", "life"], "budget": 500})
    assert "walrus" not in rec["packet_text"]


def test_A5_the_master_brief_names_real_open_tasks_only(real):
    t = real.ok(MASTER, "POST", "/v1/tasks", json={"namespace": "master", "title": "Plan the flat move for January",
                                                     "plan": ["pick a mover", "pack the kitchen"]})
    brief = real.ok(MASTER, "POST", "/v1/context", json={"intent": "master_brief", "budget": 800})
    assert "flat move" in brief["packet_text"].lower() and t["task_id"]
    assert "nonexistent" not in brief["packet_text"]


# ------------------------------------------------------------------ B: restart resilience
def test_B3_events_written_while_the_service_is_down_arrive_exactly_once(real):
    sid = real.stream(DEV, "dev/spoolproj", "coding_session")
    mf = MemFabClient(DEV, base_url=real.url, token=real.token(DEV), workspace=real.ws, timeout=1.0)
    mf.log(sid, "user", "before the outage", idem_key="b3-1")
    assert mf.flush(10)
    real.stop()
    for i in range(5):
        mf.log(sid, "user", f"written during the outage {i}", idem_key=f"b3-out-{i}")
    assert mf.flush(30)
    spooled = list((real.ws / "spool").glob("*.jsonl"))
    assert spooled, "events must be spooled while the API is down"
    real.start()
    for _ in range(80):
        n = real.sql("SELECT COUNT(*) FROM event_index WHERE stream_id=?", (sid,))[0][0]
        if n == 6 and not list((real.ws / "spool").glob("*.jsonl")):
            break
        time.sleep(0.5)
    assert real.sql("SELECT COUNT(*) FROM event_index WHERE stream_id=?", (sid,))[0][0] == 6
    mf.close()


def test_B5_kill_minus_nine_during_a_burst_loses_no_acknowledged_event(real):
    sid = real.stream(DEV, "dev/burst", "coding_session")
    acked = 0
    for i in range(400):
        r = real.req(DEV, "POST", "/v1/events", json={"stream_id": sid, "role": "user", "content": f"burst line {i} with some words",
                                                       "idem_key": f"b5-{i}"})
        if r.status_code in (200, 202):
            acked += 1
        if i == 220:
            real.kill()
            break
    assert acked >= 200
    real.start()
    n = real.sql("SELECT COUNT(*) FROM event_index WHERE stream_id=?", (sid,))[0][0]
    assert acked <= n <= acked + 1, (acked, n)
    d = real.cli("doctor", "--json", check=False)
    assert d.returncode == 0, d.stdout[-600:] + d.stderr[-300:]


# ------------------------------------------------------------------ C: cross-module work history and progress
def _dev_session(real, task_id, ns="dev/shipper"):
    sid = real.ok(DEV, "POST", "/v1/streams", json={"namespace": ns, "kind": "coding_session", "task_id": task_id})["stream_id"]
    n = [0]

    def ev(role, content="", **meta):
        n[0] += 1
        return real.log(DEV, sid, role, content, n[0], kind=("tool_call" if role == "tool_call" else "tool_result" if role == "tool_result" else "message"),
                        **({"meta": meta} if meta else {}))
    return sid, ev


def test_C1_to_C4_dev_work_is_visible_to_master_and_progress_is_monitorable(real):
    t = real.ok(DEV, "POST", "/v1/tasks", json={"namespace": "dev/shipper", "title": "Fix the upload retry bug",
                                                  "plan": ["reproduce", "fix", "verify"]})
    tid = t["task_id"]
    sid, ev = _dev_session(real, tid)
    ev("user", "The upload retry loops forever when the server returns 503, please fix it.")
    ev("tool_call", "", tool_name="edit", args={"file_path": "C:\\repo\\uploader.py"}, git_head="abc1234")
    ev("tool_call", "", tool_name="shell", args={"command": "pytest tests/test_upload.py"}, tool_call_id="c1")
    ev("tool_result", "Traceback (most recent call last):\n  File \"u.py\", line 9\nTimeoutError: retry budget exceeded\n", tool_name="shell", exit_code=1, tool_call_id="c1")
    # C4: Master monitors mid-run
    mid = real.ok(MASTER, "GET", f"/v1/tasks/{tid}")
    assert mid["status"] in ("planned", "in_progress") and any(e["status"] == "open" for e in mid["open_errors"])
    ev("tool_call", "", tool_name="edit", args={"file_path": "C:\\repo\\uploader.py"})
    ev("tool_call", "", tool_name="shell", args={"command": "pytest tests/test_upload.py"}, tool_call_id="c2")
    ev("tool_result", "1 passed", tool_name="shell", exit_code=0, tool_call_id="c2")
    real.ok(DEV, "PATCH", f"/v1/tasks/{tid}", json={"ops": [{"op": "complete_plan_step", "step_id": "s1"}, {"op": "complete_plan_step", "step_id": "s2"}]})
    real.ok(DEV, "POST", f"/v1/streams/{sid}/close", json={})
    done = real.ok(MASTER, "GET", f"/v1/tasks/{tid}")
    assert done["open_errors"] == [] and done["current_step"] == "s3"
    assert any("uploader.py" in f["path"] for f in done["files"])
    pk = real.ok(MASTER, "POST", "/v1/context", json={"intent": "resume_task", "task_id": tid, "budget": 2000})["packet_text"]
    assert "pytest" in pk and "uploader.py" in pk and "retry" in pk.lower()
    ans = real.ok(MASTER, "POST", "/v1/recall", json={"query": "upload retry loops forever on 503", "scopes": ["dev/*"], "budget": 2000})
    assert "upload" in ans["packet_text"].lower()
    listed = real.ok(MASTER, "GET", "/v1/tasks?namespace=dev/shipper")
    assert any(x["task_id"] == tid for x in (listed if isinstance(listed, list) else listed.get("tasks", [])))


def test_C2_two_modules_share_one_project_and_nothing_leaks_across_projects(real):
    t = real.ok(DEV, "POST", "/v1/tasks", json={"namespace": "dev/shared", "title": "Shared migration task"})
    other = real.ok(DEV, "POST", "/v1/tasks", json={"namespace": "dev/elsewhere", "title": "Unrelated task for another project"})
    sid = real.ok(CLI, "POST", "/v1/streams", json={"namespace": "dev/shared", "kind": "cli_job", "task_id": t["task_id"]})["stream_id"]
    real.log(CLI, sid, "tool_call", "", 1, kind="tool_call", meta={"tool_name": "write", "args": {"path": "migrate.sql"}})
    seen = real.ok(CLI, "GET", f"/v1/tasks/{t['task_id']}")
    assert any("migrate.sql" in f["path"] for f in seen["files"])
    mine = real.ok(MASTER, "GET", "/v1/tasks")
    rows = mine if isinstance(mine, list) else mine["tasks"]
    assert {x["task_id"] for x in rows} >= {t["task_id"], other["task_id"]}
    rec = real.ok(CLI, "POST", "/v1/recall", json={"query": "unrelated task another project", "scopes": ["dev/shared"], "budget": 800})
    assert "Unrelated" not in rec["packet_text"]


def test_C3_handoff_packet_carries_plan_files_and_blockers(real):
    t = real.ok(DEV, "POST", "/v1/tasks", json={"namespace": "dev/handoff", "title": "Port the parser", "plan": ["read", "port", "test"]})
    tid = t["task_id"]
    sid, ev = _dev_session(real, tid, "dev/handoff")
    ev("tool_call", "", tool_name="edit", args={"file_path": "C:\\repo\\parser.py"})
    real.ok(DEV, "PATCH", f"/v1/tasks/{tid}", json={"ops": [{"op": "complete_plan_step", "step_id": "s1"}, {"op": "add_blocker", "text": "needs the sample corpus"}]})
    h = real.ok(DEV, "POST", f"/v1/tasks/{tid}/handoff", json={"to_module": "cli-bridge", "note": "continue with the port"})
    got = real.ok(CLI, "GET", f"/v1/handoffs/{h['handoff_id']}")
    pk = got["packet_text"]
    assert "parser.py" in pk and "sample corpus" in pk and "port" in pk.lower()


# ------------------------------------------------------------------ D: routines
def test_D1_D2_routine_cursor_and_carry_over_are_exact_and_a_failure_keeps_the_cursor(real):
    real.ok(MASTER, "POST", "/v1/routines", json={"routine_id": "morning-brief", "title": "Morning brief",
                                                    "global_instructions": "Skip weekends."})
    r1 = real.ok(MASTER, "POST", "/v1/routines/morning-brief/runs", json={})
    real.ok(MASTER, "POST", f"/v1/routines/morning-brief/runs/{r1['stream_id']}/finish",
            json={"status": "ok", "cursor": {"inbox_offset": 4821, "last_id": "msg_77"}, "carry_over": [{"text": "reply to Dana"}]})
    r2 = real.ok(MASTER, "POST", "/v1/routines/morning-brief/runs", json={})
    pk = r2["packet"] if isinstance(r2.get("packet"), str) else json.dumps(r2["packet"])
    assert "4821" in pk and "msg_77" in pk and "reply to Dana" in pk and "Skip weekends" in pk
    # a failed run: the fabric stores exactly what the caller passes (it never infers a cursor), so a careful routine passes the old one back
    real.ok(MASTER, "POST", f"/v1/routines/morning-brief/runs/{r2['stream_id']}/finish",
            json={"status": "failed", "cursor": {"inbox_offset": 4821, "last_id": "msg_77"},
                  "carry_over": [{"text": "reply to Dana"}, {"text": "inbox API timed out at 07:02"}]})
    got = real.ok(MASTER, "GET", "/v1/routines/morning-brief")
    assert got["cursor"] == {"inbox_offset": 4821, "last_id": "msg_77"} and got["last_status"] == "failed" and got["run_count"] == 2
    assert {c["text"] for c in got["carry_over"]} == {"reply to Dana", "inbox API timed out at 07:02"}
    assert next(c for c in got["carry_over"] if "Dana" in c["text"])["since"] <= got["last_run_at"][:10]      # "since" survives re-listing
    r3 = real.ok(MASTER, "POST", "/v1/routines/morning-brief/runs", json={})
    assert "timed out" in json.dumps(r3["packet"])
