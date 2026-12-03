---
title: "Changes that edit pinned contract tests need the full suite to land, not the scoped PR gate"
author: Rico
date: 2026-12-02
branch: main
cost: { minutes: 68, tokens: 191166 }
id: l-78827d00
scope: repo
status: active
src: agent
touches:
  - ".scratch/1414/goal.txt"
  - ".scratch/54b2b341/before-route-list.txt"
  - ".scratch/54b2b341/before-effective-executor.json"
  - ".scratch/54b2b341/before-effective-by-size.txt"
  - ".office/plans/54b2b341/PLAN.md"
  - ".scratch/54b2b341/core.diff"
  - ".scratch/54b2b341/RESUME.md"
  - scripts/validate.sh
  - tests/v31/test_verification_coverage.py
---

## Decided
When a change edits any test file whose checksum is pinned for the scoped PR gate (the tests/contracts files listed in the scoped-gate pin set), update those pins in the same change and set the run-level check to the full suite from the start. Office land refuses scoped proof for such a change (integration-coverage-incomplete) even when validate.sh --pr passes.

## Tried and ruled out
Landing on scripts/validate.sh --pr after re-pinning: the integration check passed (948 tests) but land refused, so the run had to amend to the full suite and wait 40+ minutes again.

## Watch out
Editing the contract tests without re-pinning fails tests/v31/test_verification_coverage.py::test_scoped_gate_pins_match_reviewed_source at integration. Routing and catalog slate changes usually touch test_route_parity, test_route_policy_effective and test_executor_policy, which are pinned.

In the code:
- src/office/verification_coverage.py _SCOPED_GATE_SHA256 (re-pin with shasum -a 256 <file>)
- Run 54b2b341 (#1414) hit this on 2026-12-02.
