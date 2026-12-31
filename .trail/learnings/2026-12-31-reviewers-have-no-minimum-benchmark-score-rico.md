---
title: Reviewers have no minimum benchmark score; the preferred order and the denies decide who reviews
author: Rico
date: 2026-12-31
branch: fix/no-reviewer-score-minimum
id: l-6ee595ab
scope: repo
status: active
src: agent
touches:
  - config/config.default.yaml
  - catalog/role-policy.yaml
  - docs/routing-floor-audit.md
---

## Decided
Plan, code and integration reviewers have no minimum benchmark score. On 2026-12-31 main (the rico-mode orchestrator) chose this under Rico's condition: no model is shut out and Luna high stays first. The preferred order and the role denies decide who reviews. Executor minimums stay, because Rico's rule "minimum always applies" is about executors.

## Tried and ruled out
- A new minimum on the newer Intelligence Index: the line that admits the same routes runs directly under Luna high, so any small rescoring would drop the first reviewer. Models without a score there would all need an exception.
- Staying on the old index: every new model lacks a score on it and needs an exception.

## Watch out
Integration review borrows the order and the floor of code review, but not its denies. The old minimum was the only thing keeping newer Opus above low, Sonnet, Sol and Neon out of it, so they are now denied there by name. Older generations that already qualified there still do. A future generation is not denied there until someone adds it.

In the code: config/config.default.yaml roles.plan_reviewer.floor and roles.code_reviewer.floor, catalog/role-policy.yaml integration_reviewer, newest_generation_passes (does something only under a minimum a user config sets).
