# Implementation log

Rulings (decisions taken where the plan was silent or conflicted):

* **R-1 Folder name.** The owner placed the plan in `modules/memory-subsystem/`. The module is built in that folder;
  the module id stays `memory-fabric` and its workspace folder stays `workspaces/memory-fabric` (paths.py derives fabric
  mode from "two levels above the module dir contains `core/`", so the folder name is irrelevant).
* **R-2 Own repo.** `modules/*` is git-ignored by the fabric repo, so the module is its own git repo (as the plan wants).
  Work is on branch `feat/phase-0-1`.
* **R-3 Timezones.** `tzdata` and `tzlocal` are dependencies (Windows has no system zoneinfo).

## Phase 0
* 0.1/0.2 scaffold, config, paths, ids, timeutil, tokens: done, 59 unit tests.
* 0.3 S1, 0.4 S2, 0.6 (source part), 0.8 S6: done, see VERIFICATION_LOG.
