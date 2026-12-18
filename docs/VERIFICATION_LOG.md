# Verification log (spikes and decisions)

| Date | Spike | Result | Decision |
|---|---|---|---|
| 2026-12-18 | S1 sqlite-vec | Python 3.12.4, SQLite 3.45.3, FTS5 yes, `enable_load_extension` yes, sqlite-vec 0.1.9 loads. `vec0` with `ns_bucket text partition key` + `distance_metric=cosine` works. KNN k=50 with bucket filter on 100K x 384-d: ~30 ms (29-45 ms). | Use sqlite-vec with partition key (no `apsw` fallback needed). Embed-dim will be re-measured after the bake-off. |
| 2026-12-18 | S2 SQLCipher | `sqlcipher3` 0.6.5 wheel installs on Windows/py3.12; cipher 4.20.0 community; FTS5 works, WAL works, `VACUUM INTO` of an encrypted DB yields an encrypted copy; files have no SQLite header. (`sqlcipher3-binary` has no cp312 win wheel; `sqlcipher3-wheels` not used.) | **SQLCipher** for `vault.db`. Field-level AES-GCM fallback (plan 18.2) kept as a documented option only. |
| 2026-12-18 | S3 ONNX CPU latency | Deferred to Phase 2 task 2.6 (needs model downloads, owner approval of the model list). | Embedder default stays `bge-m3-int8` / 1024 until the bake-off. |
| 2026-12-18 | S4 Core contract | Read from source; see `CORE_CONTRACT.md`. CPU-only supported (`runtime_preference: cpu_ram`). Live lease test deferred. | Use `cpu_ram` for Gear 1. |
| 2026-12-18 | S5 cloud-router | Deferred to Phase 3 (Gear 3). | Use the configured slug; fall back to chat slug. |
| 2026-12-18 | S6 DPAPI/idle/priority | `CryptProtectData` roundtrip ok via ctypes; `GetLastInputInfo` ok; psutil BELOW_NORMAL ok; physical cores 16 / logical 24 on this machine. | As planned. |
