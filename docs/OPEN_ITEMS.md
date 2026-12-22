# Open items (to re-check at the end)

Everything here is known, measured or deliberately deferred. Nothing in this file is hidden in a test or a log. Each item says
what is open, why, what it would take, and how to re-check it. Last updated at the end of Phase 5.

## 1. Voice latency while a memory job runs on the GPU (Phase 4, NFR-08) - PARTLY CLOSED, RE-MEASURE

- **Update 2026-12-22:** Core now serves `GET /v1/services?probe=0` (about 27 ms p95) and the worker/Core client polls it (`2555a46`), which removes the
  slow-poll cause. The audio engine still takes no P0 lease. **Not yet re-measured**: run a speech request while a Gear-2 job runs and expect <= +5 %.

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

## 3. Nightly sleep consolidation has only run with scripted reflectors - CLOSED (2026-12-20)

- **Closed:** added `memfab eval run SLEEP --model <tag>` + `sleep_transcript.json` export and ran all 6 model-driven sleep jobs
  (`fidelity`, `dedupe`, `conflicts`, `corroborate`, `reflect`, `summaries`) against real `qwen3.5:4b` + `embeddinggemma-300m-q4`.
  Result: 16/16 valid JSON (`bad_output: 0`) across Run 2 + all-jobs probe. Fixed 3 real bugs caught by the live runs:
  `<item id="mK">` delimiters + batch 50 → 10 in `plan_fidelity`, world-knowledge instruction in `prompts/fidelity.md`, and
  accepting `description` (`SUMMARY`) / `fact_text` (`PROMOTE`) in `memfab/sleep/ops.py`. See `VERIFICATION_LOG.md`.
- **Follow-up:** once real user data accumulates in `memory.db`, run one full real night and skim its diff in the Review page.

## 4. EXT quality is a lexical proxy - OPEN

- Recall and hallucination are measured by word overlap with the gold item, not by a human and not on real sessions.
- **To close:** a hand review of ~50 extracted items from real sessions (cli-bridge tap) once the real database has some.
  The real database currently holds 0 memory items.

## 5. Dev-kit proxy - CLOSED (2026-12-22)

- **Update:** block-aligned tool masking and the optional session-start memory context are committed in the dev-kit (`5cd79bd`, `86059b9`).
  The text below is the historical status.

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
  `memfab erase restore-backup --backup <file> --dest <file> [--vault] [--force]` (added 2026-12-20; tested for both main and vault DBs).
- The Privacy page does not yet offer an optional vault passphrase (planned as "optional" in the plan) or a Windows-session-lock
  trigger for the vault.
- The UI Search page searches the main store only; vault content is shown on Pins & rules (blocks) and through the buddy endpoints.

## 10. Phase 7 standalone status (2026-12-20)

- **7.1 SCALE — PASS:** 200K items / 10 years, `embeddinggemma-300m-q4`, cached NumPy BLAS search on top of `sqlite-vec`.
  `recall` p95 100.8 ms (`<= 150 ms`), `context` p95 77.7 ms (`<= 80 ms`), 10-year disk projection 0.87 GB (`< 5 GB`),
  `lancedb_needed: False`. Optional future optimisation: `float16`/`int8` cache if 200K RSS (1.28 GB) ever matters (NFR-07).
- **7.2 PUB harness — READY (datasets not downloaded):** `evals/public/runner.py` supports LongMemEval-S (stratified 100) and
  LoCoMo with `--model` reader and negative controls; place datasets in `evals/public/data/` to run real benchmark scores.
- **7.3 72-hour soak & 7.4 real routines/browser tasks:** pending live module integrations (Master, audio-engine, routines).
- **7.5 Docs — DONE:** `API.md` regenerated (98 paths, 19 MCP tools), `RUNBOOK.md`, `UI_GUIDE.md`, and updated `MODULE_ONBOARDING.md`.

## 10. Post-integration audit (2026-12-22)

Fixed in this pass (tests in `tests/integration/test_audit_fixes.py`, `app/scripts/memory-client-unit.mjs`):
- Spool drain now goes through the router (buddy lines land in the vault, out-of-scope lines are dropped) - BUG-11.
- A Gear-2 lease uses the model of the job (`sleep_gear2` vs `observer_gear2`) and re-acquires when it changes - BUG-12.
- `rebuild --from-raw` carries tasks, task items, handoffs, routines, the erase logs and the vault file - BUG-13.
- The life bridge drops statements tombstoned in `life` and reinforces an existing identical copy instead of adding another - BUG-14.
- Buddy feedback now reports only the memories the reply actually drew on; closing a chat closes its stream.
- Master can create, start and finish routines (`memory.routine_*`); the MCP server has 20 tools; `mem_feedback` accepts `session_id`.

Still open:
- No real routine runner exists in the repo yet: nothing calls `routine_start/finish` automatically. Master can do it on request.
- 72-hour soak, public benchmark datasets (LongMemEval-S, LoCoMo), the owner acceptance sign-off, the buddy observer on real
  companion conversations, and a re-measure of voice latency (item 1).
- Minor, tracked: BUG-15/16 (CLI tap restart, concurrent shell exit codes), BUG-18/19/21 (duplicate initial blocks, 4-char ids in merged
  recall, `ui.enabled` only checked at login).

## 11. Real-model acceptance findings (2026-12-22)

Fixed: derived calendar dates no longer fail the grounding floor; personal plans typed `user_priority` now bridge to `life`; explicit
"don't bring it up" statements always produce a rule-made `boundary` item (`rule:boundary`); an empty answer for a substantive companion
slice is retried once; observer prompt `p1.2`. See `docs/qa/QA_LOGBOOK.md` section 6.1 and `tests/buddy/test_companion_backstops.py`.

Open (decide in the 7-day companion trial, case E1):
- Extraction recall on companion conversations with `qwen3.5:4b` is 4-5 of 6 conversations (target 0.85); `qwen3.5:9b` gets 6 of 6 but does
  not fit the 6 GB GPU beside the desktop. The nightly upgrade pass re-observes with Gear 2, which recovers part of the gap.
- The 4B model labels everyday worries (exam, criticism at work) `high` sensitivity despite the prompt. Effect is cautious: the tact gate
  withholds them unless the user raises the topic.
- Word-overlap grounding cannot catch a wrong relation between grounded words ("the user is getting married" for "my cousin is getting
  married"). The prompt now says so explicitly; only the human review (G1) can measure the remaining rate.

## 12. Adversarial sweep leftovers (2026-12-22)
- The 4B model still misses some dev facts in a long mixed session (a "never commit .env" rule, a reversal's final value) in 1 of 3 runs. The
  nightly upgrade pass and the 9B at Gear 2 recover them; a deterministic extractor for explicit "never/always/must" user rules is the next candidate.
- Word-overlap grounding cannot catch a wrong relation between grounded words (see section 11); the live checks only cover the cases listed in QA_LOGBOOK 7.
- The quote-based grounding for non-English chats trusts that the quote occurs in the chat; a model that quotes a real line and attaches an invented
  summary passes. Only G1 human review measures that rate.
- `rule:loss` and `rule:boundary` store the user's own words in English or Hinglish only where the regex has words for it; other languages rely on the model.
- A scheduler tick can log "Cannot operate on a closed database" during test teardown (the tick thread outlives `Http.close`); harmless, but the
  stop order in `Service.close` should join the tick before closing the DB.
