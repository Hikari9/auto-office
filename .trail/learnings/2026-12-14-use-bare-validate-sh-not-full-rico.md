---
title: "Use bare validate.sh, not --full, as a run-level check so Office can land the run"
author: Rico
date: 2026-12-14
branch: main
cost: { minutes: 195, tokens: 344586 }
id: l-27956e54
scope: repo
status: active
src: agent
touches:
  - CHANGELOG.md
  - SKILL.md
  - plugin-dist/skills/auto-office/SKILL.md
  - src/office/_version.py
  - src/office/cli.py
  - ".scratch/suite-speed-p1/continuity.md"
  - ".office/plans/9cd94dc8/PLAN.md"
  - scripts/validate.sh
  - src/office/verification_coverage.py
  - ".scratch/suite-speed-p1/land-pr.md"
---

## Decided
Plans whose run-level check is `scripts/validate.sh --full` cannot land: Office's landing audit (verification_coverage) only treats the bare `scripts/validate.sh` as a full-suite check and adds its own `pytest tests/ --all` attestation for it. On run 9cd94dc8 (2026-12-14/15) the rico-mode deputy picked switching the run-level check to bare `scripts/validate.sh` (same suite).
When office land merges some task PRs as merge commits and then refuses the rest with recovery-tree-mismatch (criss-cross merge bases), compose the rest by hand: a detached worktree outside the repo from origin/main, git merge --no-ff each remaining task head in dependency order, then diff against the run's local integration branch. If the only difference is commits main gained during the run, no resolution was written, so open one composed PR, run scripts/validate.sh on its head, and merge it pinned with --match-head-commit.

## Tried and ruled out
- Leaving `--full`: office land refused with integration-coverage-incomplete even after validate.sh --full passed.
- Running everything with --slow as the land proof: about 30 min at load, and phase 1's goal defines the default full run as excluding slow/e2e.
- office land --rebase after a partial merge: refused with already-merging.
- Merging the remaining task PR on GitHub: GitHub's merge reported it CONFLICTING (DIRTY), while local git merge was clean.

## Watch out
Recording requirements r3 is not enough: the plan's `checks:` line under Requirements also has to change, then `office amend plan --contract` queues the integration re-check. When a run needs the full suite as its run-level check, write bare `scripts/validate.sh` until the audit accepts --full. Ordinary PR runs keep `scripts/validate.sh --pr`.

In the code:
- src/office/verification_coverage.py: _is_validate_script accepts only ["scripts/validate.sh"]; is_full_suite accepts --full (timeouts only)
- office amend requirements --quote "<words>" -- "..."; office approve plan --quote "<words>"; edit PLAN.md checks:; office amend plan --contract
The run's integration branch is local only (not on origin); diff against it from a worktree of the same repo. The merge of the composed PR can be held by the auto-mode classifier and needs the user's approval.

- git worktree add --detach ~/Git/.worktrees/<name> origin/main; git merge --no-ff --no-edit origin/office/<run>/T3
- git diff office/<run>/integration HEAD --stat
- gh pr merge <n> --repo Hikari9/auto-office --squash --match-head-commit <sha>
