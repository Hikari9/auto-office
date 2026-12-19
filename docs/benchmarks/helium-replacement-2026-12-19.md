# Gemini Helium replacement qualification

**Status:** Stage 1, explicit probes only. Hydrogen remains the active conditional lane. No cutover, inherited receipts, new role grants, quota assumptions, or benchmark floor changes.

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
