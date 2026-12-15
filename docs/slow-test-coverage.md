# Slow-tier coverage prune (run ef55fb91, T3)

Result: 230 tests, in 190 test functions across 84 modules, were deleted from the slow tier, because `scripts/coverage_compare.py` classed every one of them `duplicate`: they execute no `src/office` line transition that the default tier does not. `tests/slow_tests.txt` lost the 229 lines of those tests that it listed.

The first prune deleted 238 tests. The tool of that time had a no-data rule that did not work in this repo (a shared autouse fixture recorded an arc in every test), so seven tests that touch no `src/office` code were read as duplicates, and one more test that runs `scripts/office_liveness.sh` was deleted although coverage cannot see that script. A fix round re-ran the report with the repaired tool (`01744e20`) over the same recorded data, with no new measurement, and restored those 8 tests with their manifest lines (see [Fix round: restored tests](#fix-round-restored-tests)). Line and branch coverage of `src/office` on default plus slow did not drop (table below). The tool and its method are in [coverage-compare.md](coverage-compare.md).

## Method

- **Attribution: per test.** Every test ran under its own coverage context (its node id), and so did every subprocess it started (`office` CLI and `office _job` processes), through coverage's `COVERAGE_PROCESS_START` and the `COVCMP_CONTEXT` variable. Each data file was combined with `coverage combine` (parallel mode). Nothing was attributed per group. Groups below only chunked the run under host load.
- **Tree.** T1+T2 tree `abac518b` (src and tests unchanged during the measurement; the fix round recomputed the report from that recorded data), Python 3.14, `coverage` 7.16.2, venv created in the worktree with `uv sync --frozen --extra test --extra visual`. Branch coverage on, `ctrace` core.
- **Load.** Each chunk started only when 5-minute load was under 60 and one suite ran at a time. Workers: `-n 4` for the coverage chunks (`-n 8` for the timing runs). Wall times are therefore not a speed measurement.

### Commands

```bash
PY=.venv/bin/python
for i in 1 2 3 4 5 6 7 8; do $PY scripts/coverage_compare.py run --tier default -n 4 --group $i/8; done
for i in 1 2 3 4 5 6 7 8; do $PY scripts/coverage_compare.py run --tier slow    -n 4 --group $i/8; done
$PY scripts/coverage_compare.py report --json report.json      # verdict per slow test (re-run with the fixed tool in the fix round)
# timing, no coverage
$PY -m pytest -p no:cacheprovider -n 8 --dist worksteal --all -q tests
$PY -m pytest -p no:cacheprovider -n 8 --dist worksteal --all --slow -m 'slow or e2e' -q tests
# after the prune: the same chunk loops into a second data directory, then
$PY -m coverage combine --keep ...    # all default runs, and all runs
$PY -m coverage json --ignore-errors --include='<worktree>/src/office/*'
```

`--ignore-errors` drops source files that slow tests ran from temporary copies of the package (`office-proof-*`), which are not part of this tree.

## Verdicts

The slow tier recorded 2,755 tests (2,769 are listed in `tests/slow_tests.txt`; 18 listed ids never matched a recorded node id and stay unclassified). Verdicts come from the fixed tool on the before-prune data.

| Verdict | Tests | Outcome |
| --- | ---: | --- |
| unique (covers an arc the default tier misses) | 1,058 | kept |
| unmeasured | 1,381 | kept |
| duplicate | 316 | 230 deleted, 86 kept |
| listed but not recorded | 18 | kept |

Unmeasured, by reason: 1,315 `env-scrubbed-process` (they run `dispatch.write_agent_env`, whose agent process records no coverage), 34 `subprocess-without-coverage`, 25 `no-data` (no arc beyond the fixture baseline; the old tool counted none), 5 `not-passed` (failed or skipped), 2 `foreign-source`. No test carries `runs-uncovered-script`: the ledgers were recorded before the tool wrote the `script_spawns` field, so that reason cannot appear (see the next section).

The 86 duplicates kept: 16 are in `tests/contracts/` or the safety-smoke modules (never pruned). 70 are kept for these reasons, none of them a verdict:

- 13 nodes (9 functions) guard a timing budget, a latency bound or a real race that arc coverage cannot judge, such as `test_hook_hot_path_never_touches_the_ledger`, `test_concurrent_writer_never_tears_a_projection` and the visual-startup timing tests. Kept by decision.
- 3 tests stay so their module keeps one test. Deleting a whole module changes its row in `docs/test-retirement.md` and `docs/contract-suite.md`, and the second file is outside this task's scope (`tests/v31/test_issue_1100_live_role_rules.py`, `tests/v31/test_issue_1127_ack_rerun.py`, `tests/v31/test_reviewer_routes_from_current_pin.py`).
- The other 54 are parametrized or sibling nodes of a function whose other nodes are unique, unmeasured or a default-tier test, plus `OfficeLivenessTestCase::test_with_identity_flags_emits_durable_process_exit_event` (restored, see below). A function is deleted only when every node of it is a duplicate.

## Fix round: restored tests

Eight tests of the first prune are back, with their `tests/slow_tests.txt` lines (the manifest differs from the pre-prune one only by the 229 lines of tests still deleted), and the `jsonschema` import in `tests/test_hooks.py` that `test_install_and_uninstall_hooks` needs, which also puts `_assert_stop_hook_uses_executable_node` back in use. Each of the four modules differs from the pre-prune tree only by these tests, so the files are restored whole.

| Reason | Tests |
| --- | --- |
| `no-data`: the report keeps them (their only arcs are the shared fixture baseline) | `tests/test_hooks.py::TestHooks::test_install_and_uninstall_hooks`, `::test_pre_compact_and_advisor`; `tests/test_monitor.py::ClosePanesHookTestCase::test_agy_false_done_fixture_hook_preserves_the_pane`, `::test_closes_with_trusted_monitor_bridge_event`; `tests/v31/test_hook_ledger.py::test_accepted_with_snapshot_closes_and_records`, `::test_accepted_without_snapshot_stays`; `tests/test_issue_927_onboarding_wording.py::test_probe_reports_empty_or_malformed_metadata_as_unclear` |
| runs a non-Python file under `scripts/` (the report cannot say: no `script_spawns` in the old ledgers) | `tests/test_monitor.py::OfficeLivenessTestCase::test_with_identity_flags_emits_durable_process_exit_event` (`scripts/office_liveness.sh`, the `--session-id` and `--family-id` path) |

The restored tests cover what no remaining test runs: `scripts/hooks/install_hooks.sh`, `pre_compact.sh`, `compact_advisor.sh`, the `office_liveness.sh` identity flags and the `close_finished_panes.mjs` close path of the monitor bridge and the ledger.

**Search for script runners.** Only 9 non-Python files live under `scripts/` (`hooks/close_finished_panes.mjs`, `hooks/close_panes.sh`, `hooks/compact_advisor.sh`, `hooks/install_hooks.sh`, `hooks/pre_compact.sh`, `hooks/session_end.sh`, `office_liveness.sh`, `validate.sh`, `verify.sh`). Each of the 238 first-prune deletions was read from the pre-prune source, with its class set-up, the same-module helpers and constants it reaches, for those names, `node`, `bash`, `.sh`, `.mjs` and `scripts`. The two shared conftest files name none of them, and `src/office` never starts them, so no test reaches them through an `office` subprocess. Four more tests matched only on the word `hooks` or `Bash` (git `core.hooksPath`, `office install` settings JSON, permission rules). They run Python only and stay deleted. The 230 deletions that remain therefore run no script file and no code the report called unmeasured. The search is by source text, so a script reached by a path it does not see would be missed.

The 8 restored tests were run once, targeted: `pytest -n 2 --all --slow` on their node ids, 8 passed.

## Deleted per group

Groups are the seven in [validation.md](validation.md#excluded-by-default), assigned by module name. G1 Web UI performance budgets and server, G2 Plugin and CLI contract smokes, G3 Amendments, revokes and re-acceptance, G4 Landing, closeout, deploy and cleanup, G5 Convergence and review gates, G6 Dispatch, routing and route discovery, G7 Other lifecycle and CLI tests. The group names match the validation.md table, but the assignment script uses its own name patterns, so its rows are not comparable row by row with that table.

| Group | Recorded | unique | unmeasured | duplicate | Deleted | Kept | Manifest seconds deleted |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| G1 | 27 | 13 | 4 | 10 | 7 | 20 | 9 |
| G2 | 4 | 1 | 3 | 0 | 0 | 4 | 0 |
| G3 | 136 | 17 | 117 | 2 | 2 | 134 | 5 |
| G4 | 328 | 102 | 222 | 4 | 1 | 327 | 3 |
| G5 | 533 | 88 | 368 | 77 | 41 | 492 | 53 |
| G6 | 453 | 314 | 81 | 58 | 53 | 400 | 77 |
| G7 | 1,274 | 523 | 586 | 165 | 126 | 1,148 | 171 |
| Total | 2,755 | 1,058 | 1,381 | 316 | 230 | 2,525 | 318 |

Every column counts recorded slow-tier tests (2,755), so the rows sum. One rule assigns the group, by module path: G1 for `tests/web/`, G2 for `tests/contracts/`, otherwise the first of G3 to G6 whose name pattern matches the file name, else G7. The 18 listed ids that were never recorded belong to no row. Seconds come from the manifest lines of the deleted tests and are rounded per row (the rows add to 318, the exact sum is 317). 229 of the 230 deleted tests were listed. The other one carries a `slow` marker in source. Imports, helpers and constants that only the deleted tests used were removed from the same modules (`tests/conftest.py`, `tests/v31/conftest.py`, `tests/contracts/` and the safety-smoke modules are untouched). Fixtures in those two conftest files are shared and were not examined for newly unused ones.

## Coverage of `src/office`, before and after

Statements 46,839, branches 18,980. Before is the frozen tree measured above. After is the pruned tree of the first prune (230 plus the 8 tests since restored deleted), re-measured with the same chunk loops. "Default" is `pytest --all`, "default+slow" adds the slow and e2e tests. The last column says which numbers were measured and which were derived.

| | Lines covered | Branches covered | Line % | Branch % | Source |
| --- | ---: | ---: | ---: | ---: | --- |
| Default, before | 32,363 | 11,399 | 69.1 | 60.1 | measured |
| Default, after | 32,376 | 11,406 | 69.1 | 60.1 | measured on the pruned tree; the final tree runs the same default tier, because the 8 restored tests are slow-tier tests |
| Default+slow, before | 41,722 | 15,846 | 89.1 | 83.5 | measured |
| Default+slow, after the first prune | 41,726 | 15,849 | 89.1 | 83.5 | measured on the pruned tree (before the 8 tests came back) |
| Default+slow, final tree | at least 41,726 | at least 15,849 | at least 89.1 | at least 83.5 | derived, not re-measured: a union of arcs cannot shrink when tests are added back |

After is at least before on both measures for both tiers, on the measured pruned tree and so on the final tree. Each test is one sample, so run-to-run variation shows in both directions: the pruned run first came out 5 lines and 3 branches under (18 arcs in timing-dependent loops of `root_wake.py`, `web/service.py`, `supervisor.py`, `dispatch.py` and `paths.py`). All 18 were covered in the before run by five surviving tests, and none was covered only by a deleted test. Those five tests were run again (3 times, same host rules) and their arcs came back. One chunk of the after run (slow group 1) was also killed by a host pause and was run again in full, so the after data holds that rerun and the partial first attempt.

## Tier times

Wall time of the two tiers, `-n 8`, no coverage, same tree before and after for the default tier:

| Tier | Before | After |
| --- | ---: | ---: |
| Default (`pytest --all`), 7,118 tests passed | 242 s (load 51 at end) | 277 s (load 71 at end) |
| Slow and e2e (`-m 'slow or e2e'`) | 2,282 s, 2,752 passed | 2,784 s, 2,514 passed (load over 120 at end) |

Both columns were timed before the fix round. The final tree has 8 more slow tests (9 s of manifest time) that were not timed again.

The after runs happened while other suites loaded the host far more than before, so these times do not show the effect of the prune. The default tier is unchanged by it. The load-independent figure is the manifest's measured per-test time: the 229 listed tests deleted held 317 s of the 13,221 s listed (2.4 percent). The slow tier is dominated by the 1,381 unmeasured and 1,058 unique tests, so the prune is small. A larger cut needs the env-scrubbed tests to record coverage first, which the tool cannot do today (see [coverage-compare.md](coverage-compare.md#what-it-measures)).

## Failures seen, not caused by the prune

Both tiers fail the same tests before and after, plus load-dependent ones that differ from run to run: `test_issue_704_repository_root.py::test_missing_browser_capture_names_install_and_resume_without_spending_a_review`, `tests/web/browser/test_issues.py::test_large_fixture_is_virtualized_and_scrolls_smoothly`, and in the default tier `test_test_retirement_inventory.py::test_the_inventory_lists_exactly_the_test_modules_that_exist_plus_the_retired_ones` and `test_test_retirement_record.py::test_legacy_table_and_inventory_hold_the_same_path_dispositions`. The last two failed on the T1+T2 base: `docs/test-retirement.md` had no row for `tests/v31/test_issue_1644_visual_capture_recovery.py` or `tests/v31/test_takeover_advice_1643.py`, and `docs/contract-suite.md` had no row for `tests/test_coverage_compare.py`. Task T4 added those three rows, so both tests pass on the final tree.
