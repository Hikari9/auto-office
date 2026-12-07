---
title: A run that changes routing fall-through needs the full suite before landing; old tests still assert the stop
author: Rico
date: 2026-12-06
branch: office/15acf78d/landed
id: l-55b27266
scope: repo
status: active
src: agent
touches:
  - src/office/dispatch.py
  - src/office/guide.py
  - src/office/rerun.py
  - tests/v31/test_issue_858_quoted_amend_route.py
---

## Decided
When a run changes a cross-cutting behaviour such as route fall-through, its scoped PR gate can pass while older tests elsewhere still assert the old behaviour. Run 15acf78d (#1454) passed lane review and its scoped checks. The full suite on the composition then found 8 failures that pass on main. Fix them in the composition before landing. Each fix is one of three kinds:
- a real code bug: guide.route_waiting crashed when the connection was None, and a worker stopped at its time limit was relaunched every 30 minutes forever;
- a restored hint: the recovery text points at office inspect route again;
- a test rewritten to the new contract: a denied or walled quoted route never runs and the swap is disclosed. The deny is not weakened.

## Watch out
- A timeout (wall-cap) failure must not join the all-rungs-benched route_fallback wait. That wait relaunches the hung worker every bench TTL with no limit. It must fall through the remaining rungs and then block.
- When codex is out of credits, the reviewer falls back to claude opus@low.

In the code: src/office/dispatch.py job_route_fallback; src/office/guide.py route_waiting; src/office/rerun.py recovery_hint; tests/v31/test_issue_858_quoted_amend_route.py; .scratch/15acf78d/fix-report.md
