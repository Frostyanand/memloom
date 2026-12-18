import os
import subprocess

import pytest

pytestmark = pytest.mark.e2e
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"


@pytest.mark.skipif(not os.path.exists(CSC), reason=".NET Framework 4 csc.exe not present")
def test_csharp_client_compiles_with_csc_and_works(live, tmp_path):
    exe = tmp_path / "t.exe"
    r = subprocess.run([CSC, "/nologo", "/out:" + str(exe), "/r:System.Web.Extensions.dll",
                        os.path.join(ROOT, "clients", "csharp", "MemFabClient.cs"),
                        os.path.join(ROOT, "tests", "fixtures", "CsharpClientTest.cs")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    p = subprocess.run([str(exe), live.url, live.tokens["Portable_Agentic-dev-kit"], str(live.workspace)],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "OK" in p.stdout, p.stdout + p.stderr
    # the spooled event from the dead-server client sits in the spool and drains idempotently
    assert list((live.workspace / "spool").glob("Portable_Agentic-dev-kit-*.jsonl"))
    assert live.svc.drain_spool() >= 1
