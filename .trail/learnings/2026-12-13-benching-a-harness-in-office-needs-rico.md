---
title: Benching a harness in Office needs a deny per model and role; a bare harness wildcard matches nothing
author: Rico
date: 2026-12-13
branch: main
cost: { minutes: 12, tokens: 112190 }
id: l-14bd19db
scope: repo
status: active
src: agent
touches:
  - ".scratch/codex-bench-1213/undo-codex-bench.sh"
  - ".scratch/codex-bench-1213/unbench-brief.md"
  - ".scratch/codex-bench-1213/issue-main.md"
  - ".scratch/codex-bench-1213/issue-wildcard.md"
  - ".scratch/codex-bench-1213/goal.md"
---

## Decided
To bench a whole harness (codex out of 5h quota), deny every codex model per role in the Office user layer: 10 models x 9 roles = 90 rules. Run a2748dcf uses a dedicated planner because user policy denies Opus 5.5 @high as a planner.

## Tried and ruled out
A bare harness wildcard deny (office route deny codex --wildcard --role <r>): it is written to config but matches no route, so codex still dispatched. Filed as #1605.

## Watch out
office route deny without --role is refused. Each CLI call takes ~3-5 s, so 90 rules take ~5 min.

In the code:
- office route deny codex/<model> --wildcard --role <role>; undo: office route clear codex/<model> --wildcard --role <role>
- Verify: office route policy --effective --list | grep -c 'codex/.*dispatches ('
- Undo script: .scratch/codex-bench-1213/undo-codex-bench.sh
