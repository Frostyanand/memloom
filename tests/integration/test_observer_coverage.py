"""Observer completeness check: a small model that writes the first decision and closes the list gets one retry."""
import pytest

from evals import runner as R

pytestmark = pytest.mark.integration

DECISIONS = [("metrics export", "Cron"), ("feature flags", "Marshmallow"), ("log rotation", "Minio"), ("schema validation", "Postgres")]


def _item(text, ev):
    return {"type": "fact", "subtype": "decision", "text": text, "verbatim": None, "subject": None, "predicate": None, "object": None,
            "entities": [], "importance": 0.9, "criticality": 0.5, "emotion_label": None, "valence": None, "arousal": None,
            "sensitivity": "normal", "closure_status": None, "valid_from": None, "referenced_date": None, "about_user_life": False,
            "tentative": False, "supersedes": [], "tags": [], "cues": [], "evidence": [ev]}


def _out(n):
    items = [_item(f"The user decided to use {t} for the {p} in the Ember project.", f"e{2 * i + 1}") for i, (p, t) in enumerate(DECISIONS[:n])]
    return {"noop": False, "stream_gist": "decisions", "items": items, "ledger_ops": [], "tag_proposals": []}


@pytest.fixture
def lab(tmp_path):
    lb = R.Lab(tmp_path, embedder="hash")
    yield lb
    lb.close()


def _stream(lab):
    svc = lab.svc
    sid = svc.ingest.open_stream(R.DEV, {"namespace": "dev/ember", "kind": "coding_session"})["stream_id"]
    for p, t in DECISIONS:
        svc.ingest.ingest(R.DEV, {"stream_id": sid, "role": "user", "kind": "message",
                                  "content": f"For the {p} in the Ember project let's go with {t}, because it is simple to operate."})
        svc.ingest.ingest(R.DEV, {"stream_id": sid, "role": "assistant", "kind": "message", "content": f"Understood, I will use {t}."})
    svc.ingest.close_stream(R.DEV, sid)
    return sid


def test_first_partial_answer_is_rejected_and_the_retry_samples_differently(lab):
    svc = lab.svc
    _stream(lab)
    nj = svc.next_job([1])
    assert nj["work"]["options"]["temperature"] == 0
    r = svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": 1, "output": _out(1), "extractor": nj["work"]["extractor"]})
    assert r["ok"] is False and "incomplete: 1 decision items, citing 1 of 4" in r["error"]
    assert svc.db.query("SELECT 1 FROM memory") == []
    nj2 = svc.next_job([1])
    assert nj2["job"]["job_id"] == nj["job"]["job_id"] and nj2["work"]["options"]["temperature"] == 0.2
    r = svc.apply_observation({"job_id": nj2["job"]["job_id"], "gear": 1, "output": _out(1), "extractor": nj2["work"]["extractor"]})
    assert r["ok"] is True                                   # the second answer at a gear is accepted, however partial
    assert len(svc.db.query("SELECT 1 FROM memory")) == 1


def test_a_complete_first_answer_is_accepted_at_once(lab):
    svc = lab.svc
    _stream(lab)
    nj = svc.next_job([1])
    r = svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": 1, "output": _out(4), "extractor": nj["work"]["extractor"]})
    assert r["ok"] is True and len(svc.db.query("SELECT 1 FROM memory")) == 4


def test_a_slice_without_stated_decisions_is_never_rejected(lab):
    svc = lab.svc
    sid = svc.ingest.open_stream(R.DEV, {"namespace": "dev/ember", "kind": "coding_session"})["stream_id"]
    for i in range(5):
        svc.ingest.ingest(R.DEV, {"stream_id": sid, "role": "user", "kind": "message", "content": f"can you show me the diff of file number {i} please"})
    svc.ingest.close_stream(R.DEV, sid)
    nj = svc.next_job([1])
    r = svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": 1, "output": {"noop": True, "stream_gist": "", "items": [],
                                                                                   "ledger_ops": [], "tag_proposals": []},
                               "extractor": nj["work"]["extractor"]})
    assert r["ok"] is True


def test_the_retry_after_an_incomplete_answer_shows_fewer_events_and_the_rest_follows(lab):
    svc = lab.svc
    sid = svc.ingest.open_stream(R.DEV, {"namespace": "dev/ember", "kind": "coding_session"})["stream_id"]
    pairs = DECISIONS + [("job scheduler", "Celery"), ("api pagination", "Traefik")]
    for p, t in pairs:
        svc.ingest.ingest(R.DEV, {"stream_id": sid, "role": "user", "kind": "message", "content": f"For the {p} in the Ember project let's go with {t}, because it is simple."})
        svc.ingest.ingest(R.DEV, {"stream_id": sid, "role": "assistant", "kind": "message", "content": f"Understood, I will use {t}."})
    svc.ingest.close_stream(R.DEV, sid)
    nj = svc.next_job([1])
    assert nj["work"]["messages"][-1]["content"].count("|user]") == 6                     # first call: the whole stream
    r = svc.apply_observation({"job_id": nj["job"]["job_id"], "gear": 1, "output": _out(1), "extractor": nj["work"]["extractor"]})
    assert r["ok"] is False
    nj2 = svc.next_job([1])
    body = nj2["work"]["messages"][-1]["content"]
    assert body.count("|user]") == 4 and body.count("|assistant]") == 4                  # retry: 8 events
    out = _out(4)
    r = svc.apply_observation({"job_id": nj2["job"]["job_id"], "gear": 1, "output": out, "extractor": nj2["work"]["extractor"]})
    assert r["ok"] is True and r["summary"]["next_job"]                                   # the remaining events are queued next
    nj3 = svc.next_job([1])
    assert nj3["work"]["messages"][-1]["content"].count("|user]") == 2
