"""Unit tests for Phase 7.1 (SCALE) and Phase 7.2 (PUB public benchmark harness)."""
from __future__ import annotations

import json
from pathlib import Path

from evals import phase7
from evals.public import runner as pub


def test_scale_smoke_2000_items_10_years(tmp_path):
    res = phase7.suite_scale(tmp_path / "scale", n_items=2000, n_queries=40, seed=7, embedder="hash")
    m = res["metrics"]
    assert m["items"] == 2000
    assert m["active_vectors"] > 0 and m["cold_vectors"] > 0
    assert m["recall_p95_ms"] < 150.0
    assert m["context_p95_ms"] < 80.0
    assert m["projected_total_10y_gb"] < 5.0
    assert m["lancedb_needed"] is False
    assert m["earliest_date"].startswith("2016-") or m["earliest_date"].startswith("2017-")


def test_pub_skips_gracefully_without_data(tmp_path):
    res = pub.suite_pub(tmp_path / "pub", tmp_path / "empty_data", embedder="hash")
    assert res["skipped"] is True and res["metrics"] == {}


def test_pub_longmemeval_stratification_and_negative_controls(tmp_path):
    # Create synthetic LongMemEval-S fixture (2 distinct conversations so shuffled control differs)
    data = [
        {
            "question_id": "q1",
            "question_type": "single-session-user",
            "question": "What database did I pick for the billing service?",
            "answer": "PostgreSQL",
            "question_date": "2025/05/10 (Sat) 09:00",
            "haystack_dates": ["2025/04/01 (Tue) 10:00"],
            "haystack_sessions": [[{"role": "user", "content": "For the billing service I picked PostgreSQL yesterday."}]],
        },
        {
            "question_id": "q2",
            "question_type": "knowledge-update",
            "question": "Which city did my sister move to?",
            "answer": "Seattle",
            "question_date": "2025/05/12 (Mon) 11:00",
            "haystack_dates": ["2025/04/05 (Sat) 14:00"],
            "haystack_sessions": [[{"role": "user", "content": "My sister moved to Seattle last month for her new role."}]],
        },
        {
            "question_id": "q3",
            "question_type": "temporal-reasoning",
            "question": "What instrument do I practice on Sundays?",
            "answer": "cello",
            "question_date": "2025/05/15 (Thu) 18:00",
            "haystack_dates": ["2025/04/08 (Tue) 20:00"],
            "haystack_sessions": [[{"role": "user", "content": "Every Sunday morning I practice the cello for an hour."}]],
        },
    ]
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "longmemeval_s_cleaned.json").write_text(json.dumps(data), encoding="utf-8")

    strat = pub.stratify_longmemeval(data * 3, limit=3, seed=1)
    assert len({x["question_type"] for x in strat}) == 3

    res = pub.suite_pub(tmp_path / "pub", data_dir, seed=1, embedder="auto", lme_limit=10)
    m = res["metrics"]
    assert m["cases"] == 3 and m["conversations"] == 3
    assert m["accuracy"] >= 0.66
    assert m["no_memory_control"] == 0.0
    assert m["shuffled_memory_control"] == 0.0
    assert m["margin_vs_controls"] >= 0.66


def test_pub_locomo_loader_and_eval(tmp_path):
    locomo = [
        {
            "conversation": {
                "session_1_date_time": "1:56 pm on 8 May, 2023",
                "session_1": [
                    {"speaker": "Alice", "text": "I adopted a rescue beagle named Biscuit."},
                    {"speaker": "Bob", "text": "That is wonderful!"},
                ],
            },
            "qa": [
                {"question": "What is the name of Alice's rescue beagle?", "answer": "Biscuit", "category": 1},
            ],
        },
        {
            "conversation": {
                "session_1_date_time": "3:10 pm on 9 May, 2023",
                "session_1": [
                    {"speaker": "Carol", "text": "I am training for the Kyoto marathon in autumn."},
                ],
            },
            "qa": [
                {"question": "Which marathon is Carol training for?", "answer": "Kyoto marathon", "category": 2},
            ],
        },
    ]
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "locomo10.json").write_text(json.dumps(locomo), encoding="utf-8")
    res = pub.suite_pub(tmp_path / "pub", data_dir, seed=1, embedder="hash", locomo_convs=2)
    m = res["metrics"]
    assert m["cases"] == 2 and m["conversations"] == 2
    assert m["accuracy"] >= 0.99
    assert m["margin_vs_controls"] >= 0.90


def test_score_answer_cases():
    assert pub.score_answer("The database is PostgreSQL.", "PostgreSQL") == 1.0
    assert pub.score_answer("I don't know.", "PostgreSQL") == 0.0
    assert 0.0 < pub.score_answer("Kyoto", "Kyoto marathon") < 1.0
