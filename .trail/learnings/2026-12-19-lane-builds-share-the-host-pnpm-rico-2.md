---
title: Lane builds share the host pnpm store and metadata cache under both npm_ and pnpm_ variables
author: Rico
date: 2026-12-19
branch: main
cost: { minutes: 48, tokens: 86545 }
id: l-b646c9ec
scope: repo
status: active
replaces: l-8ef90460
src: agent
touches:
  - docs/review-convergence.md
  - plugin-dist/docs/review-convergence.md
  - tests/v31/test_convergence_contract.py
  - CHANGELOG.md
  - src/office/_version.py
  - src/office/convergence.py
  - ".office/plans/6946bc8d/PLAN.md"
  - ".scratch/office-1667-pnpm-store/uvlock-issue.md"
  - ".scratch/office-1667-pnpm-store/b1.md"
  - ".scratch/office-1667-pnpm-store/b2.md"
---

## Decided
The isolated lane build keeps HOME, XDG and TMP on a throwaway dir but shares two host pnpm directories. One is the content-addressed store, and the other is the metadata cache. Neither holds credentials. Each is set under both variable families, because pnpm 10 and earlier read npm_config_* while pnpm 11 reads only pnpm_config_*. Paths come from host env overrides or pnpm's platform defaults, and are used only when they are existing absolute directories.

## Tried and ruled out
- npm_config_store_dir alone (3.50.1, #1678): pnpm 11.29.0 ignores it, so `pnpm store path` still named the throwaway home. The unit tests passed and so did the full suite. Only a real pnpm smoke check caught it.
- Store without the metadata cache: on pnpm 11, packages are reused (394), but `--offline` fails, because the supply-chain check needs cached metadata. Store plus cache: exit 0 in 3.5 s, 0 downloaded.
- Running `pnpm store path` with the host env to find the store: it would read repo and user .npmrc.

## Watch out
Verify package-manager env changes with the real binary under the real isolated env, not only unit tests of the env dict.

In the code: src/office/convergence.py _host_pnpm_store, _isolated_build_environment; smoke = offline frozen install of a copied package.json + pnpm-lock.yaml with the env from _isolated_build_environment. Runs 6946bc8d (3.50.1) and 95b41dab (3.50.2).
