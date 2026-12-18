import threading

import pytest

from memfab.store import db as dbm

pytestmark = pytest.mark.unit


@pytest.fixture
def mdb(tmp_path):
    p = tmp_path / "memory.db"
    v = dbm.migrate(p)
    assert v >= 1
    d = dbm.Database(p)
    yield d
    d.close()


def test_migrate_creates_schema_and_is_idempotent(tmp_path):
    p = tmp_path / "m.db"
    latest = max(v for v, _ in dbm.migration_files())
    assert dbm.migrate(p) == latest
    assert dbm.migrate(p) == latest
    c = dbm.connect(p)
    names = {r[0] for r in c.execute("select name from sqlite_master")}
    for t in ("stream", "event_index", "event_fts", "memory", "memory_fts", "task", "artifact", "job",
              "change_log", "api_client", "routine", "tombstone", "block"):
        assert t in names, t
    assert c.execute("pragma journal_mode").fetchone()[0] == "wal"
    c.close()


def test_migration_backup_when_upgrading(tmp_path):
    p = tmp_path / "m.db"
    extra = tmp_path / "mig"
    extra.mkdir()
    (extra / "0001_init.sql").write_text((dbm.MIGRATIONS_DIR / "0001_init.sql").read_text(encoding="utf-8"), encoding="utf-8")
    dbm.migrate(p, directory=extra)
    (extra / "0002_more.sql").write_text("CREATE TABLE more (a INTEGER);")
    bk = tmp_path / "bk"
    assert dbm.migrate(p, backup_dir=bk, directory=extra) == 2
    assert list(bk.glob("*.db"))


def test_failed_migration_rolls_back(tmp_path):
    p = tmp_path / "m.db"
    extra = tmp_path / "mig"
    extra.mkdir()
    (extra / "0001_a.sql").write_text("CREATE TABLE a (x INTEGER);")
    dbm.migrate(p, directory=extra)
    (extra / "0002_bad.sql").write_text("CREATE TABLE b (x INTEGER); CREATE TABLE a (x INTEGER);")
    with pytest.raises(Exception):
        dbm.migrate(p, directory=extra)
    c = dbm.connect(p)
    assert dbm.current_version(c) == 1
    assert not c.execute("select 1 from sqlite_master where name='b'").fetchone()
    c.close()


def test_writer_serializes_and_returns(mdb):
    def ins(i):
        def fn(c):
            c.execute("INSERT INTO kv(k,v) VALUES (?,?)", (f"k{i}", "v"))
            return i
        return fn

    results = []
    ths = [threading.Thread(target=lambda i=i: results.append(mdb.write(ins(i)))) for i in range(50)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert sorted(results) == list(range(50))
    assert mdb.query_one("select count(*) c from kv")["c"] == 50


def test_writer_rolls_back_on_error(mdb):
    def bad(c):
        c.execute("INSERT INTO kv(k,v) VALUES ('x','1')")
        raise ValueError("boom")

    with pytest.raises(ValueError):
        mdb.write(bad)
    assert mdb.query_one("select count(*) c from kv where k='x'")["c"] == 0
    # writer still alive
    mdb.write(lambda c: c.execute("INSERT INTO kv(k,v) VALUES ('y','1')"))
    assert mdb.query_one("select count(*) c from kv where k='y'")["c"] == 1


async def test_awrite(mdb):
    r = await mdb.awrite(lambda c: c.execute("INSERT INTO kv(k,v) VALUES ('a','1')").rowcount)
    assert r == 1


def test_backup_vacuum_into(mdb, tmp_path):
    mdb.write(lambda c: c.execute("INSERT INTO kv(k,v) VALUES ('z','1')"))
    dest = mdb.backup_to(tmp_path / "bk" / "m.db")
    c = dbm.connect(dest, load_vec=False)
    assert c.execute("select v from kv where k='z'").fetchone()[0] == "1"
    c.close()
    # writer still works after backup
    mdb.write(lambda c: c.execute("INSERT INTO kv(k,v) VALUES ('after','1')"))


def test_vec_extension_available(mdb):
    assert mdb.query_one("select vec_version() v")["v"].startswith("v")
