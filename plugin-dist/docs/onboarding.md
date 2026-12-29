# First-run onboarding (#484)

`/auto-office` offers a short onboarding the first time a user invokes it, and again only when the onboarding schema changes.
The invoking agent presents the questions through its harness's native question tool. `office onboard` owns detection,
eligibility, validation and persistence, so the skill never writes config or judges a route itself.

## Missing CLI

The root `auto-office` skill runs `command -v office` before onboarding. If `office` is missing, it asks once per session: **Install the CLI** (`uv tool install git+https://github.com/Hikari9/auto-office`, `office install --no-hooks`, `office doctor`, then onboarding), **Lean for this request** (hands off to `auto-office:auto-office-lean`), or **Lean, don't ask again**, which also writes `lean` to `${XDG_CONFIG_HOME:-~/.config}/auto-office/install-choice`. A saved `lean` skips the question; to ask again, delete that file. Onboarding below runs only once the CLI is installed.

## Contract

| Command | Effect |
|---|---|
| `office onboard --harness <h> [--json]` | Status only, never prompts or writes: `due`, `reason`, the current harness and its Office integration, every harness with its sign-in state, the three questions with current values, options, eligible and unavailable routes. |
| `office onboard --planner A --executor A --reviewer A` | Validates every answer, then writes the accepted preferences and `onboarding.schema_version` to the user file in one atomic write. An omitted flag means `keep`. |
| `office onboard --skip` | Writes `onboarding.schema_version` and the current overlap set as `onboarding.harness_overlap_seen`. Every preference stays as it was, including the free-model opt-in and the harness weights. |
| `office onboard --enable-free-models` / `--disable-free-models` | Writes `onboarding.free_models_enabled` (`true` / `false`) with the schema marker, alone or together with answers. Not allowed with `--skip`. |
| `office onboard --harness-preference office\|keep\|recommended [--harness-budget PROVIDER:HARNESS=USD ...]` | Answers the harness overlap round (below). Writes `routing.harness_preference` for `recommended` and `office`, and `onboarding.harness_overlap_seen`. Never touches the schema marker. |

Free models are off by default. A catalog route marked `free_model` is not offered to routing until the user opts in, and `--disable-free-models` turns it off again. The opt-in persists in the user file, and the status output reports it (`free_models`). Once opted in, a free route competes on merit through normal qualification, scoring and fallback like any other route.

An answer is `office` (Let Office decide), `keep`, or a full `harness/model@effort` route.

