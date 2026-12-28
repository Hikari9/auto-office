---
title: "A repaired lane lands as one pull request, proven before any merge"
author: Rico
date: 2026-12-27
branch: office/ace3917c/T5
cost: { minutes: 7, tokens: 271473 }
id: l-ebf77b91
scope: repo
status: active
src: agent
touches:
  - tests/v31/test_lane_repair_e2e.py
  - tests/v31/test_landing_gaps.py
  - docs/review-convergence.md
  - SKILL.md
  - docs/orchestrator-reference.md
  - docs/batch-landing.md
  - CONTEXT.md
  - docs/v31-implementation.md
  - src/office/_version.py
  - CHANGELOG.md
---

## Decided
A lane that was repaired on its composed branch lands as one pull request, from the repair task's branch, pinned to the repaired head. The tasks' own PRs are closed only after that merge. The repair commit holds every task's accepted commit, so one merge is the whole lane, and the lane review is the approval for that exact head.

In the code: land.prove_lane_prs runs every proof before the first merge (each task's accepted commit is an ancestor of the repair's, the lane review approved a composition holding it, the PR head is it or a clean default-branch merge into it, hand-merged task PRs still give the reviewed tree). land.cover_members records and closes the task PRs. The repair is an ordinary row of the tasks table with a descriptor marker (lane_repair.py), so no schema change.

## Tried and ruled out
- Merging the tasks' PRs bottom-up after a repair: their heads do not hold the repair, so unreviewed or unrepaired work would reach the default branch.
- A rebase merge of the lane PR: the lane branch holds merge commits a rebase cannot replay. A repository that only rebases repairs task by task.
- Starting a repair from the run base when the judged commit is missing: it would drop the reviewed work, so the launch refuses.

## Watch out
- The tests use a stand-in for GitHub. Branch protection, merge queue, the head pin's enforcement, how GitHub marks the task PRs, and update-branch on a lane PR are unproven until a real run.
- A task cut from one of the lane's tasks without depending on it must merge after the lane PR, or its own PR carries that task onto the default branch (land._merge_order).
- Repair rows never own findings and draw no visual review; code that walks a lane's tasks must take producers only (lane_repair.producers).
