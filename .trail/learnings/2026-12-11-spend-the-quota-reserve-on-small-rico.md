---
title: Spend the quota reserve on small tasks with a quoted Sonnet medium pin; a route override did not lift the Sonnet high size deny
author: Rico
date: 2026-12-11
branch: main
cost: { minutes: 1, tokens: 1466 }
id: l-c18e6dbe
scope: repo
status: active
src: agent
touches:
  - catalog/role-policy.yaml
  - src/office/route_override.py
  - src/office/dispatch.py
---

## Decided
When the quota reserve blocks every executor route and Rico says to spend the reserve, dispatch M/L tasks with a quoted pin on Sonnet 5.5 high and XS/S tasks with a quoted pin on Sonnet 5.5 medium. Sonnet high is a shipped deny at XS/S, while Sonnet medium is allowed at S, so the quote alone is enough.

## Tried and ruled out
- A quoted Sonnet high pin for S tasks: refused as route-denied (shipped). A quote cannot lift a deny.
- `office route override` with --rico-quote/--quoted-at for that route: the receipt was issued, but dispatch still refused the S tasks and `override --list --run <short id>` showed no receipts.
- Dispatching two tasks with overlapping scope in one call: the whole call is refused as scope-held, and the first task does not launch either. Dispatch them separately.

## Watch out
A contract amendment for one task records the whole edited PLAN.md, so edit every task's scope before the first `office amend --contract`. A second amend then fails as plan-not-edited.

In the code:
- office dispatch T2 --as claude/claude-sonnet-5-5@medium --quote "<words>"
- catalog role policy: sonnet@high deny XS,S; sonnet@medium allow S- Files: catalog/role-policy.yaml (size-scoped executor denies), src/office/route_override.py (override receipts), src/office/dispatch.py (scope-held refusal)
