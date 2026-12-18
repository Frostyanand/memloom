"""clients/typescript/memfab-client.ts against a live server, run by Node (type stripping, no build step)."""
import json
import os
import shutil
import subprocess

import pytest

from tests.conftest import Live

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NODE = shutil.which("node")
pytestmark = pytest.mark.e2e


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_typescript_client_roundtrip_and_spool(tmp_path):
    lv = Live(tmp_path)
    try:
        lv.svc.cfg.worker.spawn = False
        env = {**os.environ, "MEMFAB_URL": lv.url, "MEMFAB_TOKEN": lv.svc.first_run_tokens["Portable_Agentic-dev-kit"],
               "MEMFAB_WORKSPACE": str(lv.workspace)}
        p = subprocess.run([NODE, "--experimental-strip-types", "--no-warnings", "tests/fixtures/ts_client_smoke.mts"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr[-2000:]
        res = json.loads(p.stdout.split("RESULT ", 1)[1])
        assert res["health"] is True and res["flushed"] is True and res["remembered"] and res["recall_hit"] and res["context"]
        assert res["error"] == 404
        n = lv.svc.db.query_one("SELECT COUNT(*) c FROM event_index WHERE role='user'")["c"]
        assert n == 121                                                   # 120 messages + the idempotent 'retry me' once
        assert res["dead_flushed"] is True and res["dead_warnings"] == 0
        spooled = list((lv.workspace / "spool").glob("Portable_Agentic-dev-kit-*.jsonl"))
        assert len(spooled) == 1                                          # the server was down: the batch is on disk
    finally:
        lv.stop()
