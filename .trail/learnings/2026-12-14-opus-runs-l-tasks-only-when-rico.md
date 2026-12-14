---
title: Opus runs L tasks only when they are UI or risky; Sonnet high is the L default
author: Rico
date: 2026-12-14
branch: l-route-ui-risky
cost: { minutes: 1, tokens: 1703 }
id: l-9b73efee
scope: repo
status: active
src: agent
touches:
  - scripts/validate.sh
  - catalog/executor-policy.yaml
  - src/office/executor_slates.py
  - src/office/candidates.py
  - tests/test_l_escalation.py
---

## Decided
- L executors default to Sonnet 5.5 high. Opus 5.5 medium is an escalation row that takes rung 1 only for a frontend-heavy task, a plan task with integration_risk high, or planner intent migration (Rico 2026-12-14: "Opus for UI/risky L only"; Opus medium at L cost about 1.7x Sonnet high per finished task).
- Rico chose the risky signals: integration_risk high plus intent migration. No existing tag meant prod data, auth or security, so none were added.
- Escalation is applied after the frontend bias, so Opus is first and Neon second for UI tasks.

## Tried and ruled out
- Reading integration_risk from the task row: it is not stored there. It lives only on the plan task, so routing reads it through state.current_plan.
- Reusing evidence tags as routing inputs without a decision: they are documented as never read by routing, so Rico had to choose the signals first.

## Watch out
- The change edits three pinned contract tests (test_executor_policy, test_route_parity, test_route_policy_effective). Their digests were re-pinned, but landing needs scripts/validate.sh --full, not the scoped gate.
- Contract CLI smokes need a venv inside the worktree (uv venv, then uv pip install -e '.[test]').
- test_plugin_distribution fails on a stray .DS_Store even on main.

In the code: catalog/executor-policy.yaml (L slate, escalation row), src/office/executor_slates.py (escalation_reason, escalate), src/office/candidates.py, tests/test_l_escalation.py. PR #1628.
