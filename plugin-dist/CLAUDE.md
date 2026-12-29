# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Auto Office is an agent engineering lifecycle (intent → plan → routed execution → independent review → verification → landing) behind one `office` CLI. Distribution `auto-office`, Python package `office` in `src/office/`, entry point `office.cli:main`. The release version lives only in `src/office/_version.py`; `pyproject.toml` reads it dynamically. See `AGENTS.md` for the bump rule.

## Commands

```bash
uv tool install --force --editable '.[visual]'     # puts `office` on PATH from this checkout
scripts/validate.sh --pr                           # contract suite + named safety smoke + changed-file tests
scripts/validate.sh                                # full regression without slow/e2e, about 2.5 minutes at 8 workers; VALIDATE_SLOW=1 adds them

.venv/bin/python -m pytest -n 2                    # default: in-process unit smoke tier
.venv/bin/python -m pytest -n 2 --all              # unit + integration + legacy (slow and e2e stay out)
.venv/bin/python -m pytest -n 2 --all --slow       # everything, including slow and e2e
.venv/bin/python -m pytest -n 2 -m integration     # or -m legacy / -m slow / -m e2e
.venv/bin/python -m pytest tests/test_route_policy.py -k some_name   # single test

python3 scripts/check_ecosystem.py                 # static ecosystem/contract check
scripts/validate.sh --pr                           # local pre-push gate for each PR
scripts/validate.sh --full                         # full regression; required for releases and test infrastructure changes
VALIDATE_BUILD=1 scripts/validate.sh               # also builds the wheel and checks bundled resources
git config core.hooksPath .githooks                # enable the pre-push gate
```

- Cap pytest workers at 2 (`-n 2`) for ad-hoc runs; `--pr` does the same. `scripts/validate.sh --full` defaults to 8 workers (`VALIDATE_WORKERS` 1 to 8) with `--dist worksteal`.
- There is no remote CI. Pre-push invokes `scripts/validate.sh --pr` and records scoped trees in `office-pr-validated`; explicit full validation records `office-validated`. A scoped receipt **never** attests the full suite.
- For PR changes, set the plan's **run-level** `## Requirements` `checks: scripts/validate.sh --pr`. The gate runs `tests/contracts/`, the named safety-smoke set and changed-file affected tests with `--all` (including selected `integration`, `legacy`, `slow` and `e2e` cases, because it adds `--slow`). It reports scoped coverage, never a full-suite pass. `office land` accepts recorded, integrity-checked scoped results, explicitly labeled **scoped** instead of **full**. Reviewers evaluate omitted cross-module risk; scoped checks do not prove every regression absent. A missing or empty contract directory, missing base or no changed files fails closed.
- Test infrastructure changes, deleted or renamed tests, and release work require `scripts/validate.sh --full`. Scoped landing proof pins the validation script, selector, safety-smoke, integrity and contract tests, and pre-push hook in `verification_coverage.py`; review and update the digest set together whenever one of those artifacts changes.
- See `docs/validation.md` for the PR gate's scope and evidence rules.
- Markers (`pyproject.toml`): `integration`, `legacy`, `slow`, `e2e` are deselected by default; `--all` brings back `integration` and `legacy`, `--slow` brings back `slow` and `e2e`. `tests/slow_tests.txt` lists the measured long tail, applied at collection; regenerate it with `scripts/slow_test_manifest.py` (`docs/validation.md`). `approved` starts from an approved-plan snapshot. `review_contract(name)` pins the run's review contract (v3.1 suites test pinned pre-#337 runs).
- Tests use isolated homes and scripted fake harness binaries. Never call a real model from a test.
- Property tests use Hypothesis (`from hypothesis import given`). Use one where an invariant over generated inputs says more than a table of examples, not to convert ordinary example tests. `tests/conftest.py` loads a deterministic profile (`derandomize`, no example database); `HYPOTHESIS_PROFILE=explore` randomises and widens a one-off hunt. Keep a shrunk counterexample as an `@example(...)`. Keep a named example where the example itself is the contract or the historical regression.
- Mutation testing (mutmut) audits the core-logic tests by hand and is not part of the gate: `docs/mutation-testing.md`. Install with `.[mutation]`.
- To dogfood a change: `office update --no-pull` reinstalls the checkout `office` was installed from, whatever the current directory (an atomic swap with uv, except on Windows), then runs `office install` and `office doctor`. For another checkout, a raw `uv tool install --force --reinstall --no-cache "auto-office[visual] @ <checkout>"` then `office install` works, but leaves `office` missing while uv rebuilds.

