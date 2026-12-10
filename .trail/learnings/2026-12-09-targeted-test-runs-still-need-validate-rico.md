---
title: Targeted-test runs still need validate.sh --pr as the run-level check to land
author: Rico
date: 2026-12-09
branch: main
cost: { minutes: 47, tokens: 330898 }
id: l-7d4a6330
scope: repo
status: active
src: agent
touches:
  - src/office/planner_eligibility.py
  - tests/test_planner_mode_selection.py
  - CHANGELOG.md
  - README.md
  - SKILL.md
  - docs/orchestrator-reference.md
  - plugin-dist/README.md
  - plugin-dist/docs/orchestrator-reference.md
  - plugin-dist/skills/auto-office/SKILL.md
  - src/office/_version.py
---

## Decided
A run told to use "targeted tests, not validate.sh" still needs `scripts/validate.sh --pr` as its run-level `checks:`. Put targeted pytest commands in task checks only. `office land` refuses a run whose run-level checks are bare pytest commands with integration-coverage-incomplete. Fixing that means a plan amendment, a second integration pass and about 15 more minutes.

## Watch out
Changing run-level checks with `office amend plan` on a fastlane run re-labels the accepted inline task as "delegated (fastlane overflowed)". This is cosmetic once the task is accepted.

In the code: run 8db36ded (#1546); the refusal text names scripts/validate.sh --pr as the remedy.
