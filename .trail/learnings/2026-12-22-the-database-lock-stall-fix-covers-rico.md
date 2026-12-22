---
title: The database lock stall fix covers the always-running paths first; submit and landing paths go to a follow-up
author: Rico
date: 2026-12-22
branch: main
cost: { minutes: 1, tokens: 1608 }
id: l-0e8b426f
scope: repo
status: active
src: agent
touches:
  - src/office/root_wake.py
  - src/office/db.py
  - src/office/lifecycle.py
  - src/office/jobs.py
---

## Decided
The database lock stall fix covers only the paths that run all the time: the wake supervisor, status, wait, the reviewer reaper, reconcile, reclaim and job kick. They compute slow facts first, then open a short transaction that checks nothing changed and writes. The user approved this plan on 2026-12-22, with merge as the end state and no install or supervisor restart by the run.

In the code:
- src/office/root_wake.py _claim; tests/txn_guard.py (HOT may never be listed, COLD lists the older sites)
- Run 8de7b2dc, issues #1698, #1699, #1700

## Tried and ruled out
- Also moving git out of transactions in submit, integration and land in the same run: offered and not picked, because it makes the run larger and riskier. It goes to a follow-up issue.
- Stopping at reviewed PRs and asking before the merge: offered and not picked.

## Watch out
- Moving a computation out of a transaction can open a race. The first version of the attach change skipped an event that landed while the baseline was computed; read the newest event number before computing.
- A cached git answer can hide a git call from the test guard, so the cache is cleared for each test.
- Fastlane can overflow after one task, and Office then sends the next task to its own executor.
