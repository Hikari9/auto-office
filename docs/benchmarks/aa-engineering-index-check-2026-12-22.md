# AA Engineering Index scale check before adding Claude 5.6 scores (2026-12-22)

The (2026-12-19) index in `catalog/benchmarks.tsv` holds the integers Artificial Analysis displayed on 2026-12-19 (`aa-engineering-index-repin-2026-12-19.md`). Before storing claude-opus-5-6 and claude-sonnet-5-6 under the same index name, this compares those pinned values with the values on the model pages fetched 2026-12-22.

## Source

Model pages `https://artificialanalysis.ai/models/<slug>`, fetched 2026-12-22 about 02:40 UTC. The values are `capabilities.engineering` in the page's embedded data, which carries more decimals than the page displays. Pages show no index version label for this score.

## Pinned against current

| model@effort | pinned 2026-12-19 | page 2026-12-22 | difference |
| --- | ---: | ---: | ---: |
| claude-opus-5-5@low | 40 | 40.17 | +0.17 |
| claude-opus-5-5@medium | 50 | 49.94 | -0.06 |
| claude-opus-5-5@high | 54 | 53.63 | -0.37 |
| claude-sonnet-5-5@medium | 34 | 34.45 | +0.45 |
| claude-sonnet-5-5@high | 42 | 42.37 | +0.37 |
| claude-haiku-5-5@medium | 29 | 28.99 | -0.01 |
| claude-haiku-5-5@high | 32 | 32.25 | +0.25 |
| claude-haiku-5-5@xhigh | 36 | 36.07 | +0.07 |
| gpt-6.2-sol@low | 40 | 39.72 | -0.28 |
| gpt-6.2-sol@medium | 51 | 51.17 | +0.17 |
| gpt-6.2-sol@high | 54 | 54.31 | +0.31 |
| gpt-6.2-sol@xhigh | 55 | 55.26 | +0.26 |
| gpt-6.1-terra@low | 30 | 30.42 | +0.42 |
| gpt-6.1-terra@medium | 38 | 37.54 | -0.46 |
| gpt-6.1-terra@high | 41 | 41.11 | +0.11 |
| gpt-6-luna@high | 24 | 24.47 | +0.47 |
| gemini-4-hydrogen@low | 32 | 31.64 | -0.36 |
| gemini-4-hydrogen@medium | 44 | 43.56 | -0.44 |
| gemini-4-hydrogen@high | 52 | 52.09 | +0.09 |
| gemini-4-hydrogen@xhigh | 55 | 55.09 | +0.09 |
| gemini-4-neon@low | 46 | 46.34 | +0.34 |
| gemini-4-neon@medium | 56 | 56.00 | +0.00 |
| gemini-4-neon@high | 61 | 61.24 | +0.24 |
| gemini-4-neon@xhigh | 63 | 63.36 | +0.36 |
| claude-fable-5-2@low | 58 | 57.82 | -0.18 |
| claude-fable-5-2@medium | 61 | 61.34 | +0.34 |
| claude-fable-5-2@high | 65 | 65.01 | +0.01 |
| claude-fable-5-2@xhigh | 66 | 66.07 | +0.07 |
| claude-fable-5-2@max | 68 | 68.43 | +0.43 |
| gemini-helium@xhigh | 59 | 59.31 | +0.31 |

30 model-efforts were compared. Every current value rounds to its pinned integer, so the scale has not moved. The floors in `catalog/executor-policy.yaml` stay as they are and the 5.6 scores are stored under `Artificial Analysis Engineering Index (2026-12-19)`.

## Claude 5.6 scores stored

| effort | claude-opus-5-6 | claude-sonnet-5-6 |
| --- | ---: | ---: |
| low | 63.67 | not stored: there is no claude low route (the page shows 50.57) |
| medium | 64.07 | 53.66 |
| high | 65.91 | 58.67 |
| xhigh | 66.93 | 61.47 |
| max | 69.32 | 63.37 |

The new rows keep two decimals. The pinned rows stay integers.

## Not stored

- **Intelligence Index v4.3.2.** The 5.6 pages label the Intelligence Index v5.0.2 and v5.1. No page shows v4.3.2, so no 5.6 score is written under that name.
- **Speed.** The pages give output speed per effort but no time to first token. Speed fields stay null so routing does not read a missing time to first token as zero.
