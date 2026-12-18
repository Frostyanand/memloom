"""`memfab tap once` ingests a cli-bridge jobs folder from the command line (no API running)."""
import json

from memfab import cli


def test_tap_once_ingests_a_jobs_folder(tmp_path, capsys, monkeypatch):
    jobs = tmp_path / "jobs" / "job-1"
    jobs.mkdir(parents=True)
    (jobs / "job.json").write_text(json.dumps({"job_id": "job-1", "backend": "claude", "workspace": "C:/x/proj", "status": "completed"}))
    ev = [{"seq": 1, "ts": "2026-12-18T10:00:00Z", "kind": "started", "summary": "go", "data": {}},
          {"seq": 2, "ts": "2026-12-18T10:00:01Z", "kind": "text_delta", "summary": "", "data": {"text": "Hello, I will fix the bug."}},
          {"seq": 3, "ts": "2026-12-18T10:00:02Z", "kind": "completed", "summary": "done", "data": {}}]
    (jobs / "events.jsonl").write_text("\n".join(json.dumps(e) for e in ev) + "\n", encoding="utf-8")
    ws = tmp_path / "ws"
    monkeypatch.setenv("MEMFAB_SERVER__PORT", "1")           # nothing listens there -> the CLI may open the DB itself
    assert cli.main(["--workspace", str(ws), "tap", "status", "--jobs-dir", str(tmp_path / "jobs")]) == 0
    assert json.loads(capsys.readouterr().out)["job_folders"] == 1
    assert cli.main(["--workspace", str(ws), "tap", "once", "--jobs-dir", str(tmp_path / "jobs")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ingested_events"] >= 1
    assert cli.main(["--workspace", str(ws), "tap", "once", "--jobs-dir", str(tmp_path / "jobs")]) == 0
    assert json.loads(capsys.readouterr().out)["ingested_events"] == 0           # exactly once
