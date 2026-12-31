---
title: A gone repository is counted by gc but still blocks prune and cleanup
author: Rico
date: 2026-12-30
branch: office/5156f852/T1
cost: { minutes: 35, tokens: 444953 }
id: l-bb1b51d2
scope: repo
status: active
src: agent
touches:
  - src/office/cleanup.py
  - tests/v31/test_issue_1848_dead_entries.py
  - src/office/_version.py
  - CHANGELOG.md
  - docs/orchestrator-reference.md
---

## Decided
A finished run whose repository is gone is counted in the gc output rather than listed as a dead entry on every pass. Its sweep still reports a discovery failure, so prune and `office cleanup --run` keep skipping the run as before. Gone means its folder is missing from a parent folder that still exists, or the path exists and Git says it is not a repository. A missing parent alone is not proof: an unmounted volume looks the same, and it stays listed as kept.

## Tried and ruled out
- Dropping the discovery failure from the sweep for a gone repository: prune then sees nothing to keep and deletes the run's local data. Prune is not part of this change.
- Treating any folder in the worktrees directory as one the run still holds: Office's own `_integration.fenced` bookkeeping directory is in every closed run's worktrees directory, so every gc listed it.
- Recording the receipt as complete once a gone repository is counted: a repository that returns would then be skipped by the close-time pass.

## Watch out
- Close output still lists each path of a run's own leftover folders. Those lines come from the close and have no verbose channel to group behind.

In the code: src/office/cleanup.py (_repo_gone, _gone_leftovers, _leftover_folders, sweep, _gc_one, _add_kept), tests/v31/test_issue_1848_dead_entries.py. Issue 1848.
