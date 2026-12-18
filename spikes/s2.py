import importlib, os, tempfile
for name in ["sqlcipher3", "sqlcipher3_wheels"]:
    try:
        m = importlib.import_module(name)
    except Exception as e:
        print(name, "import FAIL", e); continue
    print(name, "imported", getattr(m,"__file__",None))
    try:
        d = tempfile.mkdtemp(); p = os.path.join(d, "v.db")
        dbmod = getattr(m, "dbapi2", m)
        c = dbmod.connect(p)
        key = os.urandom(32).hex()
        c.execute(f"PRAGMA key=\"x'{key}'\"")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("create virtual table f using fts5(x)")
        c.execute("insert into f values ('hello encrypted world')")
        c.commit()
        print(" fts5 select", c.execute("select * from f where f match 'encrypted'").fetchall())
        print(" cipher_version", c.execute("PRAGMA cipher_version").fetchone())
        bk = os.path.join(d, "bk.db")
        c.execute(f"VACUUM INTO '{bk}'")
        raw = open(bk,'rb').read(16)
        print(" backup header", raw, "encrypted" if raw[:6] != b"SQLite" else "PLAIN")
        c.close()
        raw2 = open(p,'rb').read(16); print(" main header", raw2[:6] != b"SQLite" and "encrypted" or "PLAIN")
    except Exception as e:
        print(name, "test FAIL", repr(e))
