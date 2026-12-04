---
title: "Pass a pane reviewer's whole command to herdr pane run as one argument"
author: Rico
date: 2026-11-29
branch: main
cost: { minutes: 1, tokens: 1173 }
id: l-6f619f75
scope: repo
status: active
src: agent
---

## Decided
Start a fastlane reviewer in a Herdr pane by passing the whole command line to `herdr pane run <pane>` as ONE argument, so the pane's shell parses it.

## Tried and ruled out
Building the line as an unquoted shell string (herdr pane run wW6:p9 cd X && codex exec ... < brief). The calling shell split it: the pane got only "cd X", and codex ran in the caller's own shell, invisible, for ~10 minutes. The verdict was valid but the visible-pane requirement was missed.

## Watch out
After starting a pane reviewer, read the pane (herdr pane read <pane> --source visible) within ~15 s and confirm codex is running there before waiting on its -o verdict file.

In the code:
- REPL: $`herdr pane run ${pane} ${line}` (the $ template quotes the value as one argument), not $(string).
- codex exec -s read-only -m gpt-6-luna -c model_reasoning_effort=high -o <verdict.md> - < <brief.md>
