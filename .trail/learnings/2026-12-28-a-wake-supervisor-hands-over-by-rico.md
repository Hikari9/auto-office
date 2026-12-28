---
title: "A wake supervisor hands over by itself after an in-place upgrade, judged by the version its code was loaded from"
author: Rico
date: 2026-12-28
branch: learning/1786-supervisor-handover
id: l-3242bbeb
scope: repo
status: active
src: agent
touches:
  - src/office/supervisor.py
  - src/office/version.py
---

## Decided
A wake supervisor notices by itself that its install was replaced and hands over to a successor between ticks. It compares the version its code was loaded from with the version on disk. The shared lock also got a new name, because a supervisor from before the fix can never hand over and would keep blocking the new one.

## Tried and ruled out
- Reading the baseline version from disk when the supervisor starts serving: an install replaced between process start and taking the lock then looks like its own version, and it never hands over. Independent review found this.
- Relying only on the reinstall recovery: it runs only after a tick fails, and only for runs already served. A clean in-place upgrade fails no tick.

## Watch out
- A supervisor from before the fix keeps the runs it holds, on old code, until its process ends.
- An atomic update builds a separate install, so its old supervisor also keeps its runs until they end.
- In a test with two runs, starting the second run binds the caller's pane to it. Switch the pane first, or the first run looks detached and its wake seems lost.

In the code: src/office/supervisor.py (serve, _hand_over, unserved, _name), src/office/version.py (LOADED, on_disk), tests/v31/test_issue_1786_supervisor_upgrade.py. Issue 1786, PR 1788.