## Architecture

The module map is in `docs/v31-implementation.md` §1. The big-picture rules:

- **The database is the only lifecycle authority, and one engine serves it at a time.** `runs.db` (SQLite, WAL) is the default. `office db move` can switch to a local Postgres database, and `storage.json` names the active engine (`docs/storage.md`, `docs/adr/0002-two-storage-backends-one-authority.md`). Every semantic transition runs inside `db.transaction`: `BEGIN IMMEDIATE` on SQLite, and the machine, run and cross-run rule locks on Postgres (`docs/storage-locking.md`). Files under a run directory (`view.json`, evidence) are generated views; editing them changes nothing. `.office/active/` and `.office/sessions/` are stat-only indexes for the hook fast path.
- **Outbox, no daemon.** A transition needing outside work (launch agent, run checks, review, capture, integrate) inserts an `outbox` row in the same transaction. `jobs.kick` spawns short-lived `office _job <id>` processes that claim the row (flock + `claim_token`), work, and record the result in a second transaction. Dead claims are reclaimed by the next `office` command. A gate takes the first terminal result only.
- **Version pinning.** Each run pins to a release line, MAJOR.MINOR (`frontdoor.py`, `runtime_default.py`, `version.py`, `upgrade.py`). A later MINOR of the same MAJOR serves it and moves it to its own line once nothing is live; a MAJOR bump or a line in `version.BREAKING_LINES` needs `office upgrade`. The 3.0 runtime (`office raw`, `legacy.py`, `compat.py`) and the old gear presets (direct, direct+review, light, quick, express, full) were removed with the 3.0 runtime: a run pinned to one fails with `gear-removed` (`config.require_supported_gear`). `scripts/` keeps only helpers (hooks, validation, usage probes, plugin build, reports and benchmarks). Schema changes to recorder tables add only nullable columns, and the retired `compat_calls` table stays in the schema unused.
- **Review contracts.** New runs default to `convergence-v1` (`convergence.py`, `docs/review-convergence.md`). Runs pinned to `v3.1` keep rolling plan-review semantics (`docs/v31-rolling-review-gates.md`). Changes to review behavior must preserve both.
- **Flow through modules:** `lifecycle.py` (start/resume/close) → `plans.py`/`planfile.py` (PLAN.md, plan review) → `authority.py` (user approval) → `dispatch.py` (leases, worktrees, agent launch) → `submit.py` (immutable revisions) → `gates.py` (checks, review, acceptance) → `integration.py` → `land.py`/`closeout.py`. `amend.py` handles amendments. `guide.py` produces `status` and its `next:` line.
- **Routing** (`routing.py`, `scoring.py`, `adaptive.py`, `candidates.py`, `benchmarks.py`) picks harness/model/effort per role under trust and capability floors, using `catalog/`, `config/`, and harness adapters in `adapters/` (validated by `office harness validate <id>` or `office harness validate --file <path>`).
- **Packaged resources.** `config/`, `schemas/`, `catalog/`, `adapters/`, `skills/`, `SKILL.md`, and the `scripts/*-usage.py` probes ship inside the wheel as `office/_resources/`. Adding a runtime-read file outside these needs a `pyproject.toml` force-include entry.
- **Skills.** `SKILL.md` is the orchestrator operating contract. `skills/` holds role skills (`auto-planning`, `auto-review`, harness CLIs, etc.). When runtime behavior changes, update the skills that describe it.

## Terminology

`CONTEXT.md` defines project terms (plan defect, brief defect, ordinary vs contract amendment, requirements change, authorization). Use those terms, and avoid the listed `_Avoid_` synonyms, in code, docs, and findings. Design rationale is in `MANIFESTO.md` and `references/OFFICE-SKILLS-V3-*.md`.
