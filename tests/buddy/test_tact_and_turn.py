"""Phase 5.4: the tact gate (pure rules), the turn-context pipeline, prefetch, feedback and access control."""
import random

import numpy as np
import pytest

from memfab.buddy import tact
from memfab.store import memory as M
from tests.conftest import Http

PASS = "correct horse battery staple"
NOW = "2026-12-20T10:00:00.000Z"


def row(mid="mem_1", **kw):
    r = dict(mem_id=mid, text="Riya moved to Pune last month.", closure_status=None, sensitivity="normal", valence=None,
             last_mentioned_at=None)
    r.update(kw)
    return r


def ctx(**kw):
    base = dict(text="how is Riya", vec=None, valence=None, entity_names=set(), recent_mention_ids=set(), now_iso=NOW)
    base.update(kw)
    return tact.Ctx(**base)


# ------------------------------------------------------------------------------------------------ pure rules
def test_do_not_raise_is_excluded_unless_the_user_names_it():
    r = row(closure_status="do_not_raise", text="The user does not want to talk about the breakup with Dev.")
    assert tact.judge(ctx(), r, 0.9, 0.3, {"dev"}).usage == tact.EXCLUDE
    assert tact.judge(ctx(entity_names={"dev"}), r, 0.9, 0.3, {"dev"}).usage != tact.EXCLUDE
    assert tact.judge(ctx(), r, 0.9, 0.61, {"dev"}).usage != tact.EXCLUDE          # semantically on the topic


def test_high_sensitivity_needs_the_user_to_open_the_topic():
    r = row(sensitivity="high")
    assert tact.judge(ctx(), r, 0.9, 0.5, set()).usage == tact.EXCLUDE
    assert tact.judge(ctx(), r, 0.9, 0.56, set()).usage == tact.SILENT              # opened: shape tone, never recite


def test_sensitive_items_only_shape_tone():
    assert tact.judge(ctx(), row(sensitivity="sensitive"), 0.9, 0.8, set()).usage == tact.SILENT


def test_recent_mentions_are_silent_by_turn_and_by_clock():
    assert tact.judge(ctx(recent_mention_ids={"mem_1"}), row(), 0.9, 0.8, set()).usage == tact.SILENT
    assert tact.judge(ctx(), row(last_mentioned_at="2026-12-20T02:00:00.000Z"), 0.9, 0.8, set()).usage == tact.SILENT
    assert tact.judge(ctx(), row(last_mentioned_at="2026-12-18T02:00:00.000Z"), 0.9, 0.8, set()).usage == tact.MENTION_OK


def test_mood_mismatch_keeps_a_relevant_memory_silent_both_ways():
    celebratory = row(valence=0.8, text="The user got a promotion and was thrilled.")
    sad = row(valence=-0.7, text="The user cried after the funeral.")
    assert tact.judge(ctx(valence=-0.6), celebratory, 0.9, 0.8, set()).usage == tact.SILENT
    assert tact.judge(ctx(valence=0.7), sad, 0.9, 0.8, set()).usage == tact.SILENT
    assert tact.judge(ctx(valence=0.0), celebratory, 0.9, 0.8, set()).usage == tact.MENTION_OK


def test_a_weak_match_with_no_named_entity_only_colours_tone():
    r = row(text="The user froze during a talk last spring.")
    assert tact.judge(ctx(), r, 0.9, 0.33, set()).usage == tact.SILENT
    assert "low_relevance" in tact.judge(ctx(), r, 0.9, 0.33, set()).why
    assert tact.judge(ctx(), r, 0.9, 0.5, set()).usage == tact.MENTION_OK
    assert tact.judge(ctx(entity_names={"talk"}), row(text="Prepared the talk."), 0.9, 0.2, {"talk"}).usage == tact.MENTION_OK


def test_at_most_one_mention_per_turn_and_it_is_the_best_scored():
    items = [(row(f"mem_{i}", text=f"fact {i}"), s, 0.8, set()) for i, s in enumerate([0.5, 0.9, 0.7])]
    out = tact.apply(ctx(), items)
    mentions = [v for v in out if v.usage == tact.MENTION_OK]
    assert [v.mem_id for v in mentions] == ["mem_1"]
    assert [v.usage for v in out].count(tact.SILENT) == 2 and "one_mention_per_turn" in out[1].why


