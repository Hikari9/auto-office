---
title: "Skip a redundant full-suite rerun by switching to the scoped gate, and stop the old integration job too"
author: Rico
date: 2026-12-02
branch: main
cost: { minutes: 27, tokens: 34415 }
id: l-b928f181
scope: repo
status: active
src: agent
touches:
  - ".scratch/main-green-1202/issue.md"
  - ".scratch/main-green-1202/goal.txt"
  - ".office/plans/4d1c6692/PLAN.md"
  - ".scratch/54b2b341/RESUME.md"
---

## Decided
When a full-suite integration check is redundant (the change touches no scoped-gate pinned file, and the failing tests are proven by task checks), switch the run-level check to the scoped PR gate instead of re-running the whole suite. Rico (2026-12-02): "make sure you only run the tests that didn't pass yet."
A run's pinned full-suite timeout cannot be set on the run directly. Set it in user config, re-pin the run with --apply-verification and a quote, then restore the user config so other runs keep the default.

## Tried and ruled out
office config --run <id> verification.full_suite_timeout_seconds <n>: refused, because only claude.auto_trust can be set per run.
Killing only the running validate.sh after amending the checks: the old integration job keeps going. It treats the killed check as a failure and starts a full pytest --all on a pre-existing-base checkout, which is another full suite.

## Watch out
Amending run-level checks queues a new integration check, but it does not cancel the job already running on the old checks. Stop that job's office _job process too, with the user's approval (the auto-mode classifier denies killing suites without it), then run office resume.
office queue pause --run <id> holds queued integration checks but does not stop one already running, including its pre-existing-base comparison.

In the code:
- office config verification.full_suite_timeout_seconds 14400; office config --run <id> --apply-verification --quote "<words>"; office config verification.full_suite_timeout_seconds 7200
- Pre-existing comparison checkouts live under runs/<run>/checkouts/preexisting-G<gate>/
- Runs 4d1c6692 (#1421) and 54b2b341 (#1414).
