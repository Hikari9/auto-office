# Gemini Helium replacement qualification

**Status:** Stage 3, reviewer admission (2026-12-27, #1774). Helium holds Hydrogen's three conditional executor rows behind the same Hydrogen gate (`hydrogen_trials`) and now shares Hydrogen's three reviewer roles (`code_reviewer` and `plan_reviewer` at `high`, `visual_reviewer` at `low`) behind the same exact-allow and fresh-probe gate. Hydrogen stays unchanged as the way back (its reviewer allows, exact `--as` pins and rollback rows). No inherited receipts, no worker, planner, integration reviewer, XL or xhigh role, and no benchmark floor change.

## Same-snapshot benchmark evidence

Collected December 19, 2026 UTC. Artificial Analysis identifies Helium as the successor to Hydrogen. These are exact displayed, same-effort results from the [Helium](https://artificialanalysis.ai/models/gemini-helium) and [Hydrogen](https://artificialanalysis.ai/models/gemini-4-hydrogen) family pages under **Intelligence Index v5.1**, not results from the Antigravity CLI.

| Effort | Hydrogen → Helium score | Score difference | Hydrogen → Helium minutes/task |
| --- | ---: | ---: | ---: |
| Low | 22 → 25 | +3 | 1.5 → 1.0 |
| Medium | 36 → 40 | +4 | 4.2 → 2.9 |
| High | 47 → 50 | +3 | 9.1 → 6.4 |
| Extra High | 50 → 55 | +5 | 14.4 → 10.8 |

The [release analysis](https://artificialanalysis.ai/articles/gemini-helium) separately reports stronger Extra High terminal results and higher hallucination on its knowledge test. Neither observation proves a safer reviewer, account quota equivalence, or faster Office work. Do not use the v5.1 headline index for executor admission, which is pinned to the November Engineering snapshot, or for the separate v4.3.2 planner/reviewer floors. The new November benchmark entries are deliberately null; no Hydrogen scores are copied. Minimal is omitted: [Google documents four Antigravity tiers](https://antigravity.google/docs/models/#gemini-helium), not the API's Minimal option.

## Complete the handoff on a signed-in Antigravity install

1. From this PR checkout, use the matching Office version. Read back `agy --version` and the exact entries in `agy models`; do not use the account default. Verify the expected combined IDs `gemini-helium-low`, `gemini-helium-medium`, `gemini-helium-high`, and `gemini-helium-xhigh`. The official docs show Extra High explicitly; the other candidate IDs follow the documented effort-suffix convention and are not local proof.
2. Run `office doctor --probe-route agy/gemini-helium@low`, then repeat individually for `medium`, `high`, and `xhigh` if budget permits. Keep a successful exact model/effort readback for the current Antigravity version and adapter hash. A probe may use account quota. Stop on auth/policy denial, identity mismatch, or missing write isolation; do not reuse a Hydrogen receipt or treat an API score as a pass.
3. Before a cutover, compare the active executor candidates in a **single dated Engineering Index snapshot**, replay the existing floors and fallback order, and validate account quota behavior. Stage a small, disabled-by-default executor canary with independent review, keeping Hydrogen available for rollback. Do not extend to reviewer, XL, or additional size/role lanes on this evidence. A separate reviewed cutover must decide benchmark floors from the same snapshot and what happens to old exact route pins. Existing historical policy and receipts stay intact.

## Stage 2: executor cutover (2026-12-20)

The step 3 comparison ran on a single dated snapshot, the Artificial Analysis Engineering Index (2026-12-19), the same snapshot every executor floor reads (XS 27, S 33, M 36):

| Size and effort | Hydrogen | Helium | Floor | Clears |
| --- | ---: | ---: | ---: | --- |
| XS low | 32 | 34 | 27 | yes |
| S medium | 44 | 47 | 33 | yes |
| M high | 52 | 55 | 36 | yes |

Helium clears each size at the effort it would run with no `floor_exception`, so the floor stays the November floor minus 4. `catalog/executor-policy.yaml` `executor_preferred` replaces each `gemini-4-hydrogen` row with `gemini-helium` at the same rung, effort, harness and conditional flag, and `policy_version` moves to `owner-xs-xl-peers-2026-12-20-helium-executor`. `worker_preferred` is unchanged.

- **Gate:** the Hydrogen executor gate applies to Helium unchanged: the size/effort table (XS low, S medium, M high, none for L, never XL), the exact-probe veto, the safe-task rule, `routing.hydrogen_trials.enabled` and the canary limits. Refusal codes and messages name the model (`helium-*`).
- **Counts per model:** the S canary budget, the rolling 20 cap and the one-per-run cap count each model's own rows (`hydrogen_trial_opportunities.model`, nullable; a row without one is Hydrogen's). A Hydrogen opportunity does not consume Helium's budget, and the reverse.
- **Still held:** every reviewer role, worker, planner, any XL executor and xhigh as an automatic executor, even under a user's exact allow.
- **Quota:** agy quota attribution reads `gemini-helium` as the Gemini family, so the Gemini quota reserve applies to it. `office doctor` reports a stale exact-probe pass for an allowed Helium route like Hydrogen's.
- **Rollback:** point the three executor rows back at `gemini-4-hydrogen`. No Hydrogen receipt, score or role allow was removed.
- **Still to do on a signed-in install:** a Helium route dispatches only after a fresh exact probe passes for its effort (`office doctor --probe-route agy/gemini-helium@<effort>`) and while `routing.hydrogen_trials.enabled` is true.

## Stage 3: reviewer admission (2026-12-27, #1774)

Helium ran the same shadow-review lane (`research/hydrogen-shadow/`) and vision probe on `agy 1.6.4`. Results are stored in `research/hydrogen-shadow/results/<case>/helium.json` and `research/hydrogen-shadow/vision/` (outside `results/`, with local paths and conversation IDs stripped).

| Reviewer | Planted recall | Blocker agreement with Luna | False-positive rate | Escapes |
| --- | ---: | ---: | ---: | ---: |
| helium | 100% (5/5) | 67% (6/9) | 0% (0/14) | 2 |
| hydrogen | 100% (5/5) | 78% (7/9) | 0% (0/12) | 1 |

- **Planted-case wall time:** Helium took 27.5 to 38.1 s per planted case; Hydrogen took 54.6 to 69.7 s.
- **Two findings Hydrogen never raised:** `pr-1173` finding 2 (`declared_decision` refuses every call without a scope, so `--review-as` always fails) and `pr-1176` finding 1 (the seed check uses `harness_version` while routing uses `route_version`).
- **Escapes:** Helium is added to `missed_by` for the first two `pr-1173` entries (missing reviewer profile; manual `--review-as` with no allow), and not the third.
- **Pictures at `low`:** `gemini-helium-low` read 3 of 3 single images and 104 of 104 in one set in 54.6 s (`research/hydrogen-shadow/vision/`). The `vision` profile's 120-image limit is unchanged.
- **Gate:** Helium is admitted only to `code_reviewer` at `high`, `plan_reviewer` at `high`, and `visual_reviewer` at `low`, under the user's exact allow for the role and a fresh exact probe. No automatic reviewer discovery is enabled: a `route_probe` with origin other than `manual` is refused for a Helium reviewer role. `integration_reviewer`, `worker`, `planner`, every other role, `xhigh` and XL execution remain hard denies under a user's exact allow. Seed order, independence rules and review round counts do not change.
- **Limits:** one run per case, generated pictures rather than real screenshots, one more recorded escape than Hydrogen (2 vs 1), and the vendor-independent hallucination score reported in the release analysis is still higher.
- **Adapter hash:** adding `gemini-helium-high@high` to `adapters/seed/agy.yaml`'s `reviewer.routes` changes the `agy` adapter hash, so every `agy` exact probe and vision proof must be rerun after installing (`office doctor --probe-route <route>`, `office doctor --probe-vision`).
- **Way back:** the Hydrogen allows stay unchanged; switch reviewer allows back to `agy/gemini-4-hydrogen@high` / `@low` (or drop the Helium allows).
