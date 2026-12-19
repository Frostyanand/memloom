"""Exit gate 4 (plan 24) on a small synthetic world; the full-size numbers are in docs/VERIFICATION_LOG.md."""
import pytest

from evals import phase4, runner

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("suite", ["sleep", "drift", "tier", "reb"])
def test_phase4_suites_pass_their_gates(tmp_path, suite):
    r = getattr(phase4, f"suite_{suite}")(tmp_path / suite, seed=2, n_projects=8)
    assert runner.judge(suite.upper(), r["metrics"]) is True, r["metrics"]


def test_ku_history_returns_old_and_new_with_dates(tmp_path):
    from evals.datasets import memory_gen as mg
    lab = runner.Lab(tmp_path / "kuh", embedder="hash")
    try:
        world = mg.generate(2, n_projects=8)
        lab.load_gold(world)
        lab.at_day(max(s.day for s in world.sessions) + 1)
        r = phase4.suite_kuh(lab, world)
        assert r["metrics"]["n"] > 0 and runner.judge("KUH", r["metrics"]) is True, r
    finally:
        lab.close()


def test_rebuild_cli_leaves_source_untouched_and_queues_observer_jobs(tmp_path):
    import hashlib
    import os
    import sqlite3
    import subprocess
    import sys
    lab, world, last = phase4._lab(tmp_path / "src", 2, 4, s2=0.0)
    ws, n_streams = lab.root / "ws", lab.svc.db.query_one("SELECT COUNT(*) c FROM stream")["c"]
    lab.svc.close()

    def digest():
        return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (ws / "raw").rglob("*") if p.is_file()}

    before, dest = digest(), tmp_path / "dest"
    r = subprocess.run([sys.executable, "-m", "memfab.cli", "rebuild", "--from-raw", "--dest", str(dest)],
                       env={**os.environ, "MEMFAB_WORKSPACE": str(ws), "PYTHONUTF8": "1"}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-500:]
    assert digest() == before
    c = sqlite3.connect(str(dest / "memory.db"))
    assert c.execute("SELECT COUNT(*) FROM job WHERE kind='observe' AND status='queued'").fetchone()[0] == n_streams
    assert c.execute("SELECT COUNT(*) FROM event_index").fetchone()[0] > 0
