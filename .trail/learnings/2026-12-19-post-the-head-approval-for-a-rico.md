---
title: "Post the head approval for a lane whose only waiver is the visual review, and refuse before any merge when the code review did not approve"
author: Rico
date: 2026-12-19
branch: fix/1615-waived-visual-head-approval
cost: { minutes: 39, tokens: 209325 }
id: l-df6a001c
scope: repo
status: active
src: agent
touches:
  - src/office/land.py
  - tests/v31/test_land_posts_approval.py
  - src/office/batch_landing.py
  - tests/v31/test_batch_landing.py
  - plugin-dist/skills/auto-office/SKILL.md
  - CHANGELOG.md
  - SKILL.md
  - src/office/_version.py
---

## Decided
A lane whose visual review was waived converges as "waived", not "approved", even when its code (convergence) review approved. Land counts such a lane as approved for the head-approval comment only when the latest convergence review of that same composed commit passed and is not itself waived. The comment names each waiver and who granted it. A waived lane with no approving code review refuses the land before any PR merges, in both single-run and batch landing.

## Tried and ruled out
Accepting any passing convergence review on the commit: an earlier PASS could stand in for a later RECHECK that was waived. Falling back to a task-level code review for a convergence lane: it could approve a lane whose own review failed. Deduping on the approval line alone: an older comment for the same head hid the waiver details.

## Watch out
Tests that used status "waived" to switch off the lane path now hit it; mark the lane "reviewing" or stub all_scopes to [] for v3.1 behavior.

In the code: land._approving_review, land._waived_without_review, land._require_head_approvals, batch_landing._merge_lanes preflight, tests/v31/test_land_posts_approval.py. Issue #1615, PR #1673.
