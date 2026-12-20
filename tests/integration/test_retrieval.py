"""Retrieval (plan 14), explicit memory operations, context v2, expand."""
import random

import pytest

from memfab import timeutil, tokens
from memfab.retrieval.pack import Section, assemble
from memfab.store import memory as M
from tests.conftest import Http


@pytest.fixture
def h(tmp_path, frozen_clock):
    x = Http(tmp_path)
    x.clock = frozen_clock
    yield x
    x.close()


def seed(h, text, *, ns="dev/jarvis", subtype="decision", typ=None, importance=0.8, trust="S1", status="active",
         entities=(), verbatim=None, kind_of_entity="tool", embed=True, **kw):
    from memfab.observer.schema import SUBTYPE_TYPE

    def w(c):
        pairs = [(M.resolve_entity(c, ns, n, kind_of_entity), "mention") for n in entities]
        return M.insert_item(c, namespace=ns, type=typ or SUBTYPE_TYPE[subtype], subtype=subtype, text=text,
                             verbatim=verbatim, importance=importance, trust=trust, privacy="normal",
                             source_module="t", extractor="observer:t", status=status, entities=pairs,
                             evidence=["ev_x"], **kw)
    mid = h.svc.db.write(w)
    if embed:
        h.svc.embed.drain()
    return mid


