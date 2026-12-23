# Validation

## Ordinary pull requests

The run-level gate for an ordinary PR is `scripts/validate.sh --pr` plus an APPROVED convergence review. The full suite is not that gate (#892). Run `scripts/validate.sh --pr`. The gate runs the static ecosystem check, the tests in `tests/contracts/`, the named safety-smoke set, and tests selected for changed files. Selected tests run with `--all --slow`, so their `integration`, `legacy`, `slow` and `e2e` cases remain enabled. The selector uses the merge base with `origin/main`, prints its selected modules and reasons, and fails closed when the base or changed-file coverage is missing.

The contract directory must exist and contain at least one `test_*.py` module. A missing or empty directory blocks scoped validation. Safety-smoke tests are declared in `scripts/select_pr_tests.py`; they supplement contract and affected-domain coverage rather than replace either.

Scoped validation is a change-relevant check, not a full-suite pass. The pre-push hook runs the same gate on every push. The gate writes scoped and full-suite receipts separately; no landing check reads them. Landing attestation binds the committed validation script, selector, safety-smoke and integrity tests, and pre-push hook by digest. Changing one requires reviewing the attestation and updating the digest set together.

## Full validation

Run `scripts/validate.sh --full` for release validation, test infrastructure changes, deleted or renamed tests, or when a task explicitly requires the full regression suite. Releases use `scripts/validate.sh --full` without `VALIDATE_SLOW=1`: each PR already ran its gate, which covers the slow and e2e tests that the change selects. The full command runs the tests under `tests/` with `--all`, which leaves out the `slow` and `e2e` tests (see [Excluded by default](#excluded-by-default)); `VALIDATE_SLOW=1 scripts/validate.sh --full` runs those too. It records a full-suite result only when the checked tree remains unchanged. The landing attestation (`verification_coverage.py`) credits a `pytest --all` run as the complete selection and does not distinguish whether `--slow` was also given.

Office runs the full suite under `verification.full_suite_timeout_seconds` (default 7200) or `check_timeout_seconds`, whichever is larger. The full suite is exactly `scripts/validate.sh` or `./scripts/validate.sh`, alone or with `--full`. Shell launchers (`bash`, `sh`), `env`, chains, and redirections are not recognized, so they keep `check_timeout_seconds` (default 1800), as does a `--pr` check. A timed-out check names the limit it hit and the setting to raise. Office does not re-run it automatically: a timeout under host load blocks the task until `office resume`. A full-suite check holds a host-wide check slot (`check_concurrency`) for up to `full_suite_timeout_seconds`, so a hung full suite can hold a slot for two hours by default.

`verification.job_timeout_seconds` is unused. No job-level timeout is enforced, so the full-suite check limit is not bounded by it.

Workers: `VALIDATE_WORKERS` accepts 1 to 8. `--pr` defaults to 2 and `--full` defaults to 8, run with `--dist worksteal` so the few long tests do not strand a worker at the end. 8 workers assume a host with spare cores and no second suite running: on a busy host, lower the count, because contention shows up as timing flakes in the lifecycle tests' subprocesses. Set it in the shell that runs the script. As an Office check command an `env`-style prefix is not recognized as the full suite (see above), so export it in the environment instead. The same goes for `VALIDATE_SLOW=1`.

`VALIDATE_BUILD=1 scripts/validate.sh --full` also builds the wheel and checks packaged resources. A scoped receipt never satisfies a full-suite requirement.

## Both storage backends

runs.db is SQLite by default and can be on Postgres (`office db`). The suite runs on each, one after the other: two full suites at once on one machine make timing tests fail.

```bash
uv run --no-project --with-editable '.[test]' python -m pytest -n 8 --dist worksteal --all -q tests
OFFICE_REQUIRE_POSTGRES=1 uv run --no-project --with-editable '.[test]' python -m pytest -n 8 --dist worksteal --all -q --backend postgres tests
```

`--backend postgres` starts a throwaway cluster from the installed server binaries and gives every runs.db under the session's temp directory its own database. `OFFICE_REQUIRE_POSTGRES=1` fails the run instead of skipping when there is no server to start. `tests/postgres/` and `tests/storage/` name their engine themselves and run the same either way.

Results on 2026-12-23 at commit `bac8d1ae`, on an 18-core Mac that was also running other work (load average 26 to 36):

| Backend | Passed | Failed | Skipped | Expected failures | Wall time |
| --- | --- | --- | --- | --- | --- |
| SQLite | 8399 | 0 | 177 | 3 | 6 min 24 s |
| Postgres | 8266 | 0 | 177 | 136 | 12 min 3 s |

At that commit the load test's three rounds ran inside both runs. They now run apart ([The load test](#the-load-test)), so both commands report them as skipped.

These two commands leave out the `slow` and `e2e` tiers. Run both backends with `--slow` as well after a change to storage: that is where amending a run was found to fail on Postgres.

`tests/postgres_excluded.txt` lists every test the Postgres run leaves out, with its reason. A listed test still runs, as a strict expected failure, so one that starts passing fails the run. A skip that is not listed fails the run too. A reason that starts with `host:` is a condition of the machine (Windows, the visual extra, a live harness): such a test is skipped on either backend and runs as usual where it can. A reason that starts with `opt-in:` is a test that a pytest option turns on, so it runs as usual when the option is given.

`OFFICE_PG_SERIALIZABLE=1` with `--backend postgres` runs the Postgres suite in SERIALIZABLE transactions, to show that the advisory locks already serialize everything that has to be. A serialization failure there points at two transactions that did not share a lock, though Postgres can also report one between runs that write at the same moment: see [storage-locking.md](storage-locking.md#postgres).

### The load test

One test in `tests/postgres/test_load.py` drives 12 runs through plan approval and dispatch with machine-wide transactions running until the last run has ended, three times, and fails when a wait caused by another run or by a machine-wide transaction passes 1 s. It uses the fake harnesses, so it calls no model.

It times lock waits, and tests running beside it add to them, so it runs only with `--load-test` and on its own. **`scripts/validate.sh` does not run it**, in any mode, and neither do the two commands above. They report it as skipped. Run it with:

```bash
OFFICE_REQUIRE_POSTGRES=1 uv run --no-project --with-editable '.[test]' python -m pytest -n 0 --all --load-test -q tests/postgres/test_load.py
```

The other tests in that file stay in the normal suite. On 2026-12-23 at commit `b1b2e07d` the command reported 5 passed in 59 s (load average 15 to 17).

When a round breaks a limit, the failure shows the longest wait, each transaction that held a conflicting lock (when it asked, held and released, its rules, and whether it was machine-wide), any queued machine-wide request, the statements over 0.2 s near it and the host load.

`scripts/storage_bench.py` is the same load as a measurement; the numbers are in [storage-locking.md](storage-locking.md#lock-waits-under-load).

## Excluded by default

`--all` runs unit, `integration` and `legacy` tests. It leaves out two more markers, which `--slow` (or `VALIDATE_SLOW=1 scripts/validate.sh --full`) brings back:

- `slow`: long or wall-clock-sensitive tests. The perf budgets in `tests/web/test_perf.py` and the frame budget in `tests/web/browser/test_issues.py` carry this marker in source, because they fail under host load.
- `e2e`: tests that drive a full lifecycle (start through dispatch, review or land) through the CLI.

Every other member of the tail is listed in `tests/slow_tests.txt` (one line per test: marker, measured seconds, node id), which `tests/conftest.py` applies at collection. A listed test is any test that took at least 0.7 s (setup, call and teardown) in one `pytest tests/ -n 8 --dist worksteal --all` run on the T1 and T2 tree: 2,779 of 9,836 timed tests, holding 13,307 of the 13,972 s of test time. After the prune in [slow-test-coverage.md](slow-test-coverage.md), the file lists 2,540 tests (2,248 `slow`, 292 `e2e`), holding 12,904 s. `scripts/slow_test_manifest.py` rewrites the file from a junit XML (`--check` reports a stale file) and picks `e2e` over `slow` when the test's source both starts a run and takes it to dispatch, rerun, review, submit or land. That rule reads source text, so it is a heuristic: a wrong label moves a test between the two excluded markers and never back into the default run. Time differs between hosts and loads, so a test near the 0.7 s edge can move; regenerate the file after a large change to the suite.

| Group | Tests | Of which e2e | Measured time |
| --- | --- | --- | --- |
| Web UI performance budgets and server | 17 | 2 | 44 s |
| Plugin and CLI contract smokes | 4 | 0 | 10 s |
| Amendments, revokes and re-acceptance | 135 | 16 | 1,151 s |
| Landing, closeout, deploy and cleanup | 302 | 36 | 3,522 s |
| Convergence and review gates | 565 | 54 | 3,595 s |
| Dispatch, routing and route discovery | 801 | 58 | 2,271 s |
| Other lifecycle and CLI tests | 716 | 126 | 2,310 s |
| Total | 2,540 | 292 | 12,904 s |

The per-group rows of [slow-test-coverage.md](slow-test-coverage.md#deleted-per-group) use a narrower name pattern than the groups above, so the two tables are not comparable row by row.

The groups are assigned by first match in table order: directory `tests/web/`, then directory `tests/contracts/`, then keywords matched case-insensitively against the file name amend, revoke, reaccept or restack; land, closeout, deploy, cleanup, worktree, squash, prune, close_external, task_prs, already_merged, pr_title or _gc; convergence, review, gate, lane, finding, round_cap, verification, preflight, self_review, checks, integrated or reroute; dispatch, rout, harness, executor, launch, herdr, pane, catalog, adapter, agy, kilo, pi_, opencode, codex, quota, probe, wake, wait, job, scheduler, supervisor, orphan, headless, hc_, registration, model, agent or worker; the rest are other lifecycle tests. For example `tests/v31/test_convergence_contract.py` and `test_issue_1554_lane_stall.py` fall under review gates, and `test_land_recovery.py` and `test_issue_1393_worktree_lifecycle.py` under landing and cleanup. Measured time is the sum of per-test times in the 8-worker run, so it is CPU-seconds under load and not wall time: the whole run took 1,788 s. Three more tests carry the `slow` marker in source and are not in the file, so only their marker excludes them: `tests/web/browser/test_issues.py::test_large_fixture_is_virtualized_and_scrolls_smoothly` and two in `tests/web/test_perf.py` (`test_host_share_scales_time_and_still_fails_a_slowdown`, `test_sampler_exits_when_its_parent_is_gone`).

`--pr` always passes `--slow`, so the contract suite, the safety-smoke set and the affected tests run in full, including the excluded ones that belong to them. The safety-smoke modules `tests/v31/test_verification_coverage.py` and `tests/test_pr_test_selection.py` hold 32 of the listed tests (the gate-execution and blob-rejection cases), so a bare `pytest --all` on those two files skips them.

The prune of duplicate slow-tier tests, and the coverage comparison that classed them, are described in [slow-test-coverage.md](slow-test-coverage.md) and [coverage-compare.md](coverage-compare.md).

## Visual review diagnostics (#942)

`office doctor` always tries to launch headless Chromium. Visual review is enabled when some gear preset in the effective config sets `funded_browser_verification`. When it is enabled and the launch fails, doctor counts one problem and exits 1. An unreadable or malformed config counts as enabled, so the failure is not hidden, and the line says the config is unreadable. The message names the fix: the `<python> -m playwright install chromium-headless-shell` command (with `--with-deps` on Linux), or, when `OFFICE_CHROME` or the default Google Chrome path is the binary being launched, the path to check. When visual review is not enabled, the same failure is reported and is not a failure. A missing optional `playwright` package is reported and never counts.

At closeout, each task whose visual review is required (planner-declared `visual:` block, or acceptance that reads as user-visible) is checked against its latest visual gate. A task is disclosed by ID when the review never ran (no covering gate) or finished without comparable evidence (`evidence_status` other than `COMPARABLE` or `NOT_APPLICABLE`, or a gate that is not `done`). A convergence lane gate covers the tasks frozen in its membership. A lane gate that predates recorded membership covers no task. While one exists, a required task is reported as unverifiable unless its latest covering gate is newer than that gate. DOM-only tests do not count as visual review. Disclosures appear as lines in the close report, in the final `office close done` line, and in the structured result as `visual_review_disclosures`.

## Full-suite measurement

On 2026-11-22 (#1302), `scripts/validate.sh --full` ran once per tree on the same machine with `-n 2` and no other full suite running. Collected counts come from `pytest --collect-only -q --all`.

| Tree | Collected | Passed | Failed | Skipped | Wall time |
| --- | --- | --- | --- | --- | --- |
| base `origin/main` (`4b614c73`) | 8,639 | 8,482 | 2 | 155 | 2381 s |
| #1302 T1 (`e38994da`) | 8,637 | 8,479 | 3 | 155 | 2083 s |

All three failures also fail on the untouched base when run alone. The base run is short one failure because one of them is intermittent there. The three tests are `test_declared_route_426.py::test_the_same_overkill_route_stays_skipped_for_an_undeclared_task`, `test_wait.py::test_a_working_agent_is_not_a_stall` and `test_wait.py::test_a_weekly_warning_pane_is_not_a_usage_limit_stall`. Each tree was timed once, so treat the wall-time difference as approximate.

The earlier default-tier measurement (2026-10-29, `pytest -n 2`: 3,840 collected, 321 s on `986e9d8d`) is historical and is superseded by this one.

## Full-run measurement without the slow tier

On 2026-12-14, `scripts/validate.sh --full` ran once on the integrated T1, T2 and T3 tree after the repairs below (the default `-n 8 --dist worksteal --all`) on a Mac with 18 cores (`osmanthus`): the 1-minute load average was 12.1 when it started and 16.1 when it ended, under the 30 ceiling. It exited 0 and printed `Validation passed`.

| Collected | Selected by `--all` | Passed | Failed | Skipped | Wall time |
| --- | --- | --- | --- | --- | --- |
| 9,851 | 7,069 | 6,889 | 0 | 177 | 106 s (pytest 102.8 s) |

The run also reported 3 xfailed and 130 subtests passed. The same tree with `--all --slow` selects all 9,851. An earlier full run on the same tree failed two tests, and this change caused both: `test_routing_floor_audit.py::test_every_cited_function_and_proving_test_exists` (T1 deleted `tests/v31/test_reviewer_pin.py`, which P20 in `docs/routing-floor-audit.md` cited) and `test_test_retirement_inventory.py::test_the_inventory_lists_exactly_the_test_modules_that_exist_plus_the_retired_ones` (T2's new `tests/v31/test_hot_path_caches.py` had no row in `docs/test-retirement.md`). The repairs re-pointed P20 to `tests/v31/test_quota_reserve_by_role.py::test_a_user_quoted_executor_route_at_13_percent_is_refused_at_the_executor_reserve` and added the keep row to `docs/test-retirement.md` and `docs/contract-suite.md`. The deleted test also covered the reviewer wrapper `gates._reserve_blocked_pin`, and no live test covers that wrapper now. The first full run with the threshold at 1.0 s took 188 s, so 0.7 s is the value that leaves a margin under 180 s. A one-off `pytest tests/ -n 8 --dist worksteal --all` before the exclusion took 1,788 s on the same host (9,650 passed, 4 failed, 179 skipped); two of those four failures were the digest pins this change updates.
