import json

import pytest

from memfab.errors import ApiError
from memfab.ledgers import routines as rt
from memfab.ledgers import tasks as tk

pytestmark = pytest.mark.integration


def call(stack, sid, tool, args, **meta):
    return stack.ev(sid, "tool_call", "", meta={"tool_name": tool, "args": args, **meta})


def result(stack, sid, tool, text, exit_code=None, **meta):
    m = {"tool_name": tool, **meta}
    if exit_code is not None:
        m["exit_code"] = exit_code
    return stack.ev(sid, "tool_result", text, meta=m)


def test_artifact_ledger_actions_and_git_head(stack):
    s = stack.open(task_id="tk_1")["stream_id"]
    call(stack, s, "read", {"path": "src/a.py"})
    call(stack, s, "edit", {"file_path": "C:\\r\\src\\a.py"}, git_head="abc123")
    call(stack, s, "write", {"path": "new.py"})        # never seen -> created
    call(stack, s, "write", {"path": "src/a.py"})      # seen before -> modified
    call(stack, s, "shell", {"command": "rm old.txt"})
    rows = stack.db.query("select path, action, git_head from artifact order by rowid")
    got = [(r["path"], r["action"]) for r in rows]
    assert got == [("src/a.py", "read"), ("C:/r/src/a.py", "modified"), ("new.py", "created"),
                   ("src/a.py", "modified"), ("old.txt", "deleted")]
    assert rows[1]["git_head"] == "abc123"
    t = tk.get_task(stack.db.read(), "tk_1")
    assert [f["path"] for f in t["files"]][0] == "old.txt"


def test_command_ledger_pairs_call_and_result(stack):
    s = stack.open(task_id="tk_1")["stream_id"]
    call(stack, s, "shell", {"command": "pytest tests/test_x.py -k spool"}, tool_call_id="c1")
    result(stack, s, "shell", "1 passed\nProcess exited with code 0", tool_call_id="c1")
    r = stack.db.query_one("select * from command_run")
    assert r["cmd_sig"] == "pytest test_x.py" and r["exit_code"] == 0 and r["is_test"] == 1


def test_error_open_dedupe_and_resolve_by_same_command(stack):
    s = stack.open(task_id="tk_1")["stream_id"]
    fail = "Traceback (most recent call last):\n  File \"/p/tap.py\", line 5\nKeyError: 'offset'\n"
    for _ in range(2):
        call(stack, s, "shell", {"command": "pytest tests/test_tap.py"})
        result(stack, s, "shell", fail, exit_code=1)
    errs = stack.db.query("select * from open_error")
    assert len(errs) == 1 and errs[0]["first_line"] == "KeyError: 'offset'" and errs[0]["status"] == "open"
    call(stack, s, "shell", {"command": "pytest tests/test_tap.py"})
    result(stack, s, "shell", "1 passed", exit_code=0)
    assert stack.db.query_one("select status from open_error")["status"] == "resolved"


def test_error_resolved_by_broader_passing_test_run(stack):
    s = stack.open(task_id="tk_1")["stream_id"]
    call(stack, s, "shell", {"command": "pytest tests/test_a.py"})
    result(stack, s, "shell", "FAILED test_a.py::t - assert 1 == 2", exit_code=1)
    assert stack.db.query_one("select status from open_error")["status"] == "open"
    call(stack, s, "shell", {"command": "pytest"})
    result(stack, s, "shell", "all passed", exit_code=0)
    # bare `pytest` signature {pytest} does not cover test_a.py -> still open
    assert stack.db.query_one("select status from open_error")["status"] == "open"
    call(stack, s, "shell", {"command": "pytest tests/test_a.py tests/test_b.py"})
    result(stack, s, "shell", "ok", exit_code=0)
    assert stack.db.query_one("select status from open_error")["status"] == "resolved"


def test_passing_command_with_error_words_opens_nothing(stack):
    s = stack.open(task_id="tk_1")["stream_id"]
    call(stack, s, "shell", {"command": "grep -r error src"})
    result(stack, s, "shell", "src/a.py: raise ValueError('error handling')", exit_code=0)
    assert stack.db.query_one("select count(*) c from open_error")["c"] == 0


def test_result_without_prior_call_creates_command(stack):
    s = stack.open(task_id="tk_1")["stream_id"]
    stack.ev(s, "tool_result", "boom", meta={"tool_name": "shell", "command": "dotnet build", "exit_code": 2})
    r = stack.db.query_one("select * from command_run")
    assert r["command"] == "dotnet build" and r["exit_code"] == 2
    assert stack.db.query_one("select count(*) c from open_error")["c"] == 1


def test_command_secret_redacted(stack):
    s = stack.open()["stream_id"]
    call(stack, s, "shell", {"command": "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456' x"})
    assert "abcdefghijklmnopqrstuvwxyz" not in stack.db.query_one("select command from command_run")["command"]


