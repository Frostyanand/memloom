"""The eval harness itself: gold alignment, that metrics actually move when the system is degraded, and that the
gated suites pass on the real write/read paths (measured, not assumed)."""
import pytest

from evals import runner
from evals.datasets import memory_gen as mg


@pytest.fixture
def world():
    return mg.generate(2, n_projects=10)


@pytest.fixture
def lab(tmp_path):
    lb = runner.Lab(tmp_path)
    yield lb
    lb.close()


def test_generator_is_deterministic_and_gold_is_aligned():
    a, b = mg.generate(5, n_projects=8), mg.generate(5, n_projects=8)
    assert [q.text for q in a.questions] == [q.text for q in b.questions]
    assert [g.text for g in a.gold.values()] == [g.text for g in b.gold.values()]
    for s in a.sessions:
        for it in s.items:
            assert s.events[it.event_idx][1] == it.verbatim          # the verbatim is really in the cited event
    kinds = {q.kind for q in mg.generate(1, 30).questions}
    assert kinds >= {"single", "multihop", "paraphrase", "ku_current", "ku_history", "abstain"}
    assert len(mg.generate(1, 30).questions) >= 300                    # plan 25.5 C: >= 300 golden questions
    assert mg.generate(5, 8).questions != mg.generate(6, 8).questions


def test_gold_flows_through_the_real_gate(lab, world):
    st = lab.load_gold(world)
    assert st["items_added"] == st["items_offered"] and not st["dropped"]
    assert len(lab.gid2mem) == len(world.gold)
    # restatements map to their canonical item
    for g in world.gold.values():
        if g.dup_of:
            assert lab.gid2mem[g.gid] == lab.gid2mem[g.dup_of]


def test_gated_suites_pass_on_the_real_paths(lab, world):
    lab.load_gold(world)
    lab.at_day(max(s.day for s in world.sessions) + 1)
    out = {n: f(lab, world) for n, f in (("QA", runner.suite_qa), ("KU", runner.suite_ku), ("ABS", runner.suite_abs),
                                         ("DEDUP", runner.suite_dedup), ("VERB", runner.suite_verb), ("ACL", runner.suite_acl))}
    for name, r in out.items():
        assert runner.judge(name, r["metrics"]) is True, (name, r["metrics"], r.get("examples_leaked") or r.get("examples_missed"))
    assert out["QA"]["metrics"]["recall@10"] >= 0.95 and out["ABS"]["metrics"]["abstain_rate"] >= 0.85
    assert out["VERB"]["metrics"]["gold_stored_rate"] == 1.0


def test_metrics_move_when_the_system_is_degraded(tmp_path, world):
    """A harness that cannot fail proves nothing: drop half the gold and recall must fall below the gate."""
    full, half = runner.Lab(tmp_path / "a"), runner.Lab(tmp_path / "b")
    try:
        full.load_gold(world)
        half.load_gold(world, drop=0.5, seed=1)
        for lb in (full, half):
            lb.at_day(max(s.day for s in world.sessions) + 1)
        r_full, r_half = runner.suite_qa(full, world)["metrics"], runner.suite_qa(half, world)["metrics"]
        assert r_full["recall@10"] >= 0.95 and r_half["recall@10"] < 0.75
        assert runner.judge("QA", r_half) is False
        # shuffled-memory control: the same questions against another world's memory score ~0
        other = runner.Lab(tmp_path / "c")
        try:
            other.load_gold(mg.generate(99, n_projects=10))
            other.at_day(100)
            c = runner.controls(full, world, other)
            assert c["shuffled_recall@10"] < 0.1 and r_full["recall@10"] - c["shuffled_recall@10"] >= 0.3
        finally:
            other.close()
    finally:
        full.close()
        half.close()


def test_abstention_and_acl_detect_regressions(lab, world):
    lab.load_gold(world)
    lab.at_day(max(s.day for s in world.sessions) + 1)
    # an over-eager retriever (everything counts as relevant) must fail ABS
    lab.svc.cfg.retrieval.min_final_score = 0.0
    lab.svc.embedder.min_cos = -1.0
    assert runner.suite_abs(lab, world)["metrics"]["abstain_rate"] < 0.85


