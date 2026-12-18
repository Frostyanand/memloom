"""Claude Code hook bridge, driven exactly as Claude Code would: one JSON document on stdin per event."""
import json
import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.e2e
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOOK = os.path.join(ROOT, "clients", "python", "hooks", "claude_code_hook.py")
DEV = "Portable_Agentic-dev-kit"


def run_hook(live, event: dict, cwd, **env_extra):
    env = {**os.environ, "MEMFAB_URL": live.url, "MEMFAB_TOKEN": live.tokens[DEV], "MEMFAB_WORKSPACE": str(live.workspace),
           **env_extra}
    p = subprocess.run([sys.executable, HOOK], input=json.dumps({"cwd": str(cwd), **event}), capture_output=True,
                       text=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr
    return p.stdout, p.stderr


def test_full_session_lifecycle_and_resume(live, tmp_path):
    proj = tmp_path / "My Cool Project"
    proj.mkdir()
    ns = "dev/my-cool-project"
    # --- session 1
    out, err = run_hook(live, {"hook_event_name": "SessionStart", "session_id": "S1aaaaaaaa", "source": "startup"}, proj)
    assert out == "" and not err
    run_hook(live, {"hook_event_name": "UserPromptSubmit", "session_id": "S1aaaaaaaa", "prompt": "Fix the flaky export test\nplease"}, proj)
    st = live.svc.db.query_one("SELECT * FROM stream")
    assert st["namespace"] == ns and st["task_id"] and st["external_ref"] == "S1aaaaaaaa" and st["kind"] == "coding_session"
    task = live.svc.db.query_one("SELECT * FROM task")
    assert task["title"] == "Fix the flaky export test" and task["task_id"] == st["task_id"]
    run_hook(live, {"hook_event_name": "PostToolUse", "session_id": "S1aaaaaaaa", "tool_name": "Bash",
                    "tool_input": {"command": "pytest tests/test_export.py"},
                    "tool_response": {"stdout": "FAILED tests/test_export.py::test_unicode - UnicodeEncodeError\n1 failed", "exit_code": 1}}, proj)
    run_hook(live, {"hook_event_name": "PostToolUse", "session_id": "S1aaaaaaaa", "tool_name": "Edit",
                    "tool_input": {"file_path": "src/export.py", "old_string": "a", "new_string": "b"},
                    "tool_response": "The file src/export.py has been updated."}, proj)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "x"}}) + "\n" +
                          json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "I switched the encoding to utf-8."}]}}) + "\n",
                          encoding="utf-8")
    run_hook(live, {"hook_event_name": "Stop", "session_id": "S1aaaaaaaa", "transcript_path": str(transcript)}, proj)
    live.svc.ingest.flush_deltas()
    rows = live.svc.db.query("SELECT role, kind, tool_name, filtered_text FROM event_index ORDER BY seq")
    assert [r["role"] for r in rows] == ["user", "tool_call", "tool_result", "tool_call", "tool_result", "assistant"]
    assert rows[1]["tool_name"] == "shell" and rows[3]["tool_name"] == "edit"
    assert live.svc.db.query_one("SELECT exit_code e, is_test t FROM command_run")["e"] == 1
    assert live.svc.db.query_one("SELECT status FROM open_error")["status"] == "open"
    assert live.svc.db.query_one("SELECT path, action FROM artifact")["path"] == "src/export.py"
    run_hook(live, {"hook_event_name": "PreCompact", "session_id": "S1aaaaaaaa", "trigger": "auto"}, proj)
    assert live.svc.db.query_one("SELECT COUNT(*) c FROM task_op_log WHERE op='checkpoint'")["c"] == 1
    run_hook(live, {"hook_event_name": "SessionEnd", "session_id": "S1aaaaaaaa", "reason": "exit"}, proj)
    assert live.svc.db.query_one("SELECT status FROM stream")["status"] == "closed"
    assert not list((live.workspace / "hooks_state").glob("*.json"))
    # --- session 2: resumes the project's in-progress task, injects context
    out, _ = run_hook(live, {"hook_event_name": "SessionStart", "session_id": "S2bbbbbbbb", "source": "startup"}, proj)
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart"
    assert "Fix the flaky export test" in ctx["additionalContext"] and "src/export.py" in ctx["additionalContext"]
    assert "UnicodeEncodeError" in ctx["additionalContext"]
    md = (proj / "MEMORY_CONTEXT.md").read_text(encoding="utf-8")
    assert "MEMORY_CONTEXT" in md and "Fix the flaky export test" in md
    assert live.svc.db.query_one("SELECT COUNT(*) c FROM stream")["c"] == 2
    assert live.svc.db.query_one("SELECT COUNT(*) c FROM stream WHERE task_id=?", (task["task_id"],))["c"] == 2
    # explicit task id env wins
    out, _ = run_hook(live, {"hook_event_name": "SessionStart", "session_id": "S3cccccccc"}, proj, MEMFAB_TASK_ID=task["task_id"])
    assert "Fix the flaky export test" in out


def test_hook_never_fails_session(tmp_path):
    env = {**os.environ, "MEMFAB_URL": "http://127.0.0.1:1", "MEMFAB_TOKEN": "x", "MEMFAB_WORKSPACE": str(tmp_path / "ws")}
    for payload in ('{"hook_event_name":"UserPromptSubmit","session_id":"s","prompt":"hi","cwd":"%s"}' % str(tmp_path).replace("\\", "/"),
                    "not json at all", "", '{"hook_event_name":"PostToolUse"}'):
        p = subprocess.run([sys.executable, HOOK], input=payload, capture_output=True, text=True, env=env, timeout=60)
        assert p.returncode == 0
