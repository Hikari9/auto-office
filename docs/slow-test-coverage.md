# Slow-tier coverage prune (run ef55fb91, T3)

Result: 238 tests, in 198 test functions across 88 modules, were deleted from the slow tier, because `scripts/coverage_compare.py` classed every one of them `duplicate`: they execute no `src/office` line transition that the default tier does not. `tests/slow_tests.txt` lost the 237 lines of those tests that it listed. Line and branch coverage of `src/office` on default plus slow did not drop (table below). The tool and its method are in [coverage-compare.md](coverage-compare.md).

## Method

- **Attribution: per test.** Every test ran under its own coverage context (its node id), and so did every subprocess it started (`office` CLI and `office _job` processes), through coverage's `COVERAGE_PROCESS_START` and the `COVCMP_CONTEXT` variable. Each data file was combined with `coverage combine` (parallel mode). Nothing was attributed per group. Groups below only chunked the run under host load.
- **Tree.** T1+T2 tree `abac518b` (src and tests unchanged during the measurement), Python 3.14, `coverage` 7.16.2, venv created in the worktree with `uv sync --frozen --extra test --extra visual`. Branch coverage on, `ctrace` core.
- **Load.** Each chunk started only when 5-minute load was under 60 and one suite ran at a time. Workers: `-n 4` for the coverage chunks (`-n 8` for the timing runs). Wall times are therefore not a speed measurement.

### Commands

```bash
PY=.venv/bin/python
for i in 1 2 3 4 5 6 7 8; do $PY scripts/coverage_compare.py run --tier default -n 4 --group $i/8; done
for i in 1 2 3 4 5 6 7 8; do $PY scripts/coverage_compare.py run --tier slow    -n 4 --group $i/8; done
$PY scripts/coverage_compare.py report --json report.json      # verdict per slow test
# timing, no coverage
$PY -m pytest -p no:cacheprovider -n 8 --dist worksteal --all -q tests
$PY -m pytest -p no:cacheprovider -n 8 --dist worksteal --all --slow -m 'slow or e2e' -q tests
# after the prune: the same chunk loops into a second data directory, then
$PY -m coverage combine --keep ...    # all default runs, and all runs
$PY -m coverage json --ignore-errors --include='<worktree>/src/office/*'
```

`--ignore-errors` drops source files that slow tests ran from temporary copies of the package (`office-proof-*`), which are not part of this tree.

## Verdicts

The slow tier recorded 2,755 tests (2,769 are listed in `tests/slow_tests.txt`; 18 listed ids never matched a recorded node id and stay unclassified).

| Verdict | Tests | Outcome |
| --- | ---: | --- |
| unique (covers an arc the default tier misses) | 1,058 | kept |
| unmeasured | 1,356 | kept |
| duplicate | 341 | 238 deleted, 103 kept |
| listed but not recorded | 18 | kept |

Unmeasured, by reason: 1,315 `env-scrubbed-process` (they run `dispatch.write_agent_env`, whose agent process records no coverage), 34 `subprocess-without-coverage`, 5 `not-passed` (failed or skipped), 2 `foreign-source`.

The 103 duplicates kept: 31 are in `tests/contracts/` or the safety-smoke modules (never pruned). 72 are kept for these reasons, none of them a verdict:

- 15 nodes (11 functions) guard a timing budget, a latency bound or a real race that arc coverage cannot judge, such as `test_hook_hot_path_never_touches_the_ledger`, `test_concurrent_writer_never_tears_a_projection` and the visual-startup timing tests. Kept by decision.
- 3 tests stay so their module keeps one test. Deleting a whole module changes its row in `docs/test-retirement.md` and `docs/contract-suite.md`, and the second file is outside this task's scope (`tests/v31/test_issue_1100_live_role_rules.py`, `tests/v31/test_issue_1127_ack_rerun.py`, `tests/v31/test_reviewer_routes_from_current_pin.py`).
- The rest are parametrized or sibling nodes of a function whose other nodes are unique, unmeasured or a default-tier test. A function is deleted only when every node of it is a duplicate.

## Deleted per group

