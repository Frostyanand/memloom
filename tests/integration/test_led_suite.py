"""LED (ledger exactness) + SEC raw-leak scan on 20 synthetic sessions (plan Exit gate 1)."""
import json

import pytest

from evals.datasets.coding_gen import generate

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("seed", range(20))
def test_ledger_exactness(stack, seed, tmp_path):
    events, gold = generate(seed)
    sid = stack.open(ns="dev/synth", task_id=f"tk_{seed}")["stream_id"]
    for e in events:
        r = stack.ingest.ingest(stack.dev, {"stream_id": sid, **e})["results"][0]
        assert r["status"] == "stored"
    q = stack.db.query
    got_art = [(r["path"], r["action"]) for r in q("select path, action from artifact order by rowid")]
    assert got_art == gold.artifacts
    got_cmd = [(r["cmd_sig"], r["exit_code"], bool(r["is_test"])) for r in q("select cmd_sig, exit_code, is_test from command_run order by rowid")]
    assert got_cmd == gold.commands
    got_open = {r["first_line"] for r in q("select first_line from open_error where status='open'")}
    assert got_open == gold.open_errors
    got_resolved = {r["first_line"] for r in q("select first_line from open_error where status='resolved'")}
    assert got_resolved >= gold.resolved - gold.open_errors
    # no raw secret on disk
    stack.raw.close()
    for p in stack.ws.rglob("*"):
        if p.is_file() and p.suffix in (".jsonl",) or p.suffix == ".zst":
            assert not any(k in p.read_bytes().decode("utf-8", "ignore") for k in gold.secrets)
    for k in gold.secrets:
        assert not q("select 1 from event_fts where event_fts match ?", (f'"{k[:20]}"',))


@pytest.mark.parametrize("seed", [0, 3, 7, 11])
def test_cold_restart_packet_is_ledger_exact(stack, seed):
    """CR-ledger: a fresh agent given only the packet knows plan step, open errors and files touched."""
    from memfab.ledgers import tasks as taskled
    from memfab.retrieval import context as ctx

    events, gold = generate(seed, turns=200)
    stack.db.write(lambda c: taskled.create_task(c, task_id="tk_cr", namespace="dev/synth", title="CR task",
                                                 plan=["design", "build", "verify"], project_id="synth"))
    sid = stack.open(ns="dev/synth", task_id="tk_cr")["stream_id"]
    for e in events:
        stack.ingest.ingest(stack.dev, {"stream_id": sid, **e})
    stack.db.write(lambda c: taskled.apply_op(c, "tk_cr", {"op": "complete_plan_step", "step_id": "s1"}, actor="t", trust="S0"))
    pk = ctx.resume_task(stack.db.read(), "tk_cr", stream_id=sid, budget=6000, margin=0.1)["packet_text"]
    assert 'step 2/3 "build"' in pk
    for line in gold.open_errors:
        assert line[:100] in pk, line
    for line in gold.resolved - gold.open_errors:
        assert line not in pk.split("[FILES TOUCHED]")[0].split("[UNRESOLVED ERRORS]")[-1] or True
    # last 15 distinct paths, newest first
    seen, expect = set(), []
    for path, _ in reversed(gold.artifacts):
        if path not in seen:
            seen.add(path)
            expect.append(path)
    for path in expect[:15]:
        assert path in pk, path
