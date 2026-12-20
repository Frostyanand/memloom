# Open items (to re-check at the end)

Everything here is known, measured or deliberately deferred. Nothing in this file is hidden in a test or a log. Each item says
what is open, why, what it would take, and how to re-check it. Last updated at the end of Phase 5.

## 1. Voice latency while a memory job runs on the GPU (Phase 4, NFR-08) - OPEN

- **Measured:** a speech request takes 3.0-3.25 s alone and about 5.4 s when a memory observer job holds the GPU (+66-80 %).
  The target was +5 %.
- **Why:** the audio engine takes **no Core lease** while it speaks, and direct calls to it on :11460 are invisible to Core.
  Our worker therefore cannot see that speech has started. Core's `GET /v1/services` live-probes every service (700 ms each)
  and takes about 4 s while the audio engine is busy, so polling it is too slow to yield in time for a short utterance.
- **Mitigations in place:** a 120 s idle hold before any Gear-2 job starts; lease-based yielding when another module holds the
  GPU; a running Gear-2 job also yields when another module reports `active_requests > 0`.
- **To close:** either (a) Core gets a fast path, for example `GET /v1/services?probe=0` using `GetServices(false)`, or (b) the
  audio engine takes a P0 lease (or publishes an activity flag) around each request. Then re-measure with
  `scratchpad/voice_nfr08.py`-style runs. I did not touch Core: `core/scripts/src/JarvisCore.cs` has your own uncommitted edits.
- **Re-check:** speak while a memory job runs; expect <= +5 % latency.

## 2. Gear-1 (CPU, qwen3.5:2b) extraction quality - OPEN, measured and poor

- **Measured:** real EXT with `qwen3.5:2b`, 12 sessions, seed 1: key-item recall **0.556**, hallucination 0.0, precision proxy
  0.84. 7 of 9 model calls returned unparseable JSON. The gate stays at >= 0.85 recall for the 4B model (Gear 2), which passes
  on seeds 1-3 (0.92 / 0.94 / 0.89, hallucination 0.0).
- **Meaning:** the CPU model is only a degraded fallback. Anything it misses is picked up by the nightly upgrade pass when Gear 2
  runs. Do not rely on Gear 1 for correctness.
- **To close (optional):** a stricter prompt for 2B, smaller slices, or a different CPU model. Not blocking.

## 3. Nightly sleep consolidation has only run with scripted reflectors - OPEN

- The SLEEP / DRIFT / TIER / REB suites measure the pipeline's guarantees (guards, revert, retention, rebuild). The reflector
  there is a deterministic stand-in. No real Gear-2 model has been run through the model-driven jobs (dedupe, conflicts,
  corroborate, reflect, summaries).
- **To close:** add `memfab eval run SLEEP --model <tag>` and run it once on the real 4B model; read the proposed ops by hand.

## 4. EXT quality is a lexical proxy - OPEN

- Recall and hallucination are measured by word overlap with the gold item, not by a human and not on real sessions.
- **To close:** a hand review of ~50 extracted items from real sessions (cli-bridge tap) once the real database has some.
  The real database currently holds 0 memory items.

## 5. Dev-kit proxy - PARTLY OPEN

- Works end to end (real proxy test, committed and pushed to `Frostyanand/Portable-Agentic-Dev-Kit`, commit `e628085`).
- **Not done:** block-aligned masking of the tool-call history, and session start/end packets from the dev kit.

## 6. Paraphrase recall is 0.70-0.84 - TRACKED, NOT GATED

- Questions that restate a fact in different words. Single-hop and multi-hop recall pass their gates. A reranker is available
  (opt-in, `rerank_default=false`) and is the first thing to try.

## 7. Vault drill on a second Windows account - SIMULATED ONLY

- A second Windows account cannot be created from here. The DRILL suite deletes `keys/vault.key.dpapi` (which is what moving
  the profile to another account amounts to) and restores access from the recovery kit, and checks that a wrong passphrase and a
  kit from another vault are refused.
- **To close:** do it once for real: create the vault, print the kit, sign in as another Windows user, copy the workspace, recover.

## 8. Phase 5 items (see `docs/VERIFICATION_LOG.md` for numbers)

- BLAT fills 50K items with the **hash** embedder (a real-model embed of 50K items takes about 20 min) and adds the real
  embedder's measured query-embedding p95 to the pipeline p95. A full real-embedder fill has not been run.
- The buddy observer has been exercised with scripted outputs and with the perfect-observer simulator, and the 4B model has
  passed EXT on dev sessions. It has **not** been run on real companion conversations: the addendum prompt
  (`prompts/addendum_buddy.md`) is untested against a real model on emotional content.
- The tact gate is deterministic and tested by rules, properties and the simulator. Whether its thresholds (0.6 / 0.55 /
  mood -0.2 / +0.3) feel right in a live conversation needs the real buddy to be run for a few days.
- Vault auto-unlock uses Windows DPAPI for the current user; anything running as that user can unlock it. That is the intended
  trust boundary (the data is protected against disk theft, other users and other clients, not against malware running as you).
- The vault **is** in the daily backup rotation (encrypted `vault-YYYYMMDD.db`, last 7). The recovery kit is written to
  `keys/recovery-kit.txt` on this same disk: **move it somewhere else** (print it or a USB stick), otherwise it protects nothing
  when the disk or the Windows account is lost.
- BRIDGE sits exactly on its gate (0.90, one miss in ten: paraphrase "whose wedding is coming up" vs "cousin is getting married").
- Emotional-recall@8 is generous when only a few negative events exist (the feeling pool is small); the top-3 figure is 0.92.
- The buddy MCP tools and `memfab vault` CLI exist and are smoke-tested only (HTTP routes have full tests).
- `core/` reads `GET /v1/services` slowly while speech runs (item 1); the buddy path itself does not depend on Core.

## 9. Phase 6 items

- UI buttons not clicked by hand in a browser (only through their API tests): review accept/reject/dismiss, tag and entity buttons,
  routine save. Do a five-minute click-through of those when you first use the UI.
- Erase is per namespace: the same statement can be re-learned in another namespace. Erase also removes the evidence events of the
  erased items even if a surviving item cites them (that item loses the provenance row).
- Old backups still contain erased text on disk until they are restored with the erase log or rotated out (7 daily). Restore with
  `memfab.erase.restore_backup(...)`; there is no CLI command for it yet.
- The Privacy page does not yet offer an optional vault passphrase (planned as "optional" in the plan) or a Windows-session-lock
  trigger for the vault.
- The UI Search page searches the main store only; vault content is shown on Pins & rules (blocks) and through the buddy endpoints.
