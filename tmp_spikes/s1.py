import sqlite3, sys, time, struct, random
print(sys.version)
print("sqlite", sqlite3.sqlite_version)
c = sqlite3.connect(":memory:")
c.execute("create virtual table t using fts5(x, tokenize='porter unicode61')")
print("fts5 ok")
print("enable_load_extension" , hasattr(c, "enable_load_extension"))
import sqlite_vec
c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)
print("vec", c.execute("select vec_version()").fetchone())
for ddl in ["create virtual table v using vec0(mem_rowid integer primary key, ns_bucket text partition key, embedding float[8] distance_metric=cosine)",
            "create virtual table v2 using vec0(embedding float[8] distance_metric=cosine)"]:
    try:
        c.execute(ddl); print("OK", ddl[:60])
    except Exception as e: print("FAIL", ddl[:60], e)
import numpy as np
dim=384; n=100000
c.execute(f"create virtual table big using vec0(mem_rowid integer primary key, ns_bucket text partition key, embedding float[{dim}] distance_metric=cosine)")
rng=np.random.default_rng(1)
t=time.time()
for i in range(0,n,5000):
    rows=[(i+j+1, "dev" if (i+j)%2 else "ops", rng.standard_normal(dim).astype("float32").tobytes()) for j in range(5000)]
    c.executemany("insert into big(mem_rowid, ns_bucket, embedding) values (?,?,?)", rows)
print("insert", round(time.time()-t,1),"s")
q=rng.standard_normal(dim).astype("float32").tobytes()
ts=[]
for _ in range(10):
    t=time.time(); r=c.execute("select mem_rowid, distance from big where embedding match ? and k=50 and ns_bucket='dev'", (q,)).fetchall(); ts.append((time.time()-t)*1000)
print("knn bucket filter ms", [round(x) for x in ts], len(r))
