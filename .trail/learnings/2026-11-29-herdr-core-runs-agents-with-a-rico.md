---
title: "herdr-core runs agents with a bare PATH, and Claude and Codex report status to it"
author: Rico
date: 2026-11-29
branch: main
cost: { minutes: 1, tokens: 608 }
id: l-8bce54dc
scope: repo
status: active
src: agent
touches:
  - src/office/dispatch.py
---

## Decided
- Claude Code and Codex (run with --no-daemon) emit OSC 7501 themselves, so herdr-core status (idle, working, done, blocked) needs no hook integration, unlike old herdr. Watchers read it from hc get or hc events.
- Office's first hc backend hosts the existing headless supervisor in a visible hc terminal (supervisor-in-pane form), so correctness does not depend on OSC status. Interactive steerable hc agents are a follow-up.

## Tried and ruled out
- hc run claude by bare name: spawn_failed. The hc core started by herdr-app via launchd has PATH=/usr/bin:/bin:/usr/sbin:/sbin.

## Watch out
- Every hc launch must pass an absolute program path or /usr/bin/env PATH=...; Codex hooks exit 127 otherwise. "hc server restart --fresh" from a normal terminal outside Herdr fixes it for new terminals (user's call, never an agent's).
- Never start the hc core from inside a Claude Code session: it inherits CLAUDE_CODE_CHILD_SESSION and turns off transcript saving for its terminals.
- hc send refuses a blocked terminal with exit 9 unless --force.
- hc machine add installs herdr-core on the remote host: a production write for prod servers.

In the code:
- herdr_usable() in src/office/dispatch.py gates panes on HERDR_ENV=1; inside hc that is unset, so Office falls back to headless without an hc backend.
- Probe notes: .scratch/herdr-core-migration-2026-11-29/plan.md
