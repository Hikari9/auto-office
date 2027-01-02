---
title: "Judge a folder as screen work by the code beside its screens, and keep routing tests off the real database"
author: Rico
date: 2027-01-02
branch: main
cost: { minutes: 194, tokens: 1019499 }
id: l-ddec9b57
scope: repo
status: active
src: agent
touches:
  - ".scratch/1878-0102/goal.txt"
  - ".scratch/1878-0102/node/a.test.mjs"
  - ".scratch/1878-0102/node/b.test.mjs"
  - ".scratch/1878-0102/node/c.test.mjs"
  - ".scratch/1878-0102/node/e.test.mjs"
  - ".scratch/1878-0102/node/m.mjs"
  - ".office/plans/ece69be4/PLAN.md"
  - src/office/self_review_proof.py
  - src/office/_version.py
  - tests/test_issue_1879_screen_folders.py
---

## Decided
A declared folder counts as screen work when at least 60% of its code is screen files or the JavaScript and TypeScript beside them. Each declared entry has one vote. Mixed tasks rely on the planner setting the ui domain, which the plan format now asks for.
Routing tests must isolate the data folder as well as the state folder. With only the state folder isolated, they open the host's real Office database.
An accepted task stays accepted when another task's amended scope only overlaps it, also when the amended task builds on it. The deputy approved this plan as the expected behaviour in issue 1556. It replaces the rule from #1577 that reopened such tasks on purpose. Revoke looks only at changes to the task itself and to the tasks it builds on.

## Tried and ruled out
Counting only files with a screen ending inside a folder: a typical grid folder scores about 24%, because hooks and models sit beside the components, so the tasks stay missed.
Pooling all files of all folders into one percentage: a server task with one large screen folder scored 61% and would have counted as frontend.
Letting an HTML file mark its neighbours: one email template made a server folder a screen folder.
- Keeping accepted only the tasks the amended one builds on: unlinked tasks that share a test file would still reopen for nothing.
- Fixing only revoke: every overlap would still cost a manual revoke.
- Reading the pause reason alone to decide that only an amendment demoted a task: a launch clears it, so revoke restored tasks that still owed a restack or a rebase conflict.

## Watch out
Two routing tests failed here only because the host uses Postgres and the repo's test environment had no driver for it. With the driver installed they would have connected to the live database without any error.
The repository is public, so replay tests of private projects keep only counts per directory, never paths.

In the code: frontend_check, frontend_tree and _base_code in src/office/executor_slates.py; gate pin frontend_folders in src/office/config.py; OFFICE_DATA_HOME next to OFFICE_STATE_HOME in _route_request, tests/test_frontend_bias.py. Issue 1879, PR 1881.
- Two unlinked tasks that edit the same file now clash at lane composition, not at the amendment.
- A task an older Office demoted twice in a row stays paused on revoke.
- Git may not run inside a database write transaction; the test suite fails on it. Compute the answer first.
- Resuming a paused run can start its PR gate at once when the composed review is already covered. Resume only inside a test turn.

In the code: `_ripple` and `_deliver` in src/office/amend.py; `_contract_owes_work`, `_merge_owed` and `_revoke_standing` in src/office/dispatch.py; tests/v31/test_issue_1556_scope_amendment_demotion.py.