def recall(h, q, who="Portable_Agentic-dev-kit", **kw):
    r = h.req("POST", "/v1/recall", who=who, json={"query": q, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def texts(r):
    return [i["text"] for i in r["items"]]


# ---------------------------------------------------------------------------------- basic recall
def test_recall_finds_relevant_and_formats_packet(h):
    a = seed(h, "Decided to use SQLite with a single writer thread for the storage layer.", verbatim="use SQLite")
    seed(h, "The release is scheduled for the first Friday of January.", subtype="milestone")
    seed(h, "Failure: the npm build crashed because the lockfile was stale.", subtype="failure")
    r = recall(h, "which writer design did we decide for the storage layer?")
    assert texts(r)[0].startswith("Decided to use SQLite")
    assert f"(m:{a[-8:]})" in r["packet_text"] and "[FACTS & DECISIONS]" in r["packet_text"]
    assert '"use SQLite"' in r["packet_text"] and "[2026-12-18]" in r["packet_text"]
    assert r["items"][0]["score"] > 0.35 and set(r["items"][0]["channels"]) >= {"C1"}
    assert r["timing_ms"]["total"] >= 0 and "channels" in r["timing_ms"]


def test_abstains_when_nothing_relevant(h):
    seed(h, "Decided to use SQLite with a single writer thread for the storage layer.")
    seed(h, "User prefers dark mode in every editor.", subtype="preference", ns="user/prefs", trust="S0")
    for q in ("what is the name of the user's cat?", "who won the football match last night",
              "tell me about the quarterly sales forecast"):
        r = recall(h, q, who="master")
        assert r["items"] == [] and r["packet_text"].strip() == "", (q, texts(r))


def test_budget_is_a_hard_ceiling(h):
    names = ["billing", "search", "auth", "mailer", "uploader", "exporter", "scheduler", "gateway", "indexer", "notifier",
             "reporter", "importer", "renderer", "tracker", "scanner", "builder", "deployer", "monitor", "archiver", "syncer"]
    for i, nm in enumerate(names):                 # distinct statements (near-identical ones would be merged as duplicates)
        seed(h, f"Decided that the {nm} component uses the shared cache layer with write-through policy and retries.",
             importance=0.9)
    for b in (60, 120, 300, 800):
        r = recall(h, "which component uses the shared cache layer write-through policy", budget=b)
        assert tokens.count(r["packet_text"]) <= b, (b, tokens.count(r["packet_text"]))
    r = recall(h, "which component uses the shared cache layer write-through policy", budget=300)
    assert r["items"] and "[MORE]" in r["packet_text"] or len(r["items"]) >= 3


def test_assemble_never_exceeds_budget_property():
    rnd = random.Random(7)
    for _ in range(200):
        secs = []
        for s in range(rnd.randint(1, 5)):
            lines = [" ".join(rnd.choice(["alpha", "beta", "gamma", "delta", "storage", "decision"]) for _ in range(rnd.randint(3, 60)))
                     + f" (m:{rnd.randint(10**7, 10**8)})" for _ in range(rnd.randint(0, 12))]
            secs.append(Section(f"s{s}", lines, priority=s + 1, header=f"[S{s}]"))
        budget = rnd.choice([30, 80, 200, 600])
        text, info = assemble(secs, budget, 0.10)
        assert tokens.count(text) <= budget


# ---------------------------------------------------------------------------------- scopes
def test_scope_isolation_and_narrowing(h):
    seed(h, "Decided to deploy the nightly job at 02:00 local time.", ns="ops/nightly")
    seed(h, "The user has an anatomy exam next Tuesday and feels nervous.", ns="life", subtype="commitment",
         importance=0.9, trust="S0")
    seed(h, "Decided to deploy the dev server on port 9000.", ns="dev/jarvis")
    dev = recall(h, "deploy decided when and where")
    assert {i["namespace"] for i in dev["items"]} == {"dev/jarvis"}
    assert recall(h, "anatomy exam nervous")["items"] == []
    m = recall(h, "deploy decided", who="master")
    assert {i["namespace"] for i in m["items"]} >= {"dev/jarvis", "ops/nightly"}
    narrowed = recall(h, "deploy decided", who="master", scopes=["ops/*"])
    assert {i["namespace"] for i in narrowed["items"]} == {"ops/nightly"}
    widened = h.req("POST", "/v1/recall", who="Portable_Agentic-dev-kit", json={"query": "anatomy exam", "scopes": ["life"]})
    assert widened.status_code == 403                            # dev-kit may not widen to life: refused, not silently empty
    life = recall(h, "anatomy exam nervous", who="master")
    assert life["items"] and life["items"][0]["namespace"] == "life"
    other = recall(h, "anatomy exam nervous", who="audio-engine")
    assert other["items"] == []


# ---------------------------------------------------------------------------------- statuses / history / tiers / decay
def test_superseded_hidden_unless_historical(h):
    old = seed(h, "The dev server listens on port 8000.", subtype="system_fact")
    new = seed(h, "The dev server listens on port 9000.", subtype="system_fact")
    h.svc.db.write(lambda c: M.supersede(c, old, new))
    now = recall(h, "which port does the dev server listen on")
    assert texts(now) == ["The dev server listens on port 9000."]
    past = recall(h, "which port did the dev server listen on originally")
    assert "The dev server listens on port 8000." in texts(past)
    assert "(superseded)" in past["packet_text"]
    forced = recall(h, "port dev server listen", historical=True)
    assert len(forced["items"]) == 2
    assert "The dev server listens on port 8000." not in texts(recall(h, "port dev server listen", historical=False))


def test_disputed_suppressed_tombstoned_not_returned(h):
    for st in ("disputed", "suppressed", "tombstoned"):
        seed(h, f"Decided to use the {st} database engine for storage.", status=st)
    seed(h, "Decided to use the tentative database engine for storage.", status="tentative")
    r = recall(h, "database engine storage decided")
    assert texts(r) == ["Decided to use the tentative database engine for storage."]
    assert "(tentative)" in r["packet_text"]


def test_cold_tier_excluded_until_asked_and_repromoted(h):
    cold = seed(h, "Decided to archive old build logs into the cold bucket nightly.")
    h.svc.db.write(lambda c: (h.svc.embed.demote(c, cold), c.execute("UPDATE memory SET tier='cold' WHERE mem_id=?", (cold,))))
    assert recall(h, "archive old build logs cold bucket")["items"] == []
    r = recall(h, "archive old build logs cold bucket", include_cold=True)
    assert [i["mem_id"] for i in r["items"]] == [cold]
    h.svc.db.write(lambda c: None)                                  # flush the fire-and-forget access write
    assert h.svc.db.query_one("SELECT tier FROM memory WHERE mem_id=?", (cold,))["tier"] == "warm"
    assert h.svc.embed.index.count(h.svc.db.read()) == 1             # back in the vector index
    assert [i["mem_id"] for i in recall(h, "archive old build logs cold bucket")["items"]] == [cold]


def test_decay_forgets_operational_but_not_core(h):
    h.clock.set("2025-01-01T00:00:00.000Z")
    ops = seed(h, "Session note: the agent restarted the dev server twice.", subtype="session_event", importance=0.6)
    core = seed(h, "Relationship note: the user's sister Maya lives in Lisbon.", subtype="relationship", ns="master",
                importance=0.6, trust="S0")
    h.clock.set("2026-12-18T09:00:00.000Z")
    assert recall(h, "agent restarted the dev server", who="master")["items"] == []
    r = recall(h, "where does the user's sister Maya live", who="master")
    assert [i["mem_id"] for i in r["items"]] == [core]


def test_pinned_bypasses_scoring(h):
    p = seed(h, "Rule: never run destructive commands outside the workspace.", subtype="constraint", importance=0.3,
             trust="S0", tier="pinned")
    seed(h, "Decided to run destructive migrations only inside the workspace.", importance=0.9)
    r = recall(h, "destructive commands workspace")
    assert r["items"][0]["mem_id"] == p


# ---------------------------------------------------------------------------------- channels
def test_entity_channel_links_without_lexical_overlap(h):
    seed(h, "Chose a single-writer design to avoid lock contention.", entities=["Memory Fabric"], kind_of_entity="module")
    seed(h, "Chose a thread pool for the proxy.", entities=["Tool Proxy"], kind_of_entity="module")
    r = recall(h, "anything noteworthy about Memory Fabric?")
    assert r["items"][0]["text"].startswith("Chose a single-writer design")
    assert "C3" in r["items"][0]["channels"] and r["understanding"]["entities"] == ["Memory Fabric"]
    assert all("proxy" not in t for t in texts(r)[:1])


def test_time_channel_uses_referenced_date(h):
    seed(h, "The user committed to submit the report.", subtype="commitment", ns="master", importance=0.8, trust="S0",
         referenced_date="2026-12-17")
    seed(h, "The user committed to attend the workshop.", subtype="commitment", ns="master", importance=0.8, trust="S0",
         referenced_date="2026-11-02")
    r = recall(h, "what did the user commit to yesterday", who="master")
    assert texts(r)[0] == "The user committed to submit the report." and "C4" in r["items"][0]["channels"]
    assert r["understanding"]["time"]
    rng = recall(h, "commitments", who="master", time_range={"from": "2026-11-01", "to": "2026-11-30"})
    assert texts(rng) == ["The user committed to attend the workshop."]


def test_recent_unobserved_raw_channel(h):
    sid = h.req("POST", "/v1/streams", json={"namespace": "dev/jarvis", "kind": "coding_session"}).json()["stream_id"]
    h.req("POST", "/v1/events", json={"stream_id": sid, "role": "user", "content": "The staging database password rotation job is failing nightly."})
    r = recall(h, "password rotation job failing")
    assert r["items"] and r["items"][0]["mem_id"].startswith("ev:") and "[RECENT, NOT YET DIGESTED]" in r["packet_text"]
    h.svc.db.write(lambda c: c.execute("UPDATE stream SET observed_seq=last_seq"))
    assert recall(h, "password rotation job failing")["items"] == []         # digested -> raw channel is quiet


def test_diversity_caps_near_identical_items_per_task(h):
    for i in range(6):
        seed(h, f"Decided to cache the build results on disk in folder variant {i} for faster rebuilds.", task_id="tk_1")
    seed(h, "Decided to cache npm downloads on disk to speed up installs.", task_id="tk_2")
    r = recall(h, "decided cache build results on disk faster rebuilds")
    same = [i for i in r["items"] if "build results" in i["text"]]
    assert 1 <= len(same) <= 3


# ---------------------------------------------------------------------------------- usage + feedback + expand
def test_access_log_feedback_and_reinforcement(h):
    a = seed(h, "Decided to use SQLite with a single writer thread for the storage layer.")
    r = recall(h, "storage layer SQLite writer")
    h.svc.db.write(lambda c: None)
    log = h.svc.db.query("SELECT * FROM access_log WHERE mem_id=?", (a,))
    assert len(log) == 1 and log[0]["packed"] == 1 and log[0]["client_id"] == "Portable_Agentic-dev-kit" and log[0]["used"] is None
    fb = h.req("POST", "/v1/feedback", json={"intent": "recall", "used": [a[-8:]], "mentioned": []})
    assert fb.status_code == 200 and fb.json()["used"] == 1
    row = h.svc.db.query_one("SELECT use_count u, last_used_at l FROM memory WHERE mem_id=?", (a,))
    assert row["u"] == 1 and row["l"]
    assert h.svc.db.query_one("SELECT used FROM access_log WHERE mem_id=?", (a,))["used"] == 1
    assert h.req("POST", "/v1/feedback", json={"used": ["mem_nope"]}).status_code == 404


def test_expand_item_versions_raw_and_short_ids(h):
    sid = h.req("POST", "/v1/streams", json={"namespace": "dev/jarvis", "kind": "coding_session"}).json()["stream_id"]
    ev = h.req("POST", "/v1/events", json={"stream_id": sid, "role": "user", "content": "Use port 9000 from now on, final."}).json()["results"][0]["event_id"]
    old = seed(h, "The dev server listens on port 8000.", subtype="system_fact")
    new = seed(h, "The dev server listens on port 9000.", subtype="system_fact")
    h.svc.db.write(lambda c: (M.supersede(c, old, new), c.execute("INSERT INTO provenance(mem_id, event_id) VALUES (?,?)", (new, ev))))
    r = h.req("GET", f"/v1/memories/{new[-8:]}").json()
    assert r["mem_id"] == new and r["text"].endswith("9000.")
    v = h.req("GET", f"/v1/memories/m:{new[-8:]}?depth=versions").json()
    assert [x["mem_id"] for x in v["versions"]] == [old, new] and v["versions"][0]["status"] == "superseded"
    raw = h.req("GET", f"/v1/memories/{new}?depth=raw").json()
    assert raw["evidence"][0]["text"] == "Use port 9000 from now on, final."
    assert h.req("GET", f"/v1/memories/{ev[-8:]}").json()["event_id"] == ev                 # events still resolve
    assert h.req("GET", "/v1/memories/mem_missing").status_code == 404
    assert h.req("GET", f"/v1/memories/{new}", who="audio-engine").status_code == 404        # out of scope -> not found


# ---------------------------------------------------------------------------------- explicit operations
def test_remember_trust_and_scopes(h):
    r = h.req("POST", "/v1/memories", json={"namespace": "dev/jarvis", "subtype": "preference",
                                            "text": "The owner prefers tabs over spaces in C# files.", "origin": "user"})
    assert r.status_code == 200 and r.json()["trust"] == "S0" and r.json()["status"] == "active" and r.json()["created"]
    again = h.req("POST", "/v1/memories", json={"namespace": "dev/jarvis", "subtype": "preference",
                                                "text": "the owner prefers tabs over spaces in c# files"})
    assert again.json()["created"] is False and again.json()["mem_id"] == r.json()["mem_id"]
    cli = h.req("POST", "/v1/memories", who="cli-bridge", json={"namespace": "dev/jarvis", "subtype": "system_fact",
                                                                "text": "The build output folder is dist/.", "origin": "user"})
    assert cli.json()["trust"] == "S2"                         # cli-bridge is not user facing
    assert h.req("POST", "/v1/memories", json={"namespace": "life", "subtype": "life_event",
                                               "text": "The user moved to a new apartment."}).status_code == 403
    assert h.req("POST", "/v1/memories", json={"namespace": "dev/jarvis", "subtype": "nonsense", "text": "x" * 20}).status_code == 400
    assert h.req("POST", "/v1/memories", json={"namespace": "dev/jarvis", "subtype": "decision", "text": "short"}).status_code == 400
    assert recall(h, "owner prefers tabs spaces C# files")["items"][0]["mem_id"] == r.json()["mem_id"]


def test_share_to_life_requires_origin_user_and_scope(h):
    ok = h.req("POST", "/v1/memories", who="master", json={"namespace": "master", "subtype": "life_event",
                                                          "text": "The user has a driving test on Monday.", "origin": "user",
                                                          "share_to_life": True})
    assert ok.status_code == 200 and ok.json()["life_copy"]
    life = h.svc.db.query_one("SELECT * FROM memory WHERE mem_id=?", (ok.json()["life_copy"],))
    assert life["namespace"] == "life" and life["privacy"] == "personal" and life["bridged_from"] == ok.json()["mem_id"]
    assert h.req("POST", "/v1/memories", who="scheduler", json={"namespace": "ops/x", "subtype": "life_event",
                                                               "text": "The user has a driving test on Monday.",
                                                               "share_to_life": True}).status_code == 403


def test_correct_supersedes_and_blocks_relearning(h):
    old = seed(h, "The storage engine is MongoDB for the memory fabric.", subtype="system_fact", trust="S2")
    r = h.req("POST", f"/v1/memories/{old[-8:]}/correct", json={"new_text": "The storage engine is SQLite for the memory fabric.",
                                                                 "reason": "wrong database"})
    assert r.status_code == 200 and r.json()["trust"] == "S0"
    new = r.json()["mem_id"]
    assert M.get(h.svc.db.read(), old)["status"] == "superseded" and M.get(h.svc.db.read(), old)["superseded_by"] == new
    assert h.svc.db.query_one("SELECT COUNT(*) c FROM tombstone")["c"] == 1
    # an agent trying to re-assert the rejected value is refused
    blocked = h.req("POST", "/v1/memories", who="cli-bridge", json={"namespace": "dev/jarvis", "subtype": "system_fact",
                                                                    "text": "The storage engine is MongoDB for the memory fabric."})
    assert blocked.status_code == 409
    # an observer-produced copy is dropped by the gate (hash tombstone)
    h.svc.embed.drain()
    assert "MongoDB" not in " ".join(texts(recall(h, "which storage engine does the memory fabric use")))
    # lower trust cannot correct an S0 item
    s0 = seed(h, "The owner requires Windows-only tooling for the fabric.", subtype="constraint", trust="S0")
    assert h.req("POST", f"/v1/memories/{s0[-8:]}/correct", who="cli-bridge",
                 json={"new_text": "The owner requires Linux-only tooling for the fabric."}).status_code in (403, 404)


def test_pin_unpin_suppress_closure(h):
    a = seed(h, "Decided to keep the raw logs forever on local disk.", subtype="decision")
    p = h.req("POST", f"/v1/memories/{a[-8:]}/pin").json()
    assert p["tier"] == "pinned" and p["retention_class"] == "core"
    u = h.req("POST", f"/v1/memories/{a[-8:]}/unpin").json()
    assert u["tier"] == "hot" and u["retention_class"] == "project"
    assert h.req("POST", f"/v1/memories/{a[-8:]}/pin", who="cli-bridge").status_code in (403, 404)
    s = h.req("POST", f"/v1/memories/{a[-8:]}/suppress").json()
    assert s["status"] == "suppressed" and recall(h, "raw logs forever local disk")["items"] == []
    assert h.req("POST", f"/v1/memories/{a[-8:]}/unsuppress").json()["status"] == "active"
    assert recall(h, "raw logs forever local disk")["items"]
    c = seed(h, "The user promised to call the bank about the loan.", subtype="commitment", ns="master", trust="S0")
    assert M.get(h.svc.db.read(), c)["retention_class"] == "durable"
    r = h.req("POST", f"/v1/memories/{c[-8:]}/closure", who="master", json={"closure_status": "resolved"}).json()
    assert r["closure_status"] == "resolved" and r["retention_class"] == "operational"
    assert h.req("POST", f"/v1/memories/{c[-8:]}/closure", who="master", json={"closure_status": "bogus"}).status_code == 400


# ---------------------------------------------------------------------------------- context v2
def test_resume_task_packet_has_decisions_and_failures(h):
    h.req("POST", "/v1/tasks", json={"namespace": "dev/jarvis", "title": "Build exporter", "task_id": "tk_x",
                                    "intent": "export CSV reports", "plan": ["Design", "Implement"]})
    seed(h, "Decided to export CSV only, no Excel.", verbatim="CSV only, no Excel", task_id="tk_x")
    seed(h, "Failure: the first export attempt crashed on unicode names; cause was the default cp1252 encoding.",
         subtype="failure", task_id="tk_x")
    seed(h, "Lesson: always open CSV files with encoding utf-8 on Windows exporters.", subtype="lesson", importance=0.8,
         ns="dev/jarvis")
    seed(h, "User prefers concise commit messages.", subtype="preference", ns="user/prefs", trust="S0")
    r = h.req("POST", "/v1/context", json={"intent": "resume_task", "task_id": "tk_x"}).json()
    pk = r["packet_text"]
    assert "[DECISIONS]" in pk and '"CSV only, no Excel" — Decided to export CSV only' in pk
    assert "[FAILURES & LESSONS]" in pk and "cp1252" in pk and "utf-8" in pk
    assert "concise commit messages" in pk
    assert pk.index("[TASK") < pk.index("[DECISIONS]") < pk.index("[FAILURES & LESSONS]")
    assert len(r["items"]) >= 4 and tokens.count(pk) <= 2500


def test_routine_and_master_packets_use_items(h):
    h.req("POST", "/v1/routines", who="master", json={"routine_id": "daily-mail", "title": "Daily mail"})
    seed(h, "Lesson: the mail site needs a 5 second wait after login before the inbox loads.", ns="ops/daily-mail",
         subtype="lesson")
    seed(h, "User prefers answers in English.", subtype="preference", ns="user/prefs", trust="S0")
    run = h.req("POST", "/v1/routines/daily-mail/runs", who="master", json={}).json()
    assert "[ROUTINE LESSONS & PROCEDURES]" in run["packet"] and "5 second wait" in run["packet"]
    assert "answers in English" in run["packet"]
    seed(h, "The user has a chemistry exam.", ns="life", subtype="commitment", trust="S0", importance=0.9,
         referenced_date="2026-12-22")
    seed(h, "The user felt tired after the move.", ns="life", subtype="user_state", trust="S0", importance=0.8)
    mb = h.req("POST", "/v1/context", who="master", json={"intent": "master_brief"}).json()["packet_text"]
    assert "[COMMITMENTS]" in mb and "chemistry exam" in mb and "[LIFE, LAST 7 DAYS]" in mb
    dev = h.req("POST", "/v1/context", json={"intent": "master_brief"}).json()["packet_text"]
    assert "chemistry" not in dev                                           # dev-kit cannot read life
