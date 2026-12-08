---
title: "The prompt hook speedup landed with one known gap: unmanaged panes still spawn ps when another root is bound"
author: Rico
date: 2026-12-08
branch: main
cost: { minutes: 4, tokens: 195426 }
id: l-652bc848
scope: repo
status: active
src: agent
touches:
  - ".scratch/prompt-hook-fast-1207/wake-issue.md"
  - ".scratch/prompt-hook-fast-1207/f3-issue.md"
  - src/office/hooks.py
---

## Decided
The prompt-hook speedup (#1514) landed under a waiver at its 3-round review cap, by Rico's choice "Waive and land". One medium finding stayed open. In a pane Office doesn't manage, the hook still starts `ps -A` to identify its own process whenever another bound Claude root exists. The hook stays bounded by the 5 s timeout and its wall-clock cap, and lets the prompt through on failure, so the cost is latency, not correctness. Follow-up is #1529.

## Tried and ruled out
Another bounded cycle to fix it first (recommended, declined in favor of landing now). Stopping the lane.

## Watch out
Until #1529 lands, unmanaged panes beside a bound root can still spend seconds per prompt under heavy load. A stat-only per-process index lookup with no subprocess is the intended fix. Root wake was also never queued for convergence RECHECK or the cap escalation (#1528), so a run can sit idle at "RECHECK repairs ready" while status shows wake armed.

In the code: src/office/hooks.py prompt.submit unmanaged-pane early return; root_wake native_proc_key (spawns ps with a 5 s timeout).
