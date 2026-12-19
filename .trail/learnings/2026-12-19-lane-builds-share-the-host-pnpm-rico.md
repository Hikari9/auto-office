---
title: Lane builds share the host pnpm store but keep HOME and credentials isolated
author: Rico
date: 2026-12-19
branch: main
cost: { minutes: 1, tokens: 1189 }
id: l-8ef90460
scope: repo
status: active
src: agent
touches:
  - src/office/convergence.py
---

## Decided
The composed lane build keeps HOME, XDG and TMP on a throwaway dir but shares the host pnpm store through npm_config_store_dir. The store holds no credentials, and without it every lane build re-downloads 1000+ packages and times out on a slow link (#1667). The store path is found from the host's npm_config_store_dir, or else pnpm's platform default, and is used only when it is an existing absolute directory.

## Tried and ruled out
- Running `pnpm store path` on the host to find the store: it reads repo and user .npmrc, which the isolated env is meant to keep out.
- A per-run --store-dir workaround on run 77d22d0f: Rico wanted Office itself fixed.
- Re-pinning worktree.setup on a live run in the same change: left as a follow-up to keep the fix small.

## Watch out
`office start` with an Opus 5.5 high orchestrator at gear S refuses with planner-consent; ask live and rerun with --planner inline --quote.

In the code: src/office/convergence.py _isolated_build_environment, _check_production_build; run 6946bc8d.
