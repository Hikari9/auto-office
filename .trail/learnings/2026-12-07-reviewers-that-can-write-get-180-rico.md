---
title: Reviewers that can write get 180 seconds to acknowledge their brief; read-only reviewers get their review timeout
author: Rico
date: 2026-12-07
branch: main
cost: { minutes: 26, tokens: 37142 }
id: l-7f40622d
scope: repo
status: active
src: agent
touches:
  - CHANGELOG.md
  - SKILL.md
  - catalog/executor-policy.yaml
  - catalog/provenance.yaml
  - catalog/role-policy.yaml
  - catalog/routes.tsv
  - docs/contract-suite.md
  - docs/route-discovery.md
  - docs/routing-floor-audit.md
  - docs/test-retirement.md
---

## Decided
The reviewer startup check has two deadlines (requirements r3 of run 60366706, 2026-12-07). A reviewer that can write to its dispatch dir must acknowledge its brief nonce within 180 s. A read-only reviewer that buffers its output to the end, such as agy plan mode (Hydrogen), must acknowledge by its review's hard timeout. No verdict is accepted without the nonce.

## Tried and ruled out
- 180 s on every launch form: it would stop working Hydrogen reviews, because their output, and so the nonce, only lands at the end.
- Accepting a valid verdict without the nonce: the independent reviewer rejected it, because a reviewer that never acknowledged could still pass.

## Watch out
Which deadline applies is decided by the launch profile's write grant to the dispatch dir, never by the harness name. hermes headless and the pi and opencode pane forms can write but don't declare it yet (dispatch_dir_write), so they get the long deadline.

In the code: gates.review_canary_seconds (180), gates.review_canary_readonly_seconds (3600) or profile max_minutes; profile key dispatch_dir_write.
