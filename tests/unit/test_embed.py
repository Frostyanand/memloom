import numpy as np
import pytest

from memfab.embed.base import HashEmbedder, cosine, doc_text, load_embedder, stem
from memfab.embed.emotion import EmotionPrototypes
from memfab.embed.index import SqliteVecIndex
from memfab.embed.pipeline import EmbedPipeline
from memfab.store import db as dbm, memory as M

E = HashEmbedder(384)


def cos(a, b):
    return float(E.embed([a])[0] @ E.embed([b])[0])


def test_hash_embedder_deterministic_normalized():
    a = E.embed(["The deployment failed because the port was busy"])
    b = E.embed(["The deployment failed because the port was busy"])
    assert a.shape == (1, 384) and a.dtype == np.float32
    assert np.array_equal(a, b)
    assert abs(float(np.linalg.norm(a[0])) - 1.0) < 1e-5
    assert E.embed([""]).shape == (1, 384) and float(np.linalg.norm(E.embed([""])[0])) == 0.0
    assert E.embed([]).shape == (0, 384)


def test_hash_similarity_ordering():
    q = "Which database did we choose for storage?"
    near = "Decided to use SQLite as the storage database."
    far = "The cat sat on the warm windowsill all afternoon."
    assert cos(q, near) > cos(q, far) + 0.15
    assert cos(q, far) < E.min_cos
    assert cos(q, near) > E.min_cos
    assert cos("deploying services", "deployed the service") > 0.5      # stemming
    assert cos("recieve the package", "receive the package") > cos("recieve the package", "send the letter")  # typo tolerance


def test_stem():
    assert stem("deploying") == stem("deployed") == stem("deploys") == stem("deploy")
    assert stem("services") == stem("service") and stem("queries") == stem("query")
    assert stem("cat") == "cat" and stem("files") == stem("file")


def test_doc_text_includes_verbatim_and_cues():
    t = doc_text("Use SQLite.", "we will use SQLite", '["storage engine"]')
    assert "Use SQLite." in t and "we will use SQLite" in t and "cues: storage engine" in t


def test_load_embedder_fallbacks(tmp_path):
    e, note = load_embedder("hash-256", tmp_path)
    assert isinstance(e, HashEmbedder) and e.dim == 256
    e, note = load_embedder("bge-m3-int8", tmp_path)
    assert isinstance(e, HashEmbedder) and "fallback" in note
    e, note = load_embedder("auto", tmp_path)
    assert isinstance(e, HashEmbedder)


def test_emotion_prototypes():
    ep = EmotionPrototypes(E)
    r = ep.classify(E.embed(["I am so anxious and worried about the exam tomorrow"], "query")[0], min_cos=0.2)
    assert r["label"] in ("anxiety", "fear") and r["arousal"] > 0.4
    r = ep.classify(E.embed(["please list the files in the folder"], "query")[0])
    assert r["label"] == "neutral"
    assert r["valence"] == 0.0
    assert set(ep.labels) >= {"joy", "sadness", "anger", "fear", "anxiety", "neutral", "hope"}


# ---- index + pipeline --------------------------------------------------------
@pytest.fixture
def env(tmp_path):
    dbm.migrate(tmp_path / "m.db")
    db = dbm.Database(tmp_path / "m.db")
    pipe = EmbedPipeline(db, E)
    yield db, pipe
    db.close()


def _item(db, text, ns="dev/x", subtype="decision", extractor="observer:t", entities=(), **kw):
    def w(c):
        eids = [(M.resolve_entity(c, ns, n, "tool"), "mention") for n in entities]
        return M.insert_item(c, namespace=ns, type="fact", subtype=subtype, text=text, importance=0.8, trust="S1",
                             privacy="normal", source_module="t", extractor=extractor, evidence=["ev_a"], entities=eids, **kw)
    return db.write(w)


