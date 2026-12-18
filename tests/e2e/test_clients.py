import asyncio
import json
import os
import sys

import pytest

pytestmark = pytest.mark.e2e
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "clients", "python"))
from memfab_client import MemFabClient, MemFabError  # noqa: E402

DEV = "Portable_Agentic-dev-kit"


def test_python_client_roundtrip(live):
    mf = MemFabClient(DEV, base_url=live.url, token=live.tokens[DEV], workspace=live.workspace)
    t = mf.create_task("dev/jarvis", "Client test", task_id="tk_C", plan=["a", "b"])
    st = mf.open_stream("dev/jarvis", "coding_session", task_id="tk_C")
    mf.log(st, "user", "implement the thing please")
    mf.log(st, "tool_call", meta={"tool_name": "write", "args": {"path": "x.py"}})
    for i in range(120):
        mf.log(st, "assistant", f"step {i}")
    assert mf.flush()
    assert not mf.warnings
    pk = mf.context("resume_task", task_id="tk_C", stream_id=st)["packet_text"]
    assert "x.py" in pk and "Client test" in pk
    assert mf.recall("implement thing")["items"]
    m = mf.remember("dev/jarvis", "decision", "Decided to use ujson for fast parsing of request payloads.", origin="user")
    assert m["trust"] == "S0" and m["created"]
    r = mf.recall("fast parsing request payloads ujson")
    assert r["items"][0]["mem_id"] == m["mem_id"] and "(m:" in r["packet_text"]
    assert mf.feedback(used=[m["mem_id"]])["used"] == 1
    assert mf.expand(r["items"][0]["mem_id"][-8:])["mem_id"] == m["mem_id"]
    fixed = mf.correct(m["mem_id"], "Decided to use orjson for fast parsing of request payloads.", reason="faster")
    assert fixed["status"] == "active" and mf.expand(m["mem_id"], depth="versions")["versions"][-1]["mem_id"] == fixed["mem_id"]
    mf.task_ops("tk_C", [{"op": "complete_plan_step", "step_id": "s1"}])
    assert mf.get_task("tk_C")["current_step"] == "s2"
    mf.close_stream(st)
    n = live.svc.db.query_one("select count(*) c from event_index")["c"]
    assert n == 122
    with pytest.raises(MemFabError) as e:
        mf.open_stream("buddy", "chat")
    assert e.value.status == 403
    mf.close()


def test_client_never_raises_and_spools_then_drains(live, tmp_path):
    # point at a dead port: log() must not raise, events must land in the spool
    mf = MemFabClient(DEV, base_url="http://127.0.0.1:1", token=live.tokens[DEV], workspace=live.workspace)
    st = live.svc.ingest.open_stream(live.svc.authenticate(live.tokens[DEV]),
                                     {"namespace": "dev/spool", "kind": "coding_session"})["stream_id"]
    mf.log(st, "user", "written while the API was down", idem_key="sp-1")
    mf.log(st, "assistant", "second", idem_key="sp-2")
    assert mf.flush(20)
    files = list((live.workspace / "spool").glob("*.jsonl"))
    assert files and files[0].name.startswith(DEV + "-")
    assert live.svc.db.query_one("select count(*) c from event_index")["c"] == 0
    assert live.svc.drain_spool() == 1
    assert live.svc.db.query_one("select count(*) c from event_index")["c"] == 2
    assert not list((live.workspace / "spool").glob("*.jsonl"))
    assert live.svc.drain_spool() == 0
    # re-sending the same spool body is safe (idempotency keys)
    body = {"events": [{"stream_id": st, "role": "user", "content": "written while the API was down",
                        "idem_key": "sp-1"}]}
    (live.workspace / "spool" / f"{DEV}-1-0001.jsonl").write_text(json.dumps(body) + "\n")
    live.svc.drain_spool()
    assert live.svc.db.query_one("select count(*) c from event_index")["c"] == 2
    mf.close()


def test_mcp_server_over_stdio(live):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "memfab.mcp_server", "--client", DEV],
                                       env={**os.environ, "MEMFAB_URL": live.url, "MEMFAB_TOKEN": live.tokens[DEV],
                                            "MEMFAB_WORKSPACE": str(live.workspace)}, cwd=ROOT)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = {t.name for t in (await s.list_tools()).tools}
                assert {"mem_open_stream", "mem_log_event", "mem_get_context", "mem_recall", "mem_expand",
                        "mem_task_get", "mem_task_update", "mem_checkpoint", "mem_handoff", "mem_routine_start",
                        "mem_routine_finish", "mem_status", "mem_remember", "mem_correct", "mem_feedback"} <= tools
                st = await s.call_tool("mem_open_stream", {"namespace": "dev/mcp", "kind": "coding_session",
                                                          "task_id": "tk_mcp", "title": "MCP"})
                sid = json.loads(st.content[0].text)["stream_id"]
                await s.call_tool("mem_log_event", {"stream_id": sid, "role": "user", "content": "build via mcp"})
                ctx = await s.call_tool("mem_get_context", {"intent": "resume_task", "task_id": "tk_mcp"})
                assert "tk_mcp" in json.loads(ctx.content[0].text)["packet_text"]
                rem = await s.call_tool("mem_remember", {"namespace": "dev/mcp", "subtype": "decision",
                                                         "text": "Decided to expose the memory tools over stdio MCP.",
                                                         "origin": "user"})
                assert json.loads(rem.content[0].text)["trust"] == "S0"
                rec = await s.call_tool("mem_recall", {"query": "expose memory tools stdio MCP"})
                assert "stdio MCP" in json.loads(rec.content[0].text)["packet_text"]
                bad = await s.call_tool("mem_open_stream", {"namespace": "buddy", "kind": "chat"})
                assert json.loads(bad.content[0].text)["error"]["code"] == "scope_denied"
                h = await s.call_tool("mem_status", {})
                assert json.loads(h.content[0].text)["ok"] is True

    asyncio.run(run())
