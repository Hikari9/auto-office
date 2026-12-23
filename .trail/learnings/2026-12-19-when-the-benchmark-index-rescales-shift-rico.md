---
title: "When the benchmark index rescales, shift executor floors by the measured amount so the same routes qualify"
author: Rico
date: 2026-12-19
branch: main
cost: { minutes: 181, tokens: 472833 }
id: l-907f15d9
scope: repo
status: active
src: agent
touches:
  - catalog/executor-policy.yaml
  - plugin-dist/catalog/executor-policy.yaml
  - tests/v31/test_ei_repin_2026_12_19.py
  - CHANGELOG.md
  - catalog/benchmarks.tsv
  - catalog/provenance.yaml
  - docs/benchmarks/aa-engineering-index-repin-2026-12-19.md
  - docs/executor-seed-qualification-1555.md
  - docs/route-discovery.md
  - docs/routing-floor-audit.md
---

## Decided
When Artificial Analysis rescales its Engineering Index, executor floors move to the new snapshot by the measured shift, so every size admits the same routes. Rico's routing call on 2026-12-19 (relayed by the rico-mode deputy): the December 19 snapshot scored about 4.4 points lower than November, so every floor dropped 4. The old index rows stay, because runs pinned before the change still read them. Routes AA stops scoring get no invented score. Argon high got a missing-score XL exception, the same kind Argon medium already has at L.

## Tried and ruled out
- Re-pinning the index without moving the floors: Terra low drops out of XS and Sonnet 5.5 high out of L.
- A 5-point shift: it admits Haiku high and Hydrogen low at S, and Sol 6.2 low and Opus low at L.
- Adding scores for efforts that AA scores only in December (Sonnet xhigh, Terra xhigh and others): that would let new routes qualify. Haiku xhigh was the exception, since it already qualified at S through its owner exception.

## Watch out
- Count model-efforts scored in both snapshots, not all December-scored ones: 28 paired, 29 with a December score. The reviewer caught a wrong 29.
- AA comparison pages show integers only, with no date. Same-day fetches serve as the dated snapshot.
- The default executor role floor in config also names the index and must move with the size floors.
- A new test module needs a row in the test-retirement inventory.
- Editing pinned contract tests needs their scoped-gate digests re-pinned.

In the code: catalog/executor-policy.yaml (benchmark_index, floors, floor_exceptions), catalog/benchmarks.tsv "Artificial Analysis Engineering Index (2026-12-19)" rows, config/config.default.yaml roles.executor.floor, src/office/adaptive.py benchmark_midpoint 38 to 34, src/office/verification_coverage.py digests, docs/benchmarks/aa-engineering-index-repin-2026-12-19.md, PR #1676.
