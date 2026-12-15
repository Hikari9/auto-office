# Coverage comparison for the slow tier

`scripts/coverage_compare.py` answers one question for each test that `pytest --all` leaves out (the `slow` and `e2e` tiers in `tests/slow_tests.txt`): does it execute anything in `src/office` that the default tier does not? A committee can then prune the tests that only repeat default-tier coverage. The tool reports evidence. It never deletes or marks a test.

## What it measures

Coverage.py records arcs (line-to-line transitions) with `branch = true`, so a test is compared on lines and branches. Arcs are slightly stricter than lines plus branches, which only ever keeps more tests. Each test gets its own coverage context, its node id. A test's footprint is what its own process ran plus what every subprocess it started ran (the `office` CLI and `office _job` processes), because the subprocesses read the context from the `COVCMP_CONTEXT` environment variable.

| Verdict | Meaning |
| --- | --- |
| `unique` | The test covers at least one arc that no passing default-tier test covers. Keep it. |
| `duplicate` | Every arc it covers is covered by the default tier. A pruning candidate. |
| `unmeasured` | No trustworthy footprint. Keep it. |

The default tier's coverage is the union of its **passing** tests, plus the arcs recorded outside any test (collection, fixtures, module import). A slow test's subprocess re-imports modules the default process already imported at collection, and that import-time code must not count as unique.

A test is `unmeasured`, never `duplicate`, when any of these hold (the reason is printed):

- `not-passed: failed|skipped`: it failed, was skipped or was an xfail, for example because coverage overhead broke a timing budget.
- `no-data`: no arc was recorded under its context, or every arc it recorded is fixture baseline that the default tier also covers (see below). A test that touches no `src/office` code lands here even though a shared autouse fixture, such as `_clean_office_identity` calling `office.discovery.clear_process_key_cache()`, records arcs inside its context.
- `too-few-tests`: its pytest process ran fewer than 3 tests that recorded arcs, so fixture arcs cannot be told from the test's own. Run a larger selection (a whole file, or a group) instead of one or two tests.
- `subprocess-without-coverage`: it started a process with an explicit environment that lacks `COVERAGE_PROCESS_START` or `COVCMP_CONTEXT`, so that process recorded nothing. The check wraps `subprocess.Popen` inside the test process only.
- `env-scrubbed-process`: it ran a statement listed in `SCRUB_SITES` (today `dispatch.write_agent_env`, which hands an agent only `OFFICE_*`, `AUTO_OFFICE_*`, `XDG_*`, `PATH` and `PYTHONPATH`). Whatever the agent then starts records no coverage, and the test process cannot see it when an `office` subprocess launched the agent. A sitecustomize directory on `PYTHONPATH` cannot capture it: `frontdoor.current_argv` resets `PYTHONPATH` to the office source, and the v31 test environment replaces it, so those tests are kept instead. `report` fails if a site's pattern matches no line, so a moved statement cannot silently re-admit these tests.
- `runs-uncovered-script`: it ran a non-Python file under the checkout's `scripts/` (a shell or node script such as `scripts/hooks/install_hooks.sh` or `scripts/office_liveness.sh`). Coverage measures Python, so the script's own logic has no footprint, and the Python it starts says nothing about it. The check wraps `subprocess.Popen` inside the test process only, so a script started by an `office` subprocess is not seen; such a test is judged on its `src/office` arcs. Ledgers recorded before this rule lack the field and must be re-recorded for it to apply.
- `foreign-source`: it ran `office` code from another checkout, whose lines do not match this tree.
- `damaged-run`: some of that run's coverage data files could not be read.

**Fixture baseline.** Setup and teardown run inside the test's context, so arcs from shared autouse fixtures look like a footprint. `report` finds them for each pytest process (the `pid` in the ledger) of a slow run: an arc that at least 80% of that process's tests record is baseline. The baseline is per process because fixtures run in the worker. It is evidence about whether a test was measured, never a reason to ignore an arc. A test whose arcs are all baseline is `no-data` (kept). Every arc is still compared with the default tier, so a baseline arc the default tier does not cover makes each test that records it `unique` (kept), and a test that also records default-covered arcs is not `duplicate` when it shares such an arc. It needs no re-measuring: the ledger and data already recorded are enough.

The report refuses to compare runs recorded on different trees (HEAD plus a digest of uncommitted changes; `--allow-mixed-revisions` overrides) and refuses data recorded without branches.

## Setup

`coverage>=7.10` is in the `test` extra and `[tool.coverage.run]` in `pyproject.toml` holds the settings (`branch`, `source`, `parallel`, `sigterm`, the `COVCMP_CONTEXT` context and the `ctrace` core: Python 3.14's default `sysmon` core cannot switch contexts per test). The tool turns that section into an absolute-path rcfile for each run and exports `COVERAGE_PROCESS_START`, which makes every Python process of the run record, through the `a1_coverage.pth` file coverage installs. Before each run it starts one probe process and stops with the fix if that process records nothing.

`tests/conftest.py` registers the recorder (`PytestRecorder`) only when `COVCMP_LEDGER` is set, which only the tool does. In any other run the hook is not registered.

## Commands

Run everything from the checkout, with its venv's Python. Each `run` writes one directory under `--data-dir` (default `.scratch/coverage-compare`) holding its coverage database, ledger and `meta.json`.

```bash
PY=.venv/bin/python

# Whole tiers (slow under coverage: expect several times the normal time)
$PY scripts/coverage_compare.py run --tier default
$PY scripts/coverage_compare.py run --tier slow
$PY scripts/coverage_compare.py report --json .scratch/coverage-compare/report.json

# A subset: paths and -k, as for pytest. Extra pytest arguments go after --
$PY scripts/coverage_compare.py run --tier slow tests/v31/test_dispatch_override.py
$PY scripts/coverage_compare.py run --tier slow -k "relaunch" tests/v31 -- -x

# Group mode: chunk a tier under host load. Groups are whole test files, balanced by size, the same every time.
$PY scripts/coverage_compare.py groups 8 tests            # print what each of the 8 groups holds
for i in 1 2 3 4 5 6 7 8; do $PY scripts/coverage_compare.py run --tier default --group $i/8; done
for i in 1 2 3 4 5 6 7 8; do $PY scripts/coverage_compare.py run --tier slow --group $i/8; done
```

`-n` sets the pytest-xdist worker count (default 2, as for ad-hoc runs; `-n 0` runs in one process). Chunks can run on different days: `report` combines every run under the data directory. A rerun of a chunk adds a run. A test that failed in any recorded run stays `unmeasured`, so delete a stale run directory after fixing the test.

`run` exits 0 when pytest exits 0 or 1, because failing tests are recorded as `unmeasured`. Any other pytest exit code (interrupted, internal or usage error) is returned and the run is marked `incomplete`.

`report` prints the counts and, with `--show unique,duplicate,unmeasured`, the node ids with their reason or a sample of the arcs the default tier misses. `--json FILE` writes every verdict. `report` also notes slow-tier tests it never saw, so a committee can tell `duplicate` from `not run`.

## Limits

- Coverage lost to a process that is killed without a chance to write its data (SIGKILL) or that runs after the `run` finished is not detected and can make a test look smaller than it is.
- A test whose coverage overhead breaks a wall-clock budget fails and is `unmeasured`.
- The fixture baseline is inferred from the tests that ran, not measured: a process of fewer than 3 recording tests is `too-few-tests`, and a test whose only non-baseline arcs are real footprint that 80% of its process shares can read as `no-data` (kept).
- The tool is exercised on macOS and Linux only.
