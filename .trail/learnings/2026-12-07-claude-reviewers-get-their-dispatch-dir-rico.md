---
title: "Claude reviewers get their dispatch dir through settings, not the add-dir flag, and an empty reply falls to the next route"
author: Rico
date: 2026-12-07
branch: main
cost: { minutes: 57, tokens: 194678 }
id: l-15141499
scope: repo
status: active
src: agent
touches:
  - ".scratch/reviewer-access-1207/goal.md"
  - ".scratch/reviewer-access-1207/probe.py"
  - ".office/plans/60366706/PLAN.md"
  - adapters/seed/claude.yaml
---

## Decided
Claude reviewer and vision sessions get their dispatch dir and read roots through --settings permissions.additionalDirectories, not --add-dir (#1516, #1499). Measured on Claude Code 2.1.337 on 2026-12-07 with a pty probe: --add-dir of an untrusted dir opens "Adding a new directory ... No, start without it / Yes, add it", preselected on No. Text typed while that dialog is up is held, and Enter does nothing, so Office's brief pointer sits "typed but unsubmitted". The settings route shows no dialog, and Read of brief.md works in both interactive and -p sessions.
An empty reply from an ended reviewer counts as a failed launch and moves to the next route with no re-prompt. A startup check (the reviewer writes the brief's nonce to ack.txt) applies to interactive pane reviewers only.

## Tried and ruled out
- Fixing only the auto-trust matcher: the dialog wording still parses. The failure is a race, where the pointer is typed into the dialog before it is answered, so removing the dialog is more robust.
- Requiring the ack from headless or agy plan-mode reviewers: they cannot write files, so every working agy review would fail. The empty-reply rule covers them instead.

## Watch out
- Without --add-dir, the dispatch dir is no longer a sandbox write root, so it is named in sandbox.filesystem.allowWrite.
- Task checks in Office worktrees cannot use .venv/bin/python, because worktrees have no venv. Use env PYTHONPATH=src with the main checkout's venv. An amended check does not clear an "unavailable" checks block; office resume re-runs it.

In the code: adapters/seed/claude.yaml reviewer/vision argv; read_scope.claude_sandbox_settings(sandbox=); gates.await_canary, gates.review_canary_seconds (OFFICE_REVIEW_CANARY_SECONDS); plans._repin_open_review; probe: pty + pyte via uv run --with pyte.
