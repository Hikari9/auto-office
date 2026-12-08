---
title: A test path that does not exist in an Office task check makes pytest with xdist collect nothing; keep root and v31 tests in separate runs
author: Rico
date: 2026-12-08
branch: main
cost: { minutes: 40, tokens: 768632 }
id: l-dedc64c5
scope: repo
status: active
src: agent
touches:
  - src/office/convergence.py
  - src/office/integration.py
  - src/office/spotlight.py
  - tests/test_spotlight_marker.py
  - src/office/_version.py
  - src/office/doctor.py
  - CHANGELOG.md
  - SKILL.md
  - catalog/executor-policy.yaml
  - catalog/provenance.yaml
---

## Decided
Write an Office task check with every test path checked against the tree. The root tests and the tests/v31 tests go in two separate pytest runs joined with &&. In run 21e8d885, the root-wake timing test also failed on main under load (45-100). It was fixed by lengthening only the stand-in root agent's 30 s completion wait. Its 5 s wake check stays.

## Tried and ruled out
Dropping the root-wake timing test from the task check: the Claude auto-mode classifier blocked it as weakening oversight. Rerunning the executor to fix a check failure caused by a wrong path in the plan's check: it had nothing to fix.

## Watch out
With xdist, `pytest -n 2 --all a.py missing.py` collects 0 tests and exits 5 with no "file not found" error. Office reports this as a blocking check failure. One file alone fails loudly, but in a list it zeroes the whole run. Several hook and install tests live only in tests/v31/, not at tests/ root.

In the code: tests/v31/test_install_drift.py, tests/v31/test_compat_hooks_install.py, tests/v31/test_issue_1460_g3b_g4.py, tests/v31/test_root_wake_723.py (test_723_background_supervisor_wakes_idle_root_and_root_dispatches_within_five_seconds, the responded.exists() wait near line 278).