| Question | Writes | Routing semantics (unchanged) |
|---|---|---|
| Default external planner | `roles.planner.preferred_seed` | Stronger advisory seed. Used when a run queues a dedicated planner. It also makes that model+effort an accepted planner for the orchestrator (harness ignored, #1420), so an orchestrator running it plans itself. |
| Preferred executor | `roles.executor.preferred_seed` | Weighted evidence in adaptive routing: preference weight 10% by default, capped at 25%. |
| Preferred reviewer | `roles.plan_reviewer.preferred_seed` and `roles.code_reviewer.preferred_seed` | Stronger advisory seed. `visual_reviewer` is not written, so visual review keeps its own capability-checked routes. |

`office` removes only that role's user-level `preferred_seed`, so the shipped default applies. The repo file is never written,
and a repo override still wins in its repository. `office onboard` reports one when it exists. Running runs keep the policy they
pinned (#440). `office config --run <id> --apply-routing --quote "<words>"` stays the only way to re-pin a run's routing (`--apply-quota` re-pins its quota separately, #1562); `--apply-verification` re-pins only its check timeouts and check concurrency (#755).

User-facing copy says preference, not promise: *Office favors this route according to its routing policy, but may choose another model or
effort when availability, quota, task fit, capability, evidence, or policy calls for it.*

## Harness preference round

When two or more installed harnesses can run the same model on a provider, that overlap makes onboarding due once, even when the schema is current.
`office onboard --harness <h> --json` lists each overlap under `harness_preference.overlap` (models, harnesses, provider) and the harnesses still
pending. Hermes counts for a provider only when `hermes auth list` shows a usable credential for it, and the JSON lists Hermes providers by name and
status only (`harnesses[].providers`), never a credential.

The question is one of three answers:

- `office`: Let Office decide. It clears the weights for the overlapping providers only; other `routing.harness_preference` scopes stay.
- `keep`: leave the weights as they are.
- `recommended`: derive the weights from monthly USD. Pass `--harness-budget PROVIDER:HARNESS=USD` for every pair in `budget_inputs`
  (zero or more, finite). Each harness's weight is its share of the provider's total monthly budget, in percent, so a harness with $0 gets weight 0 and
  is only a fallback. A provider whose budgets all sum to zero gets no weights. The reasoning (`$40/mo of $100 = 40%`) is printed and kept in status.
  The budgets are stored under `onboarding.harness_budgets` as onboarding input; routing never reads them.

Any answer records the overlap set in `onboarding.harness_overlap_seen`: one `provider|model|harness` entry per harness running a shared model. A narrowing overlap asks nothing new, but a newly shared model reopens the round even when its harnesses were already recorded. Bare harness names written by an earlier version still count for their harness until the next answer replaces them with entries.
An invalid or incomplete answer writes nothing and stays re-askable. `--skip` writes no weights but records the current overlap set as seen, so the
round is due again only when that set changes (a new harness or a newly shared model joins the overlap). A `--harness-budget` without `recommended` is refused.

## Eligibility

A route is offered or accepted only if all of these hold:

- It has a catalog row with that effort, and the model is not below a `model_family_floors` entry.
- The harness adapter has a launch profile for the role, and the harness binary is on PATH.
- A sign-in is found. A binary is not a sign-in. Office checks the stored credential each harness uses, without reading any secret: Claude via the credentials file, the keychain entry or an API/cloud env var; Codex via `$CODEX_HOME/auth.json` or `OPENAI_API_KEY`; agy via its OAuth token file; OpenCode via `opencode auth list`; Kilo via `kilo auth list`. Hermes has no check and reads as `unknown`, which is offered.
- It passes routing stages 1-5 (`routing.route`): hard exclusions, role policy (#837: only a `deny` excludes; new routes are `neutral`), required capabilities, and the role floor. A denied route is listed as unavailable with its source, and `office route policy --effective --role <role>` shows how to change it. Onboarding does not apply adaptive routing's learned eligibility, so it may offer fewer executor routes than dispatch would accept.

A reviewer route must be eligible for both plan and code review. Quota and task fit are not judged at onboarding; the router decides
them at dispatch. Unavailable routes appear in `unavailable` with a reason, as diagnostics only.

Seeded options are the shipped `preferred_seed` entries of the question's roles, each resolved to its first eligible route. The executor
ships no seed (adaptive routing decides), so its question offers Let Office decide, the current value, and custom routes.

## Versioning

`office.onboarding.SCHEMA_VERSION` (currently 2; version 2 added the free-model opt-in) is independent of the package version and of the config `schema_version`.
Onboarding is due when the user file's `onboarding.schema_version` is lower than it. Bump the constant only when the questions change
enough that existing users should answer again. They then see their current preferences prefilled. A repo file cannot set
`onboarding` (`office config --repo` refuses it and resolution ignores it). `office config onboarding.schema_version 0` makes onboarding due again.

## Current-harness integration

`office onboard` reads only the current harness's integration, using `install.integration_status`. The harness comes from `--harness`,
then `OFFICE_HARNESS`, `CLAUDECODE`, then the process tree. The result is `installed`, `missing`, `partial`, `stale`,
`unsupported`, `harness-missing`, `unreadable`, or `unknown`. Only `missing`, `partial` and `stale` offer the three choices:

- **Install recommended**: `office install --only <harness>`.
- **Review individually**: show each item's `change`, then `office install --only <harness> --item <id>` for each accepted item.
  Claude items: `session.start`, `prompt.submit`, `tool.pre`, `turn.stop` and `read-rules` (the read-only `permissions.allow` rules reviewers need).
  Hermes has one item, `herdr-hermes`, which runs Herdr's own installer.
  Items not accepted are left exactly as they are.
- **Skip**: write nothing. Core commands work without hooks.

Install stays idempotent and backs up the settings file before a write. It never touches unmanaged entries. Legacy entries are only
reported, and removed only with `--migrate-legacy-hooks`. `office uninstall` removes every Office-managed entry. Claude is
the only verified hook mapping. Hermes reports the state of Herdr's own Hermes integration, or `unsupported` when Herdr has none.
Every other harness reports `unsupported`. Onboarding never writes another detected harness's config.

## Headless and failures

`office onboard` never prompts. A session that cannot ask the user does not wait and does not `--skip`. It continues the
request on the current preferences and tells the user to run `office onboard`. Any refused answer or failed write leaves the user file
unchanged and onboarding still due. If `office onboard` itself fails (for example, an unreadable user config), report the error and continue the request. Onboarding never blocks intake.