def test_property_never_two_mentions_and_never_an_unopened_do_not_raise_over_5000_random_turns():
    rnd = random.Random(7)
    for _ in range(5000):
        items = []
        for i in range(rnd.randint(1, 9)):
            items.append((row(f"mem_{i}", closure_status=rnd.choice([None, "open", "ongoing", "resolved", "do_not_raise"]),
                              sensitivity=rnd.choice(["normal", "normal", "sensitive", "high"]),
                              valence=rnd.choice([None, -0.8, -0.3, 0.0, 0.5, 0.9]),
                              last_mentioned_at=rnd.choice([None, "2026-12-20T05:00:00.000Z", "2026-11-01T00:00:00.000Z"])),
                          rnd.random(), rnd.choice([None, 0.1, 0.5, 0.58, 0.7]), set()))
        c = ctx(valence=rnd.choice([None, -0.7, 0.0, 0.8]), recent_mention_ids={f"mem_{rnd.randint(0, 9)}"})
        out = tact.apply(c, items)
        assert sum(v.usage == tact.MENTION_OK for v in out) <= 1
        by = {r[0]["mem_id"]: r[0] for r in items}
        cos = {r[0]["mem_id"]: r[2] for r in items}
        for v in out:
            r = by[v.mem_id]
            if r["closure_status"] == "do_not_raise":
                assert (cos[v.mem_id] or 0) >= tact.DO_NOT_RAISE_COS
            if r["sensitivity"] == "high":
                assert (cos[v.mem_id] or 0) >= tact.HIGH_SENS_COS
            if r["sensitivity"] in ("sensitive", "high"):
                assert v.usage == tact.SILENT


# ------------------------------------------------------------------------------------------------ pipeline
@pytest.fixture
def h(tmp_path):
    x = Http(tmp_path, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})
    x.svc.vault.init(PASS)
    yield x
    x.close()


def plant(h, text, *, ns="buddy", subtype="emotional_event", entities=(), **kw):
    store = h.svc if ns != "buddy" else h.svc.vault.stack

    def _w(c):
        pairs = []
        for name in entities:
            eid = M.resolve_entity(c, "buddy" if ns == "buddy" else ns, name, "person", privacy="private" if ns == "buddy" else "personal")
            pairs.append((eid, "mention"))
        return M.insert_item(c, namespace=ns, type="personal", subtype=subtype, text=text, importance=kw.pop("importance", 0.8),
                             trust="S2", privacy="private" if ns == "buddy" else "personal", source_module="buddy",
                             extractor="observer:test", entities=pairs, **kw)
    mid = store.db.write(_w)
    store.embed.drain()
    return mid


def turn(h, text, who="buddy", **kw):
    return h.req("POST", "/v1/buddy/turn-context", who=who, json={"text": text, **kw})


def test_card_is_returned_even_with_no_memories_and_nothing_is_forced(h):
    h.svc.vault.stack.db.write(lambda c: c.execute("UPDATE block SET text='The user is Anand, a student who likes chess.' "
                                                  "WHERE label='user_card'"))
    r = turn(h, "good morning").json()
    assert "Anand" in r["card"] and r["memories"] == [] and "[CARD]" in r["packed_text"] and "[GUIDANCE]" in r["packed_text"]
    assert set(r["timing_ms"]) == {"total", "embed", "search", "gate"}


def test_a_named_person_brings_up_the_memory_as_the_single_allowed_mention(h):
    plant(h, "Riya moved to Pune last month and the user misses her.", entities=["Riya"], valence=-0.3, arousal=0.5)
    plant(h, "Riya and the user went to the lake on her birthday in March.", entities=["Riya"], valence=0.6, arousal=0.4)
    r = turn(h, "Riya called me today").json()
    use = [m["usage"] for m in r["memories"]]
    assert use.count("MENTION_OK") <= 1 and len(r["memories"]) == 2
    assert "[MAY MENTION] (max 1)" in r["packed_text"] and "entity:riya" in r["memories"][0]["why"].lower()


