# AGENTS.md

Rules for every agent and model working in this repo. `CLAUDE.md` has the commands and architecture.

## Versioning (mandatory)

Every PR that lands on `main` bumps the release version in that same PR, following semver:

- **MAJOR:** breaking CLI, config or policy changes.
- **MINOR:** new features or behaviour, such as routing or catalog additions.
- **PATCH:** fixes, docs, tests and chores.

- The version is written in exactly one file: `src/office/_version.py`. Bump it there and nowhere else. `pyproject.toml` reads it dynamically, the plugin manifests carry none, and everything else imports `office._version` or `office.version`. Never hardcode a version string; `tests/test_version_single_source.py` fails if one appears.
- Add one line for the new version at the top of `CHANGELOG.md`.
- Parallel PRs that bump the same version conflict. Rebase, take the next free version, and update the `CHANGELOG.md` line.
- The bump is part of the change, not a separate release step. Do not skip it, and do not stop on a classifier block: report the exact command that was blocked.
- **Batch exception:** for an explicitly planned office land --batch release, member PRs defer their bump to the **one** designated version-owner lane/PR. The batch manifest and final SHA enforce one version change and one changelog version heading. See docs/batch-landing.md.

## Review status (mandatory)

A PR to `main` merges only with the commit status `independent-review` = `success` on its exact head. A GitHub rule enforces it.

- The status states a fact: an independent reviewer, who did not write the change, approved that commit, or a combined version that contains that exact commit. Set it only after that review exists, never before and never for a waived review.
- A new push is a new head. An earlier approval does not cover it, so it needs a new review and a new status.
- First post `REVIEW: APPROVED head <full sha>` with the reviewer's name on the PR. Then: `gh api --method POST repos/Hikari9/auto-office/statuses/<full sha> -f state=success -f context=independent-review -f description="<reviewer>"`.
- `office land` does both for the PRs it merges. Its lane review reads the combined commit of the lane, and that approval counts for each accepted PR head the combined commit contains. It sets no status for a waived or degraded review, or for a head made after the approval, such as a new push or GitHub's update-branch. If the status is required, land refuses that merge with `review-status-missing`: review that exact head, then set the status, then run the same land again.

## Validation

For an ordinary PR, run `scripts/validate.sh --pr`: it always runs `tests/contracts/`, the named safety-smoke set and tests selected for changed files. Use `scripts/validate.sh --full` for test infrastructure changes, deleted or renamed tests, release work, or when the task requires full regression coverage. It leaves out the slow and end-to-end tests listed in `tests/slow_tests.txt`; `VALIDATE_SLOW=1` adds them. See `docs/validation.md`.

## Owner-approved experimental exception (#1143)

`gemini-4-hydrogen` and `gemini-helium` are explicit narrow exceptions to generic #845 role-allow activation:
as executor, automatic use only in the independent disabled-by-default S/M canary or under the
user's exact executor allow at the size's one effort (XS `low`, S `medium`, M and L `high`); any other
XS-L use needs a manually named route; every one of these needs a fresh exact conformance receipt; never XL
(`xhigh` is also held for Helium); and code/plan review at `high` and visual review at `low` only under the
user's exact allow for the role and a fresh exact probe (never `integration_reviewer`, `worker` or `planner`;
no automatic reviewer discovery for either model; #1774). A verified account-level quota exhaustion demotes the verified
shared pool. Hard authorization/security errors **block** instead of falling
back, while ordinary provider failure may use a qualified fallback. Legacy
flat-seed receipts remain byte compatible; new seeds support equal adaptive rungs.

## Routing contract (3.9, #845)

- **A user allow is sufficient.** `office route allow <route>[,<route>...] --role <role>` (or an exact entry of a role's `preferred_seed`) makes the route dispatchable at once. No conformance probe, vision proof, trust act or benchmark floor gates it, and it outranks a catalog or user-overlay `dispatchable: false`. Only a deny, quota, review independence, the adapter's own capabilities and a launch profile for the role still apply. For a visual route the allow stands in for the per-route `vision` proof (the adapter must still have a vision launch profile), per the #845 mandate.
- **Executor floor scope (#1555).** The older #845 allow rule above does not waive automatic executor role or size floors, including when an allow names the task size. Preserve the explicit named floor exceptions and Hydrogen specialist gate; worker and non-executor allow behavior is unchanged. An ideal size preference is not a conformance receipt or trust grant.
- **Office owns the invocation.** The adapter and catalog row give the command for each harness (claude, agy, codex, opencode, pi) at each model and effort. A row with no `invocation_model_id` launches its `model_id`. `tests/v31/test_issue_845_invocation_table.py` pins the commands: change them there when an adapter changes.
- **Runtime failure falls back.** A launch failure, timeout, unsupported model or effort, or transport death of an executor's route logs a `route.failed` event (route, reason, stderr tail), demotes that route for `ROUTE_FAILURE_TTL_MINUTES` (never permanently) and dispatches the next eligible route (`route.fallback`, `route.changed` kind `runtime-fallback`). A route declared with `--as` falls back the same way. An auth failure is logged too, but it demotes the whole harness and blocks the task: nothing is dispatched in its place.
- **No hidden overlays.** `office route policy --effective [--role <role>]` shows what dispatches and why, and lists legacy `denied_models` and the user catalog overlay. A role allow overrides both.