# ----------------------------------------------------------------- tasks
def test_task_ops_plan_and_items(stack):
    def w(fn):
        return stack.db.write(fn)

    tid = w(lambda c: tk.create_task(c, task_id=None, namespace="dev/x", title="T", plan=["design", "build", "test"]))
    t = tk.get_task(stack.db.read(), tid)
    assert t["current_step"] == "s1" and [s["status"] for s in t["plan"]] == ["doing", "todo", "todo"]
    w(lambda c: tk.apply_ops(c, tid, [{"op": "complete_plan_step", "step_id": "s1"},
                                      {"op": "add_todo", "text": "write docs"},
                                      {"op": "add_blocker", "text": "no GPU"},
                                      {"op": "add_next_step", "text": "run suite"},
                                      {"op": "add_user_priority", "text": "durability first"},
                                      {"op": "add_plan_step", "text": "ship"}], actor="t", trust="S0"))
    t = tk.get_task(stack.db.read(), tid)
    assert t["current_step"] == "s2" and t["plan"][0]["status"] == "done" and t["plan"][1]["status"] == "doing"
    assert t["plan"][-1] == {"step_id": "s4", "title": "ship", "status": "todo"}
    kinds = sorted((i["kind"], i["text"]) for i in t["items"])
    assert ("blocker", "no GPU") in kinds and ("user_priority", "durability first") in kinds
    w(lambda c: tk.apply_ops(c, tid, [{"op": "complete_todo", "text": "write docs"},
                                      {"op": "resolve_blocker", "text": "no GPU"},
                                      {"op": "set_task_status", "status": "done"}], actor="t", trust="S0"))
    t = tk.get_task(stack.db.read(), tid)
    assert t["status"] == "done" and t["closed_at"] and not [i for i in t["items"] if i["status"] == "open" and i["kind"] in ("todo", "blocker")]
    assert stack.db.query_one("select count(*) c from task_op_log where task_id=?", (tid,))["c"] == 9
    with pytest.raises(ApiError):
        w(lambda c: tk.apply_op(c, tid, {"op": "bogus"}, actor="t", trust="S0"))
    with pytest.raises(ApiError):
        w(lambda c: tk.apply_op(c, tid, {"op": "set_task_status", "status": "nope"}, actor="t", trust="S0"))


def test_explicit_event_meta_updates_task(stack):
    s = stack.open(task_id="tk_9", title="x")["stream_id"]
    stack.db.write(lambda c: tk.apply_op(c, "tk_9", {"op": "add_plan_step", "text": "one"}, actor="t", trust="S0"))
    stack.db.write(lambda c: tk.apply_op(c, "tk_9", {"op": "add_plan_step", "text": "two"}, actor="t", trust="S0"))
    stack.ev(s, "status", "moving on", kind="status", meta={"task_status": "blocked", "plan_step": "s2"})
    t = tk.get_task(stack.db.read(), "tk_9")
    assert t["status"] == "blocked" and t["current_step"] == "s2"


# ----------------------------------------------------------------- routines
def test_routine_cursor_only_set_by_finish(stack):
    stack.db.write(lambda c: rt.create_routine(c, "morning-triage", "Triage", "08:00", "Triage issues."))
    r = stack.ingest.open_stream(stack.registry and __import__("memfab.auth", fromlist=["x"]).Client(
        "scheduler", ["ops/*"], ["ops/*"]), {"namespace": "ops/morning-triage", "kind": "routine_run",
                                            "routine_id": "morning-triage"})
    sid = r["stream_id"]
    assert rt.get_routine(stack.db.read(), "morning-triage")["cursor"] == {}
    stack.db.write(lambda c: rt.finish_run(c, "morning-triage", sid, "ok", {"last_issue_id": 4412},
                                           [{"text": "#41 awaiting reply"}]))
    d = rt.get_routine(stack.db.read(), "morning-triage")
    assert d["cursor"] == {"last_issue_id": 4412} and d["run_count"] == 1 and d["last_status"] == "ok"
    assert d["carry_over"][0]["text"] == "#41 awaiting reply" and d["carry_over"][0]["since"]
    first_since = d["carry_over"][0]["since"]
    stack.db.write(lambda c: rt.finish_run(c, "morning-triage", sid, "partial", {"last_issue_id": 4500},
                                           [{"text": "#41 awaiting reply"}]))
    assert rt.get_routine(stack.db.read(), "morning-triage")["carry_over"][0]["since"] == first_since
    with pytest.raises(ApiError):
        stack.db.write(lambda c: rt.finish_run(c, "morning-triage", "st_missing", "ok", {}, []))
    with pytest.raises(ApiError):
        stack.db.write(lambda c: rt.create_routine(c, "Bad Id", "x", None, None))
