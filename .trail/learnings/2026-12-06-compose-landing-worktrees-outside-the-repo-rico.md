---
title: Compose landing worktrees outside the repo; a suite run from inside .scratch ran about ten times slower
author: Rico
date: 2026-12-06
branch: main
cost: { minutes: 52, tokens: 375677 }
id: l-c72e1e7f
scope: repo
status: active
src: agent
touches:
  - src/office/route_learning.py
  - tests/test_route_audit_index_retention.py
  - plugin-dist/docs/orchestrator-reference.md
  - ".scratch/15acf78d/entry.md"
  - ".scratch/15acf78d/fixcl.py"
  - ".scratch/15acf78d/commit-msg2.txt"
  - ".scratch/15acf78d/full-suite2.sh"
  - scripts/validate.sh
  - CHANGELOG.md
---

## Decided
Put a hand-composed landing worktree outside the auto-office checkout (here /Users/rico/Git/.worktrees/auto-office-<run>-landed), not under the repo's .scratch/. A full suite run from .scratch/<run>/compose reached only 53% in 7.5 hours with low CPU. The same suite from a worktree outside the repo reached 25% in about 20 minutes before another suite started. The cause is not proven. A likely one is tests or helpers that walk up from the cwd and find the live checkout's .office/ state.

## Tried and ruled out
- git worktree move kept the old .venv, whose scripts point at the old path. Delete .venv after moving; validate.sh recreates it.

## Watch out
- Two full suites at once (SO67) roughly quarters the speed. Check pgrep -f '[v]alidate.sh --full' across all repos before starting, and hold the push too: the pre-push hook runs validate.sh --pr.
- A wrapped suite's background task can exit 0 after being killed. Read the EXIT= line in the log.

In the code: scripts/validate.sh --full; .scratch/ is in the global git excludes but sits inside the repo tree.