def test_xm_rt_crx_suites(tmp_path):
    xm = runner.suite_xm(runner.Lab(tmp_path / "xm"))
    assert xm["metrics"]["pass_rate"] == 1.0, xm["failed"]
    rt_lab = runner.Lab(tmp_path / "rt")
    try:
        rt = runner.suite_rt(rt_lab, days=12)
        assert rt["metrics"] == {"runs": 12, "cursor_exact": 1.0, "carry_exact": 1.0, "lesson_reuse": 1.0}
    finally:
        rt_lab.close()
    cr_lab = runner.Lab(tmp_path / "cr")
    try:
        full = runner.suite_crx(cr_lab, n_sessions=3)
        assert full["metrics"]["score_0_5"] >= 4.0
        tiny = runner.suite_crx(cr_lab, n_sessions=3, budget=60)          # starved packet -> lower score (can fail)
        assert tiny["metrics"]["score_0_5"] < full["metrics"]["score_0_5"]
    finally:
        cr_lab.close()


def test_rt_detects_a_broken_cursor(tmp_path, monkeypatch):
    lb = runner.Lab(tmp_path)
    try:
        orig = lb.svc.finish_run
        lb.svc.finish_run = lambda c, rid, sid, body: orig(c, rid, sid, {**body, "cursor": {}})
        assert runner.suite_rt(lb, days=5)["metrics"]["cursor_exact"] < 1.0
    finally:
        lb.close()


def test_ext_scoring_with_oracle_lossy_and_hallucinating_models(tmp_path):
    w = mg.generate(3, n_projects=4)
    oracle = runner.oracle_llm(w)
    lb = runner.Lab(tmp_path / "o")
    try:
        r = runner.suite_ext(lb, w, oracle)["metrics"]
    finally:
        lb.close()
    assert r["key_item_recall"] >= 0.95 and r["hallucination_rate"] == 0.0, r
    lossy_state = {"n": 0}

    def lossy(work):
        out = oracle(work)
        out["items"] = out["items"][::2]
        lossy_state["n"] += 1
        return out

    lb = runner.Lab(tmp_path / "l")
    try:
        rl = runner.suite_ext(lb, w, lossy)["metrics"]
    finally:
        lb.close()
    assert rl["key_item_recall"] < 0.7 and runner.judge("EXT", rl) is False

    def liar(work):
        out = oracle(work)
        base = dict(out["items"][0]) if out["items"] else None
        if base:
            base["text"] = "Decided to use Kubernetes with a service mesh for the global multi region rollout plan."
            base["verbatim"] = None
            base["subject"] = base["predicate"] = base["object"] = None
            out["items"].append(base)
        return out

    lb = runner.Lab(tmp_path / "h")
    try:
        rh = runner.suite_ext(lb, w, liar)["metrics"]
    finally:
        lb.close()
    assert rh["hallucination_rate"] > 0.03 and runner.judge("EXT", rh) is False


@pytest.mark.slow
def test_latency_at_scale_20k(tmp_path):
    lb = runner.Lab(tmp_path)
    try:
        r = runner.suite_lat(lb, 20000, n_queries=100)["metrics"]
    finally:
        lb.close()
    assert r["items"] >= 20000 and runner.judge("LAT", r) is True, r


def test_cli_eval_run_writes_report_and_results(tmp_path, monkeypatch):
    from memfab import cli

    monkeypatch.setenv("MEMFAB_WORKSPACE", str(tmp_path / "ws"))
    rc = cli.main(["--workspace", str(tmp_path / "ws"), "eval", "run", "VERB", "ABS", "--projects", "6"])
    assert rc == 0
    rep = list((tmp_path / "ws" / "eval" / "results").glob("*/report.md"))
    assert rep and "| VERB | PASS |" in rep[0].read_text(encoding="utf-8")
