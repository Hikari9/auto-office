---
title: "A root-wake timing test fails under host load, and the Office reinstall can half-fail"
author: Rico
date: 2026-12-05
branch: main
cost: { minutes: 1, tokens: 1525 }
id: l-5890393a
scope: repo
status: active
src: agent
touches:
  - tests/v31/test_root_wake_723.py
  - src/office/root_wake.py
---

## Decided
When the run-level PR gate fails only on test_723_background_supervisor_wakes_idle_root_and_root_dispatches_within_five_seconds, rerun that test alone before touching code. On 2026-12-05 it failed in integration because the fake root's own context + dispatch subprocesses passed their 30 s bound while load average was 32-43. The wake itself had fired. Alone it passed 3/3, and `office resume` retried integration green.

After a land, if the SO74 reinstall fails with "failed to remove directory .../uv/tools/auto-office/lib: Directory not empty", `office` is gone from PATH. Wait a few seconds and run the same uv install again, then `office install` and `office doctor`.

## Tried and ruled out
Treating the test_723 failure as caused by the root_wake.poll account-dialog hook. The fake herdr reports the root idle, so the new branch never runs.

## Watch out
Until the reinstall retry succeeds, every office command (and office-postupgrade.sh) fails with "command not found". Other live runs are blind in that window, so retry right away.

In the code:
- tests/v31/test_root_wake_723.py: the 30 s responder wait
- uv tool install --force --reinstall --no-cache 'auto-office[visual] @ /Users/rico/Git/auto-office'
