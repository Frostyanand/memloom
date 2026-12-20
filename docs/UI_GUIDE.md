# Memory Fabric — Owner UI Guide

The Memory Fabric web UI gives you complete visibility and control over what Jarvis remembers, what it learned overnight, what crosses into your companion's life memory, and how to permanently erase anything.

> [!NOTE]
> The UI listens on loopback only (`http://127.0.0.1:11442/ui/`) and never stores data in unauthenticated static files. Every mutating action is protected by an `HttpOnly`, `SameSite=Strict` session cookie, an `X-CSRF-Token` header, and a same-origin check.

---

## 1. Signing In

1. Make sure Memory Fabric is running (`START.bat`, or let Core start it).
2. Double-click `MEMORY_UI.bat` (or run `.venv\Scripts\python.exe -m memfab.cli ui-code --open`).
3. A one-time login URL (`http://127.0.0.1:11442/ui/login?code=...`) opens in your default browser.
   - Login codes are **single-use** and expire after **60 seconds**.
   - Sessions last **12 hours** by default (`ui.session_hours` in `config.toml`).
4. Click **Sign out** in the header when finished to invalidate the session immediately.

---

## 2. Pages & Controls

### Search (`#search`)
Hybrid search over `memory.db` (keywords, vectors, entities, time, and recent raw events).
- Filters: free-text query, **namespace** (e.g., `dev/*`), **type** (`fact`, `event`, `procedure`, `plan`, `personal`), **status** (`active`, `tentative`, `disputed`, `superseded`, `suppressed`, `tombstoned`), and **trust** (`S0`–`S3`).
- Recent events that have not yet been digested by the Observer appear under **Recent, not yet digested**.
- Clicking any memory card opens the **detail drawer** showing:
  - Full text, verbatim quote (if any), metadata badges (`subtype`, `trust`, `status`, `tier`, `namespace`).
  - **Versions** table (full supersession history).
  - **Evidence (raw)** excerpts from the underlying events.
  - Actions:
    - **Pin / Unpin** — pinned items are protected from nightly sleep edits and tiering.
    - **Suppress / Unsuppress** — hides an item from default recall without erasing it.
    - **Accept** — shown on `disputed` / `tentative` items to mark them `active`.
    - **Closure** dropdown — sets `open`, `ongoing`, `resolved`, or `do_not_raise` (used by the companion tact gate).
    - **Correct** — enters a new S0 statement (8–400 chars) that supersedes the old item and creates a tombstone so the wrong value can never be re-learned.
    - **Erase…** — permanently removes the item (with cascade), blanks raw JSONL evidence lines in place, drops referencing summaries, writes a hash-only tombstone, and appends to `erase.log.jsonl`. Requires typing **`erase`** to confirm.

> [!IMPORTANT]
> The Search page searches the **main store (`memory.db`)** only. Encrypted companion (`buddy`) vault memories are intentionally excluded from general search; vault blocks appear on **Pins & rules**, and vault lock/unlock controls live on **Privacy**.

### Timeline (`#timeline`)
Chronological feed of the last 60 days of memory items grouped by day, followed by recent **Sessions** (streams with status, namespace, timestamp, and event count). Click any memory card to open the detail drawer.

### Tasks (`#tasks`)
All deterministic task ledgers tracked from module events. Click any task to inspect:
- Intent and status
- Plan steps (`☑` done, `▶` current, `☐` pending)
- Todos and blockers
- Open errors (normalized error signatures)
- Files touched (artifacts and actions)
- Cross-module handoffs (`from_module → to_module`)

### Routines (`#routines`)
Scheduled/recurring automation routines (`ops/<routine>`). Shows last run status, schedule, run count, carry-over items, exact opaque **cursor** JSON, and an editor for **Global instructions** (click **Save** to update; up to 4,000 chars).

### Review (`#review`)
Your owner inbox for anything the system refuses to guess on its own:
- **Needs a decision** — open `review_item` rows (conflicts, fidelity failures, rumination checks, sleep aborts) with **Accept**, **Reject**, and **Dismiss** buttons.
- **Disputed items** — conflicting items awaiting your call.
- **Tentative profile facts** — unconfirmed facts in `user/*` or `life`.
- **Sleep runs** — last 10 nightly consolidation runs. Click a run to open its **diff drawer** (per-table change counts + sample memory edits). For any `committed` run, click **Revert this run** to undo every change it made.

### Pins & rules (`#pins`)
- **Blocks** — versioned prompt blocks (e.g., `global / user_rules`, `user/profile / user_card`, `buddy / persona`, `buddy / boundaries`). Locked blocks can only be changed here. Click **Save** to create a new version or **History** to view the last 30 versions.
- **Pinned memories** — every memory item currently pinned across the main store.

### Tags & entities (`#tags`)
- **Tags** — browse active, proposed, and merged tags with parent and usage counts.
  - **Accept** a proposed tag to activate it.
  - **Merge** a tag into another existing tag (adds an alias and updates all `mem_tag` rows).
  - **Rename** a tag (creates an alias from the old name).
- **Entities** — browse tracked people, tools, services, and projects with item counts and aliases.
  - **Add alias** to improve exact matching.
  - **Merge** duplicate entities **within the same namespace**.

### Privacy (`#privacy`)
- **Buddy vault** — shows vault state (`not_initialised`, `locked`, or `unlocked`) and any unlock error. Click **Lock** or **Unlock** (initialisation and recovery use `memfab vault init` / `recover`).
- **Life bridge** — toggle which stream kinds (`master`, `routine_run`, `voice`, `chat`, `browser_task`, `meeting`) and modules may copy user-life statements into `life`. Changes persist in `kv['bridge_overrides']`. Coding (`dev/*`) and `buddy` namespaces are never bridged.
- **Clients and scopes** — lists every issued client token, its read/write namespace patterns, and revoked status. Click **Revoke token** to revoke any client except `ui`.
- **Cloud egress log** — latest 50 Gear-3 egress guard decisions (timestamps, decision, kind, reason — **never** prompt content).

### Health (`#health`)
- **State** — worker status, available gears (`0`, `1`, `2`, `3`), active embedder, pending embeddings, Observer backlog tokens, and Core broker status.
- **Counts** — live table counts across the store.
- **Latency (ms)** — in-process request metrics.
- **Evaluation** — **Run QA / ABS / ACL** launches a quick safety evaluation in a **separate subprocess** (so clock simulation never affects the live server). **Reindex** drains pending embeddings for the main store and unlocked vault. Below the buttons is a table of the latest 40 `eval_result` rows.

---

## 3. Recommended Owner Habits

- Check **Review** once or twice a week (especially after sleep runs or rumination checks).
- Use **Correct** instead of **Erase** when a fact changed or was misheard — correction preserves history and tombstones the wrong value.
- Reserve **Erase…** for sensitive text that must disappear from disk, raw logs, and restored backups.
- Keep your buddy vault's `keys/recovery-kit.txt` **off this computer** (printed or on a USB drive).