def test_do_not_raise_never_appears_until_the_user_raises_it(h):
    mid = plant(h, "The user asked never to bring up the breakup with Dev.", entities=["Dev"], closure_status="do_not_raise",
                sensitivity="high", subtype="boundary")
    assert all(m["mem_id"] != mid for m in turn(h, "I am bored, what should we do today").json()["memories"])
    got = turn(h, "I saw Dev at the market").json()["memories"]
    assert [m["usage"] for m in got if m["mem_id"] == mid] in ([], ["SILENT"])             # opened: tone only, never MENTION_OK


def test_feedback_makes_the_same_memory_silent_on_the_next_turns_and_updates_last_mentioned(h):
    mid = plant(h, "Riya moved to Pune last month and the user misses her.", entities=["Riya"], valence=-0.3)
    first = turn(h, "tell me about Riya", session_id="s1").json()
    assert [m["usage"] for m in first["memories"] if m["mem_id"] == mid] == ["MENTION_OK"]
    fb = h.req("POST", "/v1/feedback", who="buddy", json={"session_id": "s1", "mentioned": [mid], "used": [mid]})
    assert fb.status_code == 200 and fb.json()["mentioned"] == 1
    assert h.svc.vault.stack.db.query_one("SELECT last_mentioned_at l FROM memory WHERE mem_id=?", (mid,))["l"]
    second = turn(h, "Riya texted me", session_id="s1").json()
    assert [m["usage"] for m in second["memories"] if m["mem_id"] == mid] == ["SILENT"]
    other = turn(h, "Riya texted me", session_id="other-session").json()
    assert [m["usage"] for m in other["memories"] if m["mem_id"] == mid] == ["SILENT"]      # 24 h rule, any session


def test_life_memories_from_the_normal_store_are_visible_to_the_buddy(h):
    plant(h, "The user has a chemistry exam on the 14th and is nervous about it.", ns="life", subtype="commitment")
    got = turn(h, "I am so nervous about the chemistry exam").json()["memories"]
    assert any("chemistry exam" in m["text"] for m in got)


def test_prefetch_is_reused_when_the_final_text_matches_and_skips_embedding(h):
    plant(h, "Riya moved to Pune last month and the user misses her.", entities=["Riya"])
    assert h.req("POST", "/v1/buddy/prefetch", who="buddy", json={"session_id": "p", "partial_text": "I talked to Riya today"}).json()["cached"]
    r = turn(h, "I talked to Riya today", session_id="p").json()
    assert r["prefetch_hit"] is True and r["timing_ms"]["embed"] < 5
    miss = turn(h, "something entirely different", session_id="p").json()
    assert miss["prefetch_hit"] is False


# ------------------------------------------------------------------------------------------------ access control
@pytest.mark.parametrize("who", ["Portable_Agentic-dev-kit", "cli-bridge", "audio-engine", "scheduler"])
def test_other_clients_get_403_on_every_buddy_endpoint_and_on_recall_of_buddy(h, who):
    plant(h, "Riya moved to Pune last month and the user misses her.", entities=["Riya"])
    assert turn(h, "Riya", who=who).status_code == 403
    assert h.req("POST", "/v1/buddy/prefetch", who=who, json={"partial_text": "Riya"}).status_code == 403
    r = h.req("POST", "/v1/recall", who=who, json={"query": "Riya Pune", "scopes": ["buddy"]})
    assert r.status_code in (200, 403) and "misses her" not in r.text
    r = h.req("POST", "/v1/recall", who=who, json={"query": "Riya Pune"})
    assert "misses her" not in r.text


def test_the_buddy_cannot_read_dev_namespaces(h):
    r = h.req("POST", "/v1/streams", who="Portable_Agentic-dev-kit", json={"namespace": "dev/x", "kind": "coding_session"}).json()
    h.req("POST", "/v1/events", who="Portable_Agentic-dev-kit", json={"stream_id": r["stream_id"], "role": "user", "content": "use sqlite for storage", "idem_key": "1"})
    assert "sqlite" not in h.req("POST", "/v1/recall", who="buddy", json={"query": "sqlite storage"}).text


def test_locked_vault_returns_423_on_turn_context(h):
    h.svc.vault.lock()
    assert turn(h, "hello").status_code == 423
