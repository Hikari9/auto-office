# AA Engineering Index re-pin to the 2026-12-19 snapshot

Evidence for the executor size-floor re-pin. Policy: `catalog/executor-policy.yaml` (`benchmark_index`, `floors`). Scores: `catalog/benchmarks.tsv`. Per-row sources: `catalog/provenance.yaml` (`engineering_index_2026_12_19`). Test: `tests/v31/test_ei_repin_2026_12_19.py`.

## Source pages and fetch date

Integers as Artificial Analysis displayed them on **2026-12-19** (fetched the same day; the pages carry no dated label). Comparison pages under `https://artificialanalysis.ai/models/comparisons/`:

- `gemini-helium-vs-gemini-4-hydrogen`
- `gemini-helium-vs-claude-haiku-5-5`
- `gemini-helium-vs-claude-sonnet-5-5`
- `gemini-helium-vs-gpt-6-1-terra`
- `gemini-4-hydrogen-vs-gemini-4-neon`
- `claude-opus-5-5-vs-gpt-6-2-sol`
- `claude-fable-5-2-vs-gpt-6-luna`
- `gemini-4-argon-vs-gemini-4-neon`

No raw fetch record (`aa-ei-fetch-*.jsonl` pattern) is added: the values are the displayed integers, not a scripted fetch.

## Measured table

29 model-efforts have a 2026-12-19 score. Shift is the pinned November (`2026-11`) score minus the 2026-12-19 score. `claude/` and `agy/` harness rows of Sonnet 5.5 and Opus 5.5 carry the same AA score.

| model@effort | 2026-11 pinned | 2026-12-19 | shift |
| --- | ---: | ---: | ---: |
| claude-haiku-5-5@medium | 31.84 | 29 | 2.84 |
| claude-haiku-5-5@high | 36.50 | 32 | 4.50 |
| claude-haiku-5-5@xhigh | none | 36 | n/a |
| gpt-6.1-terra@low | 35.22 | 30 | 5.22 |
| gpt-6.1-terra@medium | 42.61 | 38 | 4.61 |
| gpt-6.1-terra@high | 46.42 | 41 | 5.42 |
| claude-sonnet-5-5@medium | 37.29 | 34 | 3.29 |
| claude-sonnet-5-5@high | 46.19 | 42 | 4.19 |
| claude-opus-5-5@low | 43.22 | 40 | 3.22 |
| claude-opus-5-5@medium | 53.75 | 50 | 3.75 |
| claude-opus-5-5@high | 57.85 | 54 | 3.85 |
| gpt-6.2-sol@low | 44.41 | 40 | 4.41 |
| gpt-6.2-sol@medium | 56.21 | 51 | 5.21 |
| gpt-6.2-sol@high | 58.71 | 54 | 4.71 |
| gpt-6.2-sol@xhigh | 59.92 | 55 | 4.92 |
| gpt-6-luna@high | 27.26 | 24 | 3.26 |
| gemini-4-hydrogen@low | 36.29 | 32 | 4.29 |
| gemini-4-hydrogen@medium | 49.07 | 44 | 5.07 |
| gemini-4-hydrogen@high | 56.95 | 52 | 4.95 |
| gemini-4-hydrogen@xhigh | 60.10 | 55 | 5.10 |
| claude-fable-5-2@low | 61.57 | 58 | 3.57 |
| claude-fable-5-2@medium | 64.76 | 61 | 3.76 |
| claude-fable-5-2@high | 69.65 | 65 | 4.65 |
| claude-fable-5-2@xhigh | 70.22 | 66 | 4.22 |
| claude-fable-5-2@max | 72.64 | 68 | 4.64 |
| gemini-4-neon@low | 51.96 | 46 | 5.96 |
| gemini-4-neon@medium | 60.91 | 56 | 4.91 |
| gemini-4-neon@high | 64.91 | 61 | 3.91 |
| gemini-4-neon@xhigh | 66.84 | 63 | 3.84 |

No 2026-12-19 score is published for gemini-4-argon medium and high (AA shows "--"), gpt-6.1-sol medium, and gemini-3.8-flash low and medium (comparison pages 404). Their (2026-12-19) rows are null and nothing is copied from November.

## Rescale and denominators

- Of the 29 model-efforts with a 2026-12-19 score, **28 also have a November score**. Haiku 5.5 xhigh (36) has no November row, so it has no shift and is not in the mean. It still gets a (2026-12-19) catalog row, `claude/claude-haiku-5-5@xhigh` = 36 (no Hermes row exists for that effort), which clears S 33 on its own. Its `haiku-xhigh-s-owner-authorized-floor` exception stays in the policy with `score_evidence: missing`, but a displayed score is never waived, so it is dormant while the score is published.
- Mean shift over those 28: **4.37** (4.366). Median 4.46 (4.455). Range 2.84 (Haiku 5.5 medium) to 5.96 (Neon low).
- Counting harness rows instead, 33 rows are scored in both snapshots (mean 4.26) because Sonnet 5.5 and Opus 5.5 appear under both `claude/` and `agy/`. The rescale uses one value per model-effort.
- Reconciliation with the 29-route acceptance figure: 29 is the number of model-efforts in the table above. The mean 4.37 is measured over the 28 of them that have a November score. A 29th paired shift would need a November Haiku 5.5 xhigh row, which the catalog does not hold.

## Floors

Uniform shift of 4 points, the November floors minus 4: XS 31 to 27, S 37 to 33, M 40 to 36, L 45 to 41, XL 52 to 48. Every route that cleared a floor on November clears the shifted floor on 2026-12-19 and every route that failed still fails, checked per size over the routes scored in both snapshots. Haiku 5.5 xhigh (36) is the one December-only route in the catalog. It clears S 33 on its own score and, at exactly 36, also clears the M index floor; the shipped role policy allows it as an executor at S only and denies it at M, so no size gains a route. Other efforts AA publishes only in December (for example Sonnet 5.5 xhigh and Terra xhigh) are deliberately not added, because a score would newly qualify them. A 5-point shift would not hold: it admits Haiku 5.5 high and Hydrogen low at S, and Sol 6.2 low and Opus 5.5 low at L. `tests/v31/test_ei_repin_2026_12_19.py` asserts both.
