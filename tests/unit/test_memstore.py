import pytest

from memfab import config, timeutil
from memfab.store import db as dbm, memory as M, retention as R, tags as T

CFG = config.load_config(None, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})


@pytest.fixture
def conn(tmp_path):
    dbm.migrate(tmp_path / "m.db")
    c = dbm.connect(tmp_path / "m.db")
    T.seed_tags(c)
    yield c
    c.close()


# ---- retention (plan 17.1) -------------------------------------------------
@pytest.mark.parametrize("sub,imp,kw,expect", [
    ("autobiographical", 0.5, {}, "core"), ("boundary", 0.2, {}, "core"), ("relationship", 0.5, {}, "core"),
    ("decision", 0.9, {"sensitivity": "high"}, "core"), ("emotional_event", 0.5, {"arousal": 0.7}, "core"),
    ("emotional_event", 0.85, {}, "core"), ("emotional_event", 0.5, {"arousal": 0.3}, "durable"),
    ("user_fact", 0.5, {}, "durable"), ("lesson", 0.5, {}, "durable"), ("procedure", 0.6, {}, "durable"),
    ("commitment", 0.5, {"closure_status": "open"}, "durable"), ("commitment", 0.5, {"closure_status": "resolved"}, "operational"),
    ("user_state", 0.8, {}, "durable"), ("user_state", 0.5, {}, "operational"),
    ("decision", 0.8, {"namespace": "user/prefs"}, "durable"), ("decision", 0.8, {"namespace": "master"}, "durable"),
    ("decision", 0.8, {"namespace": "dev/jarvis"}, "project"), ("failure", 0.5, {"namespace": "dev/x"}, "project"),
    ("session_event", 0.5, {}, "operational"), ("conversation_event", 0.2, {}, "operational"),
    ("lesson", 0.2, {}, "durable"),
])
def test_classify(sub, imp, kw, expect):
    assert R.classify(sub, importance=imp, **kw) == expect


def test_classify_pinned_and_ephemeral():
    assert R.classify("failure", importance=0.5, pinned=True) == "core"
    assert R.classify("world_fact", importance=0.3, namespace="dev/x") == "project"  # matched by table before ephemeral


def test_decay_golden_values():
    assert R.decay(0, "ephemeral", CFG) == 1.0
    assert R.decay(3, "ephemeral", CFG) == pytest.approx(0.5)
    assert R.decay(14, "operational", CFG) == pytest.approx(0.5)
    assert R.decay(730, "durable", CFG) == pytest.approx(0.5)
    assert R.decay(100000, "durable", CFG) == 0.5          # floor
    assert R.decay(100000, "core", CFG) == 1.0
    assert R.decay(180, "project", CFG, project_open=True) == pytest.approx(0.5)
    assert R.decay(30, "project", CFG, project_open=False) == pytest.approx(0.5)
    assert R.decay(10000, "project", CFG, project_open=False) == 0.05


def test_tier_rules():
    assert R.tier_for(0.9, "core", 0.95, pinned=False, used_last_30d=False) == "pinned"
    assert R.tier_for(0.31, "project", 0.5, pinned=False, used_last_30d=False) == "hot"
    assert R.tier_for(0.01, "project", 0.5, pinned=False, used_last_30d=True) == "hot"
    assert R.tier_for(0.1, "project", 0.5, pinned=False, used_last_30d=False) == "warm"
    assert R.tier_for(0.01, "project", 0.5, pinned=False, used_last_30d=False) == "cold"
    assert R.tier_for(0.01, "core", 0.5, pinned=False, used_last_30d=False) == "warm"  # core never below warm


# ---- tags -----------------------------------------------------------------
def test_seed_tags_idempotent_and_hierarchical(conn):
    assert conn.execute("SELECT COUNT(*) c FROM tag").fetchone()["c"] == len(T.SEED_TAGS)
    assert T.seed_tags(conn) == 0
    assert conn.execute("SELECT parent FROM tag WHERE tag='tech/gpu/cuda'").fetchone()["parent"] == "tech/gpu"
    assert conn.execute("SELECT parent FROM tag WHERE tag='tech'").fetchone()["parent"] is None
    orphans = conn.execute("SELECT COUNT(*) c FROM tag t WHERE parent IS NOT NULL AND NOT EXISTS "
                           "(SELECT 1 FROM tag p WHERE p.tag=t.parent)").fetchone()["c"]
    assert orphans == 0


def test_tag_alias_and_unknown_dropped(conn):
    conn.execute("INSERT INTO tag_alias(alias, tag) VALUES ('py', 'tech/python')")
    assert T.resolve(conn, "py") == "tech/python"
    assert T.resolve(conn, "Tech/Python") == "tech/python"
    assert T.resolve(conn, "nonsense") is None
    mid = M.insert_item(conn, namespace="dev/x", type="fact", subtype="system_fact", text="Uses sqlite for storage.",
                        importance=0.6, trust="S1", privacy="normal", source_module="t", extractor="t",
                        tag_names=["py", "tech/sqlite", "nonsense", "py"])
    got = {r["tag"] for r in conn.execute("SELECT tag FROM mem_tag WHERE mem_id=?", (mid,))}
    assert got == {"tech/python", "tech/sqlite"}
    assert conn.execute("SELECT usage FROM tag WHERE tag='tech/python'").fetchone()["usage"] == 1


