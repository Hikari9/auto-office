---
title: "The slow prompt hook fix targets a hard 5 s exit and unmanaged-pane early return, since lock budgets already existed"
author: Rico
date: 2026-12-07
branch: main
cost: { minutes: 16, tokens: 94577 }
id: l-d56b2e54
scope: repo
status: active
src: agent
touches:
  - ".scratch/prompt-hook-fast-1207/issue.md"
  - ".scratch/prompt-hook-fast-1207/goal.md"
  - ".office/plans/21e8d885/PLAN.md"
  - src/office/install.py
  - src/office/hooks.py
  - src/office/db.py
---

## Decided
The slow Claude prompt hook (#1514) is fixed in one M task. Its timeout goes from 20 s to 5 s, and `office install` updates existing entries. A hard wall-clock exit 0 fires below 5 s. Panes Office doesn't manage return after stat-only checks, without opening runs.db. The hook's budgeted database connection skips the one-time route_audit index build and the slow schema migration. Rico approved plan p1 live.

## Tried and ruled out
Adding new lock budgets, flock timeouts and route_audit indexes from scratch, as the brief asked. All three already existed: a 3 s budget in hooks.py, deadline-bound flocks in root_wake.native_prompt_started, and indexes in route_learning.AUDIT_INDEXES. Cutting interpreter startup is out of scope for this run.

## Watch out
At load 50-65, `office --version` alone takes about 5 s, and the prompt hook took 4.8-9.8 s. Most of the cost is Python starting up and loading Office, not lock waits. db.connect calls ensure_audit_indexes and migrate on every connection. On a 605 MB route_audit table, either can hold the hook far past its budget.

In the code: src/office/install.py HOOK_TIMEOUT_S=20; src/office/hooks.py PROMPT_HOOK_BUDGET_SECONDS=3.0; src/office/db.py connect(); run 21e8d885.
