---
title: "Repair a stacked lane in stack order even when Office's next line says otherwise, and nudge resumed workers"
author: Rico
date: 2026-12-05
branch: main
cost: { minutes: 1, tokens: 1026 }
id: l-dee0b6ef
scope: repo
status: active
src: agent
touches:
  - catalog/routes.tsv
  - src/office/guide.py
  - src/office/rerun.py
  - src/office/verification_coverage.py
---

## Decided
When a convergence RECHECK repair re-accepts the bottom task of a stacked lane, rerun the dependents in stack order (the task directly above first), even when Office's next: line names the top task first and says the middle one "waits". Office 3.36 prints that order reversed (filed as #1485, regression of #621). Use --resume for a restack-only rerun: it merges the new parent revision into the worktree and is cheap.

After a rerun --resume, send the worker an explicit office prompt about 45 s after launch. In this run Office's own resume message was typed into the Claude input box but never submitted, and the watchdog later reported an idle stall.

A version-only RECHECK finding (main shipped the same patch number) can repeat every round while main keeps releasing. Fix it with an amendment that says "git fetch origin, next free PATCH over origin/main at repair time", never an exact number, and expect it to come back at integration as a rebase conflict that needs composing by hand.

## Tried and ruled out
- office rerun T2 as next: suggested while T3 (T2's parent) was paused for restack: wrong order. T3 had to go first.
- office executor-context T2 continue on a session that had already exited: refused no-live-executor. The context-cap prompt can outlive its dispatch; check status for the live dispatch id.

## Watch out
- A task whose diff touches plugin-dist mirrors, catalog/routes.tsv or _version.py cannot mark the platform self-review lens "skipped". Preflight refuses it at the round cap. Tell the executor to review it (mirrors byte-identical, catalog parses).
- A ledger "out-of-scope" disposition takes no argument. An S-slate finding ("routing picks Terra, not Haiku, with an empty user policy") was dismissed by the orchestrator: slate order is a seed preference and routing ranks by adaptive fit by design.

In the code: src/office/guide.py (next: line for RECHECK repairs), src/office/rerun.py, src/office/verification_coverage.py _SCOPED_GATE_SHA256 (re-pin when tests/contracts files change, then the full suite is required).