def test_tag_proposals_need_active_parent(conn):
    assert T.propose(conn, "tech/rust", "tech", "Rust language") is True
    assert conn.execute("SELECT status FROM tag WHERE tag='tech/rust'").fetchone()["status"] == "proposed"
    assert T.resolve(conn, "tech/rust") is None            # not usable until accepted
    assert T.propose(conn, "weird", "no-such-parent", "x") is False
    assert T.propose(conn, "tech/python", "tech", "dup") is False


# ---- text normalisation, hashing ---------------------------------------------
def test_text_hash_ignores_case_quotes_punct():
    a = M.text_hash("The user prefers  “dark mode”.")
    b = M.text_hash("the user prefers \"dark mode\"")
    assert a == b
    assert a != M.text_hash("The user prefers light mode")


# ---- entities --------------------------------------------------------------
def test_entity_exact_alias_fuzzy_create(conn):
    e1 = M.resolve_entity(conn, "dev/jarvis", "Memory Fabric", "module")
    assert M.resolve_entity(conn, "dev/jarvis", "memory   fabric", "module") == e1
    e2 = M.resolve_entity(conn, "dev/jarvis", "Memory Fabrik", "module")   # fuzzy >= 92
    assert e2 == e1
    assert M.resolve_entity(conn, "dev/jarvis", "memory fabrik", "module") == e1  # alias hit now
    assert M.resolve_entity(conn, "dev/jarvis", "Core Broker", "module") != e1
    assert M.resolve_entity(conn, "dev/other", "Memory Fabric", "module") != e1   # other project root
    assert M.resolve_entity(conn, "dev/jarvis", "zzz unknown", "module", create=False) is None


def test_person_entities_shared_with_user_root(conn):
    p = M.resolve_entity(conn, "user/prefs", "Maya", "person")
    assert M.resolve_entity(conn, "dev/jarvis", "Maya", "person") == p


# ---- items, supersession chain, reinforcement ----------------------------------
def _mk(conn, text, ns="dev/x", **kw):
    base = dict(namespace=ns, type="fact", subtype="decision", text=text, importance=0.8, trust="S0",
                privacy="normal", source_module="t", extractor="t", evidence=["ev_1"])
    base.update(kw)
    return M.insert_item(conn, **base)


def test_insert_item_populates_everything(conn):
    e = M.resolve_entity(conn, "dev/x", "SQLite", "tool")
    mid = _mk(conn, "Decided to use SQLite for storage because it is embedded.", verbatim="use SQLite",
              entities=[(e, "subject")], cues=["storage engine"], tag_names=["tech/sqlite"])
    row = M.get(conn, mid)
    assert row["retention_class"] == "project" and row["tier"] == "hot" and row["status"] == "active"
    assert conn.execute("SELECT COUNT(*) c FROM provenance WHERE mem_id=?", (mid,)).fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM mem_entity WHERE mem_id=?", (mid,)).fetchone()["c"] == 1
    hit = conn.execute("SELECT mem_id FROM memory_fts WHERE memory_fts MATCH 'storage'").fetchall()
    assert [r["mem_id"] for r in hit] == [mid]
    assert conn.execute("SELECT mem_id FROM memory_fts WHERE memory_fts MATCH 'cues:engine'").fetchone()


def test_supersession_chain_and_resolve_id(conn):
    a = _mk(conn, "Port is 8000.")
    b = _mk(conn, "Port is 9000.")
    c = _mk(conn, "Port is 9100.")
    M.supersede(conn, a, b, "2026-01-01T00:00:00.000Z")
    M.supersede(conn, b, c)
    assert [r["mem_id"] for r in M.chain(conn, b)] == [a, b, c]
    assert [r["mem_id"] for r in M.chain(conn, c)] == [a, b, c]
    assert M.get(conn, a)["status"] == "superseded" and M.get(conn, a)["valid_to"] == "2026-01-01T00:00:00.000Z"
    assert M.get(conn, b)["valid_to"] is not None
    assert [r["mem_id"] for r in M.resolve_id(conn, "m:" + c[-8:])] == [c]
    assert M.resolve_id(conn, c) and M.resolve_id(conn, "abc") == []


def test_reinforce_counts_only_new_evidence(conn):
    a = _mk(conn, "Tests live in tests/.", evidence=["ev_1"])
    M.reinforce(conn, a, ["ev_1", "ev_2"])
    assert M.get(conn, a)["evidence_count"] == 2
    assert conn.execute("SELECT COUNT(*) c FROM provenance WHERE mem_id=?", (a,)).fetchone()["c"] == 2


def test_slot_key_and_trust_helpers():
    assert M.make_slot_key("dev/x", "en_1", " Default Port ") == "dev/x|en_1|default port"
    assert M.make_slot_key("dev/x", None, "p") is None
    assert M.best_trust(["S2", "S1", "S3"]) == "S1" and M.best_trust([]) == "S3"
    assert M.trust_rank("S0") < M.trust_rank("S2")