Groups are the seven in [validation.md](validation.md#excluded-by-default), assigned by module name. G1 Web UI performance budgets and server, G2 Plugin and CLI contract smokes, G3 Amendments, revokes and re-acceptance, G4 Landing, closeout, deploy and cleanup, G5 Convergence and review gates, G6 Dispatch, routing and route discovery, G7 Other lifecycle and CLI tests. The per-group listed counts equal the table in validation.md.

| Group | Listed before | unique | unmeasured | duplicate | Deleted | Listed after | Listed seconds deleted |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| G1 | 23 | 13 | 2 | 12 | 6 | 17 | 8.8 |
| G2 | 4 | 1 | 2 | 1 | 0 | 4 | 0 |
| G3 | 137 | 17 | 117 | 2 | 2 | 135 | 4.6 |
| G4 | 303 | 102 | 222 | 4 | 1 | 302 | 3.1 |
| G5 | 613 | 88 | 368 | 77 | 48 | 565 | 63.5 |
| G6 | 877 | 314 | 81 | 58 | 76 | 801 | 105.6 |
| G7 | 812 | 523 | 564 | 187 | 104 | 708 | 140.6 |
| Total | 2,769 | 1,058 | 1,356 | 341 | 237 | 2,532 | 326.2 |

The verdict columns count recorded tests from the coverage report, so the rows do not sum to the listed count. `Listed before` and `Listed after` count manifest lines of `tests/slow_tests.txt` at `1b0300e9^` and at HEAD, grouped by the name rule above. `Deleted` is the number of those lines removed per group (237 in total). The 238th deleted test carries a `slow` marker in source and was never listed. Listed seconds are sums of the measured seconds on those lines, so they are CPU-seconds under load. Imports, helpers and constants that only the deleted tests used were removed from the same modules (`tests/conftest.py`, `tests/v31/conftest.py`, `tests/contracts/` and the safety-smoke modules are untouched). Fixtures in those two conftest files are shared and were not examined for newly unused ones.

## Coverage of `src/office`, before and after

Statements 46,839, branches 18,980. Before is the frozen tree measured above. After is the pruned tree, re-measured with the same chunk loops. "Default" is `pytest --all`, "default+slow" adds the slow and e2e tests.

| | Lines covered | Branches covered | Line % | Branch % |
| --- | ---: | ---: | ---: | ---: |
| Default, before | 32,363 | 11,399 | 69.1 | 60.1 |
| Default, after | 32,376 | 11,406 | 69.1 | 60.1 |
| Default+slow, before | 41,722 | 15,846 | 89.1 | 83.5 |
| Default+slow, after | 41,726 | 15,849 | 89.1 | 83.5 |

After is at least before on both measures for both tiers. Each test is one sample, so run-to-run variation shows in both directions: the pruned run first came out 5 lines and 3 branches under (18 arcs in timing-dependent loops of `root_wake.py`, `web/service.py`, `supervisor.py`, `dispatch.py` and `paths.py`). All 18 were covered in the before run by five surviving tests, and none was covered only by a deleted test. Those five tests were run again (3 times, same host rules) and their arcs came back. One chunk of the after run (slow group 1) was also killed by a host pause and was run again in full, so the after data holds that rerun and the partial first attempt.

## Tier times

Wall time of the two tiers, `-n 8`, no coverage, same tree before and after for the default tier:

| Tier | Before | After |
| --- | ---: | ---: |
| Default (`pytest --all`), 7,118 tests passed | 242 s (load 51 at end) | 277 s (load 71 at end) |
| Slow and e2e (`-m 'slow or e2e'`) | 2,282 s, 2,752 passed | 2,784 s, 2,514 passed (load over 120 at end) |

The after runs happened while other suites loaded the host far more than before, so these times do not show the effect of the prune. The default tier is unchanged by it. The load-independent figure is the manifest's measured per-test time: the 237 listed tests held 327 s of the 13,221 s listed (2.5 percent). The slow tier is dominated by the 1,356 unmeasured and 1,058 unique tests, so the prune is small. A larger cut needs the env-scrubbed tests to record coverage first, which the tool cannot do today (see [coverage-compare.md](coverage-compare.md#what-it-measures)).

## Failures seen, not caused by the prune

Both tiers fail the same tests before and after, plus load-dependent ones that differ from run to run: `test_issue_704_repository_root.py::test_missing_browser_capture_names_install_and_resume_without_spending_a_review`, `tests/web/browser/test_issues.py::test_large_fixture_is_virtualized_and_scrolls_smoothly`, and in the default tier `test_test_retirement_inventory.py::test_the_inventory_lists_exactly_the_test_modules_that_exist_plus_the_retired_ones` and `test_test_retirement_record.py::test_legacy_table_and_inventory_hold_the_same_path_dispositions`. The last two fail on the T1+T2 base: `docs/test-retirement.md` has no row for `tests/v31/test_issue_1644_visual_capture_recovery.py` or `tests/v31/test_takeover_advice_1643.py`, and `docs/contract-suite.md` has no row for `tests/test_coverage_compare.py`. Fixing it needs an edit to `docs/contract-suite.md`, outside this task's scope.
