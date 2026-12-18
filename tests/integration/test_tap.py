import json
import shutil
from pathlib import Path

import pytest

from memfab.taps.cli_bridge import CliBridgeTap

pytestmark = pytest.mark.integration
FIX = Path(__file__).resolve().parent.parent / "fixtures" / "cli_bridge_job"


class FakeSvc:
    def __init__(self, stack):
        self.db, self.ingest = stack.db, stack.ingest


@pytest.fixture
def jobs(tmp_path):
    d = tmp_path / "jobs" / "j-abc12345"
    d.mkdir(parents=True)
    shutil.copy(FIX / "job.json", d / "job.json")
    return tmp_path / "jobs", d


def counts(stack):
    return (stack.db.query_one("select count(*) c from event_index")["c"],
            stack.db.query_one("select count(*) c from stream")["c"])


def test_replay_full_job_maps_everything(stack, jobs):
    root, d = jobs
    shutil.copy(FIX / "events.jsonl", d / "events.jsonl")
    tap = CliBridgeTap(FakeSvc(stack), root)
    n = tap.scan_once()
    assert n == 12  # 12 source events posted; the two text_deltas assemble into one stored message -> 11 rows
    assert counts(stack)[0] == 11
    st = stack.db.query_one("select * from stream")
    assert st["kind"] == "cli_job" and st["namespace"] == "dev/my-project" and st["status"] == "closed"
    assert st["external_ref"] == "j-abc12345" and st["task_id"] == "tk_cli_j-abc12345"
    roles = [r["role"] for r in stack.db.query("select role from event_index order by seq")]
    assert roles.count("tool_call") == 3 and roles.count("tool_result") == 3 and "assistant" in roles
    msg = stack.db.query_one("select filtered_text from event_index where role='assistant' and kind='message'")
    assert msg["filtered_text"] == "I'll start by reading the file."
    arts = [(r["path"], r["action"], r["git_head"]) for r in stack.db.query("select path, action, git_head from artifact order by rowid")]
    assert ("src/app.py", "read", "a1b2c3d") in arts and ("src/app.py", "modified", "a1b2c3d") in arts
    cmd = stack.db.query_one("select * from command_run")
    assert cmd["cmd_sig"] == "pytest test_app.py" and cmd["exit_code"] == 1 and cmd["is_test"] == 1
    assert stack.db.query_one("select status from open_error")["status"] == "open"
    assert stack.db.query_one("select status from task where task_id='tk_cli_j-abc12345'")["status"] == "done"


def test_replay_twice_is_exactly_once(stack, jobs):
    root, d = jobs
    shutil.copy(FIX / "events.jsonl", d / "events.jsonl")
    tap = CliBridgeTap(FakeSvc(stack), root)
    tap.scan_once()
    first = counts(stack)
    assert tap.scan_once() == 0
    # new tap instance (restart) with the same cursor table
    CliBridgeTap(FakeSvc(stack), root).scan_once()
    assert counts(stack) == first
    # cursor lost entirely: idem keys still prevent duplicates
    stack.db.write(lambda c: c.execute("delete from tap_cursor"))
    CliBridgeTap(FakeSvc(stack), root).scan_once()
    ev_count, stream_count = counts(stack)
    assert (ev_count, stream_count) == first


def test_incremental_tail_with_partial_line(stack, jobs):
    root, d = jobs
    lines = (FIX / "events.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    evp = d / "events.jsonl"
    evp.write_text("".join(lines[:5]) + lines[5][:20], encoding="utf-8")  # 5 complete + a torn 6th
    tap = CliBridgeTap(FakeSvc(stack), root)
    tap.scan_once()
    before = counts(stack)[0]
    assert stack.db.query_one("select status from stream")["status"] == "open"
    evp.write_text("".join(lines[:5]) + lines[5], encoding="utf-8")  # the torn line completes
    tap.scan_once()
    assert counts(stack)[0] > before
    evp.write_text("".join(lines), encoding="utf-8")
    tap.scan_once()
    assert stack.db.query_one("select status from stream")["status"] == "closed"
    assert counts(stack) == (11, 1)


def test_job_written_while_tap_stopped(stack, jobs):
    root, d = jobs
    shutil.copy(FIX / "events.jsonl", d / "events.jsonl")
    # second job appears later
    d2 = root / "j-second"
    d2.mkdir()
    meta = json.loads((FIX / "job.json").read_text())
    meta.update(job_id="j-second", workspace="C:\\Work\\Other")
    (d2 / "job.json").write_text(json.dumps(meta))
    (d2 / "events.jsonl").write_text(json.dumps({"seq": 1, "ts": "2026-12-18T10:00:00Z", "kind": "error", "summary": "boom",
                                                 "data": {"error": "claude crashed"}}) + "\n")
    CliBridgeTap(FakeSvc(stack), root).scan_once()
    rows = {r["external_ref"]: r for r in stack.db.query("select * from stream")}
    assert rows["j-second"]["status"] == "abandoned" and rows["j-second"]["namespace"] == "dev/other"
    assert stack.db.query_one("select status from task where task_id='tk_cli_j-second'")["status"] == "blocked"
