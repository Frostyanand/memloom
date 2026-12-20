"""The Phase 5 eval suites run on the cheap embedder, and their metrics move when the thing they measure is broken
(negative controls). The real-embedder numbers are in docs/VERIFICATION_LOG.md and come from `memfab eval run`."""
import pytest

from evals import phase5, runner as R
from memfab.buddy import tact


def test_priv_and_drill_pass_and_are_gated(tmp_path):
    p = phase5.suite_priv(tmp_path / "p")
    assert R.judge("PRIV", p["metrics"]) is True and p["metrics"]["recall_checks"] > 100
    d = phase5.suite_drill(tmp_path / "d")
    assert R.judge("DRILL", d["metrics"]) is True and d["metrics"]["items"] > 30


def test_blat_runs_small_and_prefetch_hits(tmp_path):
    r = phase5.suite_blat(tmp_path / "b", n_items=1500, n_queries=40)
    assert r["metrics"]["vectors"] >= 1500 and r["metrics"]["prefetch_hit_p95_ms"] < 20


def test_bud_control_the_suite_catches_a_disabled_tact_gate(tmp_path, monkeypatch):
    ok = phase5.suite_bud(tmp_path / "ok", embedder="hash")["metrics"]
    assert ok["do_not_raise_leaks"] == 0 and ok["turns_with_multiple_mentions"] == 0 and ok["coding_items_packed"] == 0

    def always_mention(ctx, row, score, cos, ents):
        return tact.Verdict(row["mem_id"], tact.MENTION_OK, ["gate_disabled"], score)

    monkeypatch.setattr(tact, "judge", always_mention)
    monkeypatch.setattr(tact, "apply_all", lambda ctx, items: ([always_mention(ctx, r, s, c, e) for r, s, c, e in items], []))
    broken = phase5.suite_bud(tmp_path / "broken", embedder="hash")["metrics"]
    assert broken["do_not_raise_leaks"] > 0 or broken["turns_with_multiple_mentions"] > 0
    assert R.judge("BUD", broken) is False


def test_bridge_control_dev_items_are_never_bridged(tmp_path):
    r = phase5.suite_bridge(tmp_path / "br", embedder="hash")
    assert r["metrics"]["dev_items_bridged"] == 0
