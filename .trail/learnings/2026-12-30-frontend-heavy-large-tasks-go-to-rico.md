---
title: Frontend-heavy large tasks go to Opus low or Neon high; every other large task starts on Sonnet high
author: Rico
date: 2026-12-30
branch: feat/1852-frontend-gemini
id: l-98fc730a
scope: repo
status: active
replaces: l-9b73efee
src: agent
touches:
  - CHANGELOG.md
  - SKILL.md
  - catalog/executor-policy.yaml
  - catalog/role-policy.yaml
  - catalog/routes.tsv
  - config/config.default.yaml
  - docs/route-discovery.md
  - plugin-dist/catalog/executor-policy.yaml
  - plugin-dist/catalog/role-policy.yaml
  - plugin-dist/config/config.default.yaml
---

## Decided
A frontend-heavy large task goes to Opus low or Gemini Neon high, and Sonnet high is the last fallback. A frontend-heavy medium task goes to Gemini Helium high, then Sonnet high. Every other large task starts on Sonnet high, also when it is risky or a migration. Rico, 30 December 2026: "Opus low leads, then Neon high. But let office decide based on usage remaining. Sonnet high becomes the candidate instead of opus when task is not frontend". This replaces the rule of 14 December that moved Opus medium first for UI, risky and migration tasks.

## Tried and ruled out
A new weighing for usage. Main asked for the one Office already has.

## Watch out
Usage alone turns the order between Opus and Neon only when Opus is close to its reserve. The quota score can move a route by 0.05 at most, and the difference between first and second preference is 0.045.

In the code: `executor_frontend` in `catalog/executor-policy.yaml`, `executor_slates.frontend_slate`, `adaptive.recommend` (`tier`), `routing.frontend_gemini`.
