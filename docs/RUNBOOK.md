# Memory Fabric — Operator Runbook

Operational procedures for running, monitoring, backing up, restoring, recovering, and troubleshooting `memory-fabric` (`modules/memory-subsystem/`).

---

## 1. Layout & Key Paths

| Environment | Workspace root |
|---|---|
| Inside Jarvis fabric | `workspaces/memory-fabric/` |
| Standalone | `modules/memory-subsystem/workspace/` |

Inside the workspace:
- `memory.db` (+ `-wal`, `-shm`) — main SQLite database (WAL, FTS5, `sqlite-vec`).
- `vault.db` — encrypted SQLCipher companion database (buddy only).
- `raw/YYYY/MM/<stream>.jsonl` (and `.jsonl.zst` after 90 days) — lossless append-only event log.
- `blobs/` — content-addressed zstd-compressed large tool outputs (> 16 KB).
- `backups/daily/` — daily rotated backups (`memory-YYYYMMDD.db`, `memory-YYYYMMDD-prerun.db`, encrypted `vault-YYYYMMDD.db`).
- `clients/<id>.token` — per-client bearer tokens (ACL'd to the current Windows user).
- `keys/vault.key.dpapi` — DPAPI-protected vault master key (tied to this Windows user profile).
- `keys/recovery-kit.txt` — passphrase-wrapped recovery kit (**move a copy off this PC!**).
- `erase.log.jsonl` / `erase.vault.log.jsonl` — hash-only logs re-applied when restoring old backups.
- `logs/memfab-api.log`, `memfab-api.err.log`, `worker.log`, `gear.log`, `egress.log`.
- `spool/` — offline client queue drained on startup and every 30 s.
- `views/` — generated Markdown views (PLAN.md, TASKS.md, etc.).

---

## 2. Normal Operations

All commands run from `modules/memory-subsystem/`:

```powershell
# First-time setup (creates .venv via uv, runs migrations, seeds blocks, issues default client tokens)
.\SETUP.bat

# Start / check / stop
.\START.bat
.\CHECK.bat doctor
.\STOP.bat

# Open Owner UI (one-time code, valid 60 s)
.\MEMORY_UI.bat

# MCP stdio server for an agent client
.\MCP_SERVER.bat --client master
```

Under Jarvis Core (`:11440`), Core wakes Memory Fabric via `POST /v1/services/memory-fabric/ensure` (with `Content-Length: 0`). Never run a second API instance against the same workspace.

### Quick Health Check
```powershell
Invoke-RestMethod http://127.0.0.1:11442/health
.venv\Scripts\python.exe -m memfab.cli doctor --json
```
Check:
- `ok: true`
- `core: "up"` (if Core is running)
- `embedder: "embeddinggemma-300m-q4"`
- `backlog_tokens` draining when idle
- `vault`: `"not_initialised"`, `"unlocked"`, or `"locked"`

### Client Token Management
```powershell
.venv\Scripts\python.exe -m memfab.cli client list
.venv\Scripts\python.exe -m memfab.cli client issue my-mod --read "agent/my-mod,user/prefs" --write "agent/my-mod"
.venv\Scripts\python.exe -m memfab.cli client revoke my-mod
```

---

## 3. Nightly Sleep Consolidation

Sleep runs automatically during `sleep.night_window` (default `01:30-06:00` local) once Gear 2 is available.

```powershell
# Inspect status and recent runs
.venv\Scripts\python.exe -m memfab.cli sleep status
.venv\Scripts\python.exe -m memfab.cli sleep runs

# Trigger a run manually (all jobs or selected subset)
.venv\Scripts\python.exe -m memfab.cli sleep run
.venv\Scripts\python.exe -m memfab.cli sleep run --jobs dedupe,summaries,tiers,views,backup

# Revert an entire committed run (restores every row logged in change_log)
.venv\Scripts\python.exe -m memfab.cli sleep revert <run_id>
```

Safety guards built into every run:
- Pre-run backup saved to `backups/daily/memory-YYYYMMDD-prerun.db`.
- Protected items (`S0`, `pinned`, `core`) are never modified.
- More than 15% invalidation in a namespace aborts and reverts the entire run.
- Repeated model/schema errors trip the per-job circuit breaker; 3 tripped jobs abort and revert the run.

---

## 4. Backup & Restore (Main Store)

### Take a manual backup
```powershell
.venv\Scripts\python.exe -m memfab.cli backup
```
Backups use SQLite `VACUUM INTO` (safe while running; rotated to last 7 daily).

### Restore an older backup WITHOUT resurrecting erased data
> [!WARNING]
> Always re-apply `erase.log.jsonl` when restoring a backup older than your last owner erase! Otherwise erased text can reappear.

```powershell
# 1. Stop the API first
.\STOP.bat

# 2. Restore into a NEW file, re-applying erase.log.jsonl and VACUUMing free pages
.venv\Scripts\python.exe -m memfab.cli erase restore-backup `
  --backup "C:\path\to\workspaces\memory-fabric\backups\daily\memory-YYYYMMDD.db" `
  --dest   "C:\path\to\workspaces\memory-fabric\memory.restored.db"

# (Optional: specify an explicit log file or add --force to overwrite an existing --dest)
# 3. Verify integrity
.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect(r'...\memory.restored.db'); print(c.execute('PRAGMA integrity_check').fetchone())"

# 4. Keep the old DB aside as memory.db.old, remove stale -wal/-shm, rename memory.restored.db -> memory.db
# 5. Restart and check health
.\START.bat
.\CHECK.bat doctor
```

### Rebuild all derived state from raw logs (Disaster Recovery / NFR-13)
```powershell
.venv\Scripts\python.exe -m memfab.cli rebuild --from-raw --dest C:\path\to\new-workspace
```
This leaves the source workspace untouched, replays raw JSONL logs into a fresh DB (exact ledgers, events, tasks), and queues `observe` jobs for re-distillation.

---

## 5. Buddy Vault Lifecycle & Recovery Drill

### Initialise the vault (once, offline or with server stopped)
```powershell
.venv\Scripts\python.exe -m memfab.cli vault init
```
You will be prompted for a recovery passphrase (minimum 8 characters).
> [!CAUTION]
> Move `keys/recovery-kit.txt` **off this computer** immediately (print it or copy to an encrypted USB stick). If both this Windows user profile AND the recovery kit/passphrase are lost, `vault.db` cannot be decrypted.

### Status / Lock / Unlock
- Check status: `.venv\Scripts\python.exe -m memfab.cli vault status`
- Lock/unlock while running: use the **Privacy** page in the UI (or admin routes `/v1/admin/vault/lock` and `/v1/admin/vault/unlock`).
- Encrypted vault backups are written automatically during daily backup rotation as `backups/daily/vault-YYYYMMDD.db`.

### Restore a vault backup (with erase log)
```powershell
.\STOP.bat
.venv\Scripts\python.exe -m memfab.cli erase restore-backup `
  --vault `
  --backup "C:\path\to\workspaces\memory-fabric\backups\daily\vault-YYYYMMDD.db" `
  --dest   "C:\path\to\workspaces\memory-fabric\vault.restored.db"
```

### Recover the vault on a new Windows profile / after profile loss
1. Copy the workspace (`vault.db`, `backups/`, etc.) to the new Windows user profile.
2. Run:
   ```powershell
   .venv\Scripts\python.exe -m memfab.cli vault recover --kit X:\offline\recovery-kit.txt
   ```
3. Enter your recovery passphrase. The tool verifies the kit matches `vault.db` on disk and re-protects the key under the new Windows profile's DPAPI.
4. Start the server (`START.bat`) and confirm `vault: "unlocked"` (or `"locked"` if `buddy.auto_unlock = false`).

---

## 6. Auditing Privacy & Gear 2 Discipline

```powershell
# Verify Gear 2 never started alongside another module's GPU lease (last 48 h)
.venv\Scripts\python.exe -m memfab.cli audit gear2 --hours 48

# Summarize cloud egress guard allow/deny counts (never prints content)
.venv\Scripts\python.exe -m memfab.cli audit egress
```

---

## 7. Evaluation & Verification Commands

```powershell
# Fast default suites
.venv\Scripts\python.exe -m memfab.cli eval run QA KU ABS DEDUP VERB ACL XM RT CRX ERASE

# Real-model extraction quality (requires Core + qwen3.5:4b + free GPU)
.venv\Scripts\python.exe -m memfab.cli eval run EXT --model qwen3.5:4b --sessions 12 --embedder auto

# Real-model nightly sleep review (writes sleep_transcript.json for manual inspection)
.venv\Scripts\python.exe -m memfab.cli eval run SLEEP --model qwen3.5:4b --embedder auto

# 200K / 10-year scale & disk projection (NFR-03/04/12)
.venv\Scripts\python.exe -m memfab.cli eval run SCALE --scale 200000 --embedder auto

# Public benchmarks (after placing longmemeval_s_cleaned.json and/or locomo10.json in evals/public/data/)
.venv\Scripts\python.exe -m memfab.cli eval run PUB --model qwen3.5:9b --embedder auto
```

Never run `eval` inside the live API process — the CLI runs in its own process because evals override the process clock.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `worker: "stopped"`, `backlog_tokens > 0` | Worker idle-exited or Core unavailable | Check `logs/worker.log` and `http://127.0.0.1:11440/v1/leases`; restart with `STOP.bat` / `START.bat`. |
| `gear2.reasons` contains `user_active` | Normal: Gear 2 waits for `gear2.idle_hold_sec` (120 s) or night window | Expected during active desktop use. |
| `423 vault_locked` on buddy endpoints | Vault locked or not initialised | Run `memfab vault init` (first time) or unlock from **Privacy** page. |
| `403 scope_denied` | Client token lacks namespace read/write pattern | Verify `memfab client list`; re-issue only if intended. |
| `409 busy_with_p0` in worker logs | Another module holds a P0 GPU lease | Expected: worker yields and requeues without losing attempts. |
| `memfab.cli` fails with `sqlite3.OperationalError: database is locked` | Stale reader or backup running concurrently | Retry after a moment; verify only one API process is running (`logs/memfab-api.pid`). |
| Voice latency spikes during Gear-2 jobs (NFR-08) | `audio-engine` takes no Core lease; Core `/v1/services` probes slowly | Tracked in `OPEN_ITEMS.md` item 1; temporary workaround is lowering/disabling auto Gear-2 during calls. |
