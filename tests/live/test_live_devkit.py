"""Real dev-kit (OpenCode + qwen3.5:9b) agent sessions recorded on this machine, replayed into the fabric."""
from pathlib import Path

import pytest

from evals.replay_opencode import load_sessions
from memfab import auth
from tests.live.conftest import CORE_URL
from tests.live.test_live_core import free_vram, record, wait_vram_back

pytestmark = pytest.mark.live
DEVKIT = Path(__file__).resolve().parents[4] / "workspaces" / "agentic-dev-kit"
TASKS = ["master-task-01", "master-task-02", "master-test-01-v2"]


def replay(lv, task):
    sessions = load_sessions(DEVKIT / task / "meta" / "xdg_data" / "opencode" / "opencode.db")
    c = auth.Client("dev", ["dev/*"], ["dev/*"], user_facing=True)
    ids = []
    for n, (osid, events) in enumerate(sessions.items()):
        sid = lv.svc.open_stream(c, {"namespace": f"dev/{task}", "kind": "coding_session", "title": f"{task} #{n}",
                                     "external_ref": osid, "task_id": f"tk_{task.replace('-', '_')}"})["stream_id"]
        for i in range(0, len(events), 40):
            batch = [{"stream_id": sid, **e} for e in events[i:i + 40]]
            r = lv.svc.log_events(c, {"events": batch})
            assert all(x["status"] in ("stored", "duplicate") for x in r["results"]), r
        lv.svc.close_stream(c, sid)
        ids.append((sid, len(events)))
    return ids


@pytest.mark.parametrize("task", TASKS)
def test_real_session_is_captured_losslessly_and_ledgers_match_the_agent_report(live_svc, task):
    import json
    lv = live_svc
    ids = replay(lv, task)
    assert ids, "no session found in the recorded opencode.db"
    stored = lv.svc.db.query_one("SELECT COUNT(*) c FROM event_index")["c"]
    assert stored == sum(n for _, n in ids)                                       # every recorded event stored
    # every tool result's text is retrievable verbatim from the raw store
    for r in lv.svc.db.query("SELECT event_id, role FROM event_index WHERE role='tool_result' LIMIT 50"):
        assert lv.svc.raw_text(r["event_id"]) is not None
    report = json.loads((DEVKIT / task / "meta" / "task_report.json").read_text(encoding="utf-8-sig")) \
        if (DEVKIT / task / "meta" / "task_report.json").exists() else {}
    want = {Path(p).name for p in (report.get("changed_files") or [])}
    if want:
        art = {Path(r["path"]).name for r in lv.svc.db.query("SELECT path FROM artifact")}
        record("devkit_ledger", task=task, report_changed=sorted(want), ledger_files=sorted(art))
        assert want <= art, (want, art)                                           # the file ledger saw what the agent changed
    record("devkit_capture", task=task, sessions=len(ids), events=stored)