def test_pipeline_embeds_and_searches(env):
    db, pipe = env
    a = _item(db, "Decided to use SQLite for the storage layer.")
    b = _item(db, "The release is scheduled for Friday afternoon.")
    c = _item(db, "Decided to deploy on port 9000.", ns="ops/nightly")
    assert pipe.pending_count() == 3
    s = pipe.drain()
    assert s["embedded"] == 3 and pipe.pending_count() == 0
    conn = db.read()
    q = pipe.embed_query("which database for storage")
    hits = pipe.index.search(conn, q, 5, ["dev"])
    top = conn.execute("SELECT mem_id FROM memory WHERE rowid=?", (hits[0][0],)).fetchone()["mem_id"]
    assert top == a and hits[0][1] > hits[1][1]
    ops_hits = pipe.index.search(conn, q, 5, ["ops"])
    assert [conn.execute("SELECT mem_id FROM memory WHERE rowid=?", (r,)).fetchone()["mem_id"] for r, _ in ops_hits] == [c]
    assert pipe.index.search(conn, q, 5, ["life"]) == []
    assert pipe.vector_of(conn, a).shape == (384,)


def test_tombstoned_text_is_not_relearned(env):
    db, pipe = env
    def tomb(c):
        c.execute("INSERT INTO tombstone(tomb_id, namespace, slot_key, rejected_text, rejected_hash, reason, created_by, created_at)"
                  " VALUES ('tb_1','dev/x',NULL,'The project uses MongoDB for storage.',?, 'wrong','user','2026-01-01T00:00:00.000Z')",
                  (M.text_hash("The project uses MongoDB for storage."),))
    db.write(tomb)
    bad = _item(db, "The project uses MongoDB for storage.")
    ok = _item(db, "The project uses SQLite for storage.")
    user = _item(db, "The project uses MongoDB for storage!!", extractor="user")   # explicit user text is never blocked
    s = pipe.drain()
    assert s["tombstoned"] == 1
    st = {r["mem_id"]: r["status"] for r in db.query("SELECT mem_id, status FROM memory")}
    assert st[bad] == "tombstoned" and st[ok] == "active" and st[user] == "active"
    assert pipe.index.count(db.read()) == 2          # tombstoned item removed from the index


def test_near_duplicate_is_reinforced_not_added(env):
    db, pipe = env
    a = _item(db, "Decided to use SQLite for the storage layer of the memory fabric.", entities=["SQLite"])
    pipe.drain()
    b = _item(db, "Decided to use SQLite for the storage layer of the memory fabric", entities=["SQLite"])
    s = pipe.drain()
    assert s["merged"] == 1
    ra, rb = M.get(db.read(), a), M.get(db.read(), b)
    assert ra["status"] == "active" and ra["evidence_count"] >= 2
    assert rb["status"] == "superseded" and rb["superseded_by"] == a
    # different subtype is never merged
    c = _item(db, "Decided to use SQLite for the storage layer of the memory fabric.", subtype="constraint", entities=["SQLite"])
    assert pipe.drain()["merged"] == 0
    assert M.get(db.read(), c)["status"] == "active"


def test_model_switch_triggers_reembedding(tmp_path):
    dbm.migrate(tmp_path / "m.db")
    db = dbm.Database(tmp_path / "m.db")
    p1 = EmbedPipeline(db, HashEmbedder(384))
    _item(db, "Alpha beta gamma delta.")
    p1.drain()
    assert db.query_one("SELECT COUNT(*) c FROM embedding_meta")["c"] == 1
    p2 = EmbedPipeline(db, HashEmbedder(256))
    assert db.query_one("SELECT COUNT(*) c FROM embedding_meta")["c"] == 0   # everything queued again
    assert p2.drain()["embedded"] == 1
    assert db.query_one("SELECT v FROM kv WHERE k='active_embed_model'")["v"] == "hash-v1-256"
    assert p2.vector_of(db.read(), db.query_one("SELECT mem_id FROM memory")["mem_id"]).shape == (256,)
    db.close()


def test_cold_demote_promote_roundtrip(env):
    db, pipe = env
    a = _item(db, "Decided to cache results on disk.")
    pipe.drain()
    db.write(lambda c: pipe.demote(c, a))
    conn = db.read()
    assert pipe.index.count(conn) == 0
    assert conn.execute("SELECT in_index FROM embedding_meta WHERE mem_id=?", (a,)).fetchone()["in_index"] == 0
    assert pipe.vector_of(conn, a) is not None
    db.write(lambda c: pipe.promote(c, a))
    assert pipe.index.count(db.read()) == 1
    assert db.query_one("SELECT COUNT(*) c FROM memory_vec_cold")["c"] == 0
