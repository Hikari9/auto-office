---
title: "After a hand-composed task branch, validate it yourself; office resume retries integration on the old accepted revision"
author: Rico
date: 2026-12-06
cost: { minutes: 26, tokens: 477197 }
id: l-457fd8c3
scope: repo
status: active
src: agent
touches:
  - src/office/route_learning.py
  - tests/test_route_audit_index_retention.py
  - plugin-dist/docs/orchestrator-reference.md
  - docs/doctor-lock.md
  - plugin-dist/docs/doctor-lock.md
  - src/office/root_wake.py
  - tests/test_hook_bounded_lock_wait.py
  - docs/orchestrator-reference.md
  - src/office/db.py
  - tests/test_doctor_lock.py
---

## Decided
After composing an accepted task by hand on its task branch (because main released while the run waited), do not expect office resume to pick up the fix. It retries integration on the task's accepted revision on the old base, so it runs a full suite on a tree that cannot land. Validate the composed branch head yourself with the full suite, get an independent review of the remerge diff, then merge the PR and close with --landed-externally.

Queue your own full suite behind another run's with a small shell script started as a background task that waits on the bracket pgrep pattern with no timeout, then runs the suite and appends an exit marker to its log.

## Tried and ruled out
- office resume after pushing the composed branch: Office started a full suite in the run's _integration worktree on its own "office: land T1" commit (old accepted revision, old version), and its next line still named the old main conflict.
- Waiting inside a REPL script or a shell command with a timeout: the wait ended at its timeout while the other suite was still running, and ours then started beside it.
- PYTEST_ADDOPTS=-v with scripts/validate.sh: no per-test names, because validate.sh passes -q and the two cancel out.

## Watch out
- Main released three times (3.36.1, 3.36.2, 3.36.3) during one load-hold wait. Fetch and re-merge right before each suite attempt.
- Load-scheduler holds stop a 40+ minute suite partway; ask for a go window of about an hour.
- Codex can be out of workspace credits; pi with gpt-6-luna:high does the same read-only review.

In the code: PYTEST_ADDOPTS="-v -v" scripts/validate.sh --full prints each test result, so an interrupted run still names failures. pi -p --model gpt-6-luna:high --no-session --tools read,grep,find,ls "<prompt>". git show --remerge-diff <merge> for the review input.
