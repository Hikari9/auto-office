# Executor seed qualification — #1555

This record accompanies the executor preference update in [#1555](https://github.com/Hikari9/auto-office/issues/1555). It describes release evidence, not a grant of route trust. The exact source table is in `catalog/executor-policy.yaml`; [the routing protocol](../protocol/routing.md#executor-owner-preferences-1555) explains the advisory rungs and role boundaries.

## What the code establishes

- Exact XS–XL rung memberships and conditional Hydrogen entries.
- Claude Opus medium only at L; high only at XL; AGY Opus denied. Sol medium denied outside L.
- Non-preferred Claude Opus low retains its prior neutral role policy, its prior XL-only automatic size restriction (the L lane admits only Opus medium), and all normal routing gates.
- Task-free Opus conformance probing retains its normal qualification gates. Automatic Opus executor routing requires a classified policy size, including legacy/raw requests; worker legacy behavior stays unchanged.
- Existing Engineering Index floors. Haiku xhigh clears S on its published 2026-12-19 score (36); its S missing-score exception stays in the policy and is dormant while that score is published. No score is synthesized.
- Automatic executor user allows cannot skip the floor. Worker behavior, planner/reviewer routes, adaptive scoring, exploration caps, quota reserve, and frontend bias are preserved.
- Workers retain their prior preference and model-restriction tables, including Opus medium at XL and the XL-only model restriction. This is necessary because the former table was shared by executor and worker.

## Qualification required before release

| Route | Repository evidence | Still required on the actual Office host |
| --- | --- | --- |
| `claude/claude-opus-5-5@medium` at L | Registered exact invocation; no completed exact Office probe recorded | Run the exact Claude medium probe; retain harness version and attempt receipt; verify actual role/trust/quota and bounded-task evidence |
| `claude/claude-opus-5-5@high` at XL | Historical exact Office probe recorded | Current effective role/trust and quota checks; confirm the new XL-only boundary |
| `codex/gpt-6.2-sol@medium` at L and `@high` at XL | Historical exact invocation probes recorded; registry still calls out qualification evidence | Current exact-route availability, effective role/trust, bounded real-task evidence, actual quota/spend and dated pricing |
| `agy/gemini-4-neon@medium` at L and `@high` at XL | Historical registry probes; #1414 records newer AGY exact-probe evidence | Reconcile the newer historical receipts with the installed harness version; verify role/trust, bounded task, actual quota/spend and dated pricing |
| Hydrogen XS/S/M entries | Existing specialist trial/qualification policy | Preserve that policy and its exact-route receipts; never substitute ordinary seed admission |

A probe proves invocation support, not task quality, trust, or quota. A public benchmark's cost per task is not this user's subscription quota cost. Do not add `trust-baseline.yaml` grants or rewrite registry status based only on this policy change. Do not activate an unproven Hermes equivalent or substitute AGY Opus.

Current #837/#845 runtime behavior makes historical trust audit evidence rather than a universal admission gate. Therefore this qualification checklist is an explicit release prerequisite; changing the ideal table alone cannot establish it. The strict floor rule for automatic executor user allows is implemented separately at routing stage 4. Real user-quoted pins, explicit recorded overrides, and Hydrogen's specialist policy keep their existing authority semantics.

## Reproducible acceptance

1. Check out the final PR head in an isolated worktree and inspect the live issue/PR for concurrent changes. Preserve user overlays and unrelated work.
2. Run `scripts/validate.sh --pr`; release requires `scripts/validate.sh --full` under the repository contract. Keep actual command output and the exact verified tree/SHA.
3. Inspect the installed Claude, Codex and AGY versions. Use `office doctor --probe-route claude/claude-opus-5-5@medium` for the missing exact Claude probe and record its actual result. Inspect current CLI help before any additional probe/qualification command; do not assume an older harness supports a flag.
4. Read current effective policy and route previews for all five task sizes. Capture exact model, effort, harness and preference rung, plus actual exclusions/quotas. Verify that Sol medium cannot be selected at M, Opus medium cannot be selected at XL, and the three XL routes are equal advisory peers. A fixture preview is not host qualification.
5. Verify all non-executor routing, including worker L/XL preferences and worker XL Opus-medium inference, remains unchanged. Keep the Haiku S canary caveat visible when collecting new results.
6. Reconcile route registry provenance and actual qualification evidence, then obtain independent review of the final SHA and release plan. Remove the draft/local-handoff gate only when every required check is evidenced.

## Rollback

Before installing the changed release, record the currently installed version/source and preserve the actual user policy and route/trust evidence. If qualification fails, leave the current runtime active and the PR unmerged. If an authorized release later misroutes, pause new affected dispatches, preserve in-flight tasks and receipts, restore the previously verified package/source, and recheck effective policy before resuming. Do not delete trust, quota, or execution history to make a route qualify.
