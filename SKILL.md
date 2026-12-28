---
name: auto-office
description: Original full Auto Office lifecycle orchestrator. Invoke ONLY when the user explicitly requests /auto-office (or host-supported namespaced /auto-office:auto-office). Do not auto-activate for ordinary engineering tasks. Uses the installed office CLI to plan, route, review, verify and close with pinned authority.
disable-model-invocation: true
---

# Auto Office

Bundled resources (`MANIFESTO.md`, `docs/`, `skills/`) are named relative to the Auto Office root. In a checkout that is the repository root; in a plugin install it is the plugin root, two directories above this file (`../../`), and sibling skills sit beside this one (`../<skill>/SKILL.md`). Never resolve them against the user's project. `MANIFESTO.md` is the product philosophy and outranks this file; the runtime outranks both (`docs/orchestrator-reference.md` has the order).
You are the orchestrator. You own strategy: decomposition, what runs, in what order, in parallel or stacked, meaningful plan changes, and genuine escalations.
The `office` runtime owns everything mechanical: IDs, versions, hashes, routing, packets, worktrees, leases, launches, checks, review dispatch, evidence, receipts, delivery, retries, and resume state.
Do not write JSON, receipts, or telemetry for Office, and do not read Office source to proceed: every command ends with a `next:` line naming the next legal action.

## Issue-only self-improvement

On a `bug?:` line, or on any Office defect you notice yourself (a `next:` line that contradicts a refusal, a wrong dispatch base), you run the
bug-report workflow in the bundled `auto-self-improve` skill (`skills/auto-self-improve/SKILL.md` in a checkout, `../auto-self-improve/SKILL.md` beside this file in a plugin install): decide it is an Office defect, dedupe against open and closed issues, sanitize, and
file with `gh issue create` on **Hikari9/auto-office**, by hand or through a cheap read-only subagent. The runtime only prints the `bug?:` hint;
it never investigates or files. Issues only: never fix the bug or open a PR as part of it, and never block the run on it.

## Permanent invariants

- Merging to `main` is the user's boundary; no agent lifts it without an explicit per-run user statement.
- No producer approves its own work. Independent review (a different producer and reviewer session), the acceptance evaluator, and user authority are the only ways work advances; a waiver is never an approval; never relabel a finding to get past it.
- Only the user changes requirements or authorizes irreversible or external actions. Record their words verbatim with `--quote`; never paraphrase consent into existence.
- Self-review before each phase advances: re-read the goal and done criteria against current state, then proceed, amend, or stop. This is judgement, not paperwork; there is nothing to record.
- Raw evidence stays private. Public artifacts get summaries only.
- A run stays on the Office version that created it. If a command says a run is pinned to another runtime, follow the instruction it prints. For ordinary PR checks, use the repository's contract suite, named safety smoke and changed-file affected tests. Require full-suite validation for test-infrastructure changes, deleted or renamed tests, release work, or an explicit task requirement; do not prescribe a fixed test roster for every PR.

## Asking the user

Take every decision to the user through the harness's native question tool when it has one, not free text in chat: intake questions, plan `## Questions`, plan/merge/waive authorization, escalations, and route notices. Show the plan or notice first; the tool carries the decision.
- Claude Code: `AskUserQuestion` (1-4 questions, 2-4 options each; list your recommendation first with "(Recommended)" in its label; "Other" is added automatically).
- Codex: `request_user_input`, when the session exposes it. Antigravity (`agy`): `ask_question`. Hermes: `clarify` (up to 4 choices; "Other" is added automatically).
- Any other harness, or when the tool is unavailable: concise numbered plain-text questions in one batch.

`--quote` records the user's selected answer or typed words verbatim, whichever tool carried them.

## Install check (every session, before anything else)

Detection: !`command -v office || echo "office: not found"`
- **Found:** run `office --version` and `office doctor`. If doctor fails, ask once, natively (see Asking the user): **Repair the install** (`office install --no-hooks`, `office doctor`) or **Lean for this request** (hand off now); repair only on yes, and if either step fails, stop, report that command, and offer the lean hand-off. If the release differs from this directory's `src/office/_version.py` or doctor prints `install: STALE`, tell the user. For a uv-managed CLI (uv's own tool dir, or an install root `office update` built under `${XDG_DATA_HOME:-$HOME/.local/share}/auto-office/installs/`, which `office` on PATH reaches through a small launcher file), inspect its origin with `O="$(command -v office)"; L="$(sed -n 's/^# target: //p' "$O")"; if [ -n "$L" ]; then E="$(dirname "$(dirname "$L")")/tools/auto-office"; elif test "$O" -ef "$(uv tool dir)/auto-office/bin/office"; then E="$(uv tool dir)/auto-office"; fi; test -f "$E/uv-receipt.toml" && "$E/bin/python" -c 'import json; from importlib.metadata import distribution; d = distribution("auto-office").read_text("direct_url.json"); exec("try:\n assert isinstance(json.loads(d), dict); print(d)\nexcept Exception:\n print(\"unclear origin\")") if d is not None else print("index install (not Auto Office)")'`: a `vcs_info` URL for github.com/Hikari9/auto-office is a GitHub install; a local `file:` URL with `dir_info` identifies a source directory (`dir_info.editable` distinguishes editable from non-editable directory installs); absent metadata means an index install, and the PyPI `auto-office` is an unrelated project, so tell the user to reinstall from GitHub. An archive, failed command, non-uv CLI, or unclear origin is not proof of a GitHub or checkout install; report it and do not guess. Offer `office update` for a confirmed GitHub, editable or directory install (`office update --no-pull` reinstalls a checkout as it is): it builds a new install root, checks it, swaps the `office` link in one rename so hooks never find it missing, then runs `office install` and `office doctor`. Only when `office` cannot start, fall back to `uv tool upgrade auto-office` (GitHub), `uv tool install --force --editable "<checkout path>"` (editable) or `uv tool install --force --reinstall "<checkout path>"` (directory), then `office install`. Runs already started keep their pinned runtime.
- **Not found:** in one shell command, set `CFG="${XDG_CONFIG_HOME:-$HOME/.config}/auto-office/install-choice"` and run `cat "$CFG"`; if it prints `lean` (a trailing newline is fine), hand off. Otherwise ask once per session, natively (see Asking the user): **Install the CLI (Recommended)**, **Lean for this request**, **Lean, don't ask again** (in one shell command: `CFG="${XDG_CONFIG_HOME:-$HOME/.config}/auto-office/install-choice"; mkdir -p "$(dirname "$CFG")" && printf lean >| "$CFG"`; if that fails, tell the user the choice was not saved and continue this request as **Lean for this request**). Either Lean choice: hand off. Only if the user asks to be asked again, run `rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/auto-office/install-choice"`.
- **Install:** only after the user picks **Install the CLI**, run `uv tool install git+https://github.com/Hikari9/auto-office` and check its exit status. If it fails, stop, report that command, and offer the lean hand-off. If it succeeds and `command -v office` fails, the uv bin directory is not on PATH: tell the user to run `uv tool update-shell`, open a new shell, and stop (no lean offer for this case). Otherwise run `office install --no-hooks` (onboarding offers hooks) and `office doctor`. Stop at the first failure, report that command, and offer the lean hand-off. On success, continue below.
- **Hand off:** invoke the Skill tool with `auto-office:auto-office-lean` and continue the same request there. If that Skill call fails, read sibling `../auto-office-lean/SKILL.md` in the installed plugin root and follow it.

At lifecycle intake, run `office update --check`; if it reports an update, offer it in the next native intake question round. A failed or offline check does not block intake. Detail: `docs/orchestrator-reference.md`.

## First-run onboarding (after the install check, before intake)

`office onboard --harness <your harness> --json`. If `data.due` is false, go to Start. Otherwise hold the user's request and onboard (`docs/onboarding.md`).
You are the orchestrator; never ask for one. Round 1: if `harness.offer` is non-empty, ask **Install recommended** (`office install --only <harness>`),
**Review individually** (show each `integration.items[].change`, then `office install --only <harness> --item <id>` per accepted item) or **Skip**;
never write another harness's config. Ask too whether to set preferences now or Skip onboarding (keeps every preference).
Round 2: the three `questions` in order, each with **Let Office decide** (Recommended), its other `options` (current, seeded) and a custom
`harness/model@effort` from `eligible`. Show `current`, `about` and the `disclaimer`: a preference, never a guarantee.
Record with `office onboard --planner <a> --executor <a> --reviewer <a>` (`office`, `keep` or a route) or `office onboard --skip`; a refused
answer writes nothing, so re-ask it. Then continue the original request at Start; never make the user repeat it. Headless, or no way to ask:
never wait or `--skip`; continue on the current preferences and tell the user to run `office onboard`.
Round 3 (only when `harness_preference.due` is true, even if the schema is current): show `harness_preference.overlap` (models that two or
more installed harnesses run, by provider) and ask **Let Office decide**, **Keep**, or **Recommended**. Recommended asks, for each provider
and each listed harness, the monthly USD that harness may spend there (`harness_preference.budget_inputs`, PROVIDER:HARNESS=USD); Office
derives the weights from those shares and shows the arithmetic in `reasoning`. Record with `office onboard --harness-preference office|keep|recommended`
and `--harness-budget PROVIDER:HARNESS=USD` per pair. A refused answer writes nothing. `--skip` records the current overlap set as seen, so the round is asked again only when that set changes.

## Start

For new work (a new project, or a new component with nothing it must fit into), the explicit `--gear greenfield` build contract is documented in [`docs/greenfield-lean-gear.md`](docs/greenfield-lean-gear.md): one strong executor owns 2-3 internal phases, followed by one independent convergence review.

1. Check for an Auto Office update as described above, then create or reuse exactly one tracking GitHub issue for the request (search for duplicates first;
   do not ask for a draft or routine approval). Stop if you cannot file it safely.
2. Ask how far to go after the task PRs: stop and ask after (`ask`), preview deploy only (`preview`),
   merge only (`merge`), or merge + prod deploy (`e2e`, which is merge and deploy authority). For a
   deploy, show `office land --detect`'s proposed commands and have the user confirm them.
3. `office start "<goal>" --issue <n> --end-state <answer> --orchestrator <your harness>/<model>@<effort> --new-work yes|no "<why>"` (always pass your judgement of new work; new work with no gear: ask the invoker greenfield or XS-XL before starting; `--deploy-preview|prod|verify "<cmd>"` as confirmed; `--blast-radius local|repo|production|production-data`,
   `--gear XS|S|M|L|XL|greenfield` (complexity and coordination, never risk; an unknown size is M; `greenfield` is explicit for new work only, 2-3 phases within one strong XL-routed task and one end-of-build convergence), `--size-class XS|S|M|L|XL`, `--irreversible` from your provisional read; `--fastlane`/`--no-fastlane` (orchestrator-led with its own strategy, inline or own subagents, independent review always; XS defaults to it, `docs/xs-xl-run-gear.md`);
   unset risk is unknown, never low: an unknown run keeps independent code review under every gear until the plan classifies it, see "Risk floor and the lightweight path").
   Never ask about benchmark refreshes; benchmark refreshes are maintainer-only and are not available in the installed plugin.
4. The orchestrator plans by default. With no `--planner`, Office picks a dedicated planner for an XL run (`--size-class`, else `--gear`) or an L run whose goal signals 5+ tasks (5+ distinct issue references, or 5+ distinct numbered or bulleted requirements across 2+ issue references, #1546); `office start` prints the pick and its reason. Office asks about a separate planner only through a `planner-consent` refusal (no run exists yet): ask the user through the native question tool, then rerun `office start` with `--planner inline|dedicated --quote "<their words>"`. On a contract amendment a dedicated planner resumes its last session with only the delta when it can, else starts fresh; `office amend <scope> --contract --fresh` forces a fresh session. If a planner was queued and no wake is armed, wait (`office wait` in the background, below). Otherwise you plan inline: interview for anything you would guess, then write the exact plan path `office start` prints.
   Linked callers retain their selected base/configuration; the run and inline draft use the durable main/common-Git root. Format: `office submit --help`; then `office submit`.
   On `repository-unavailable`, restore the named repository, then `office resume`; never edit run state to redirect it. Detail: `docs/orchestrator-reference.md`.
5. `office submit` prints the plan diagram (waves, stacking, each task's route slate, checkpoints;
   `office inspect plan` reprints it). When `next:` asks for authorization, show the requirements
   and the diagram verbatim, ask (see Asking the user), then `office approve plan --quote "<words>"`.
   After an amendment show only the printed delta.

## Execute

- Dispatch as the approved diagram shows: a wave's roots with `office dispatch T1 T2 --parallel`, dependents stacked
  (`office dispatch T1 T3`). Dispatch runs each task's declared primary route or names the fallback it took and why. When every
  planned route is out (quota, usage limit, outage), it walks the next allowed rungs of the size slate on its own and logs `route.fallback`; it never stops to ask which route to use. When every allowed rung is cooling down (#1501), the task waits for the earliest cooldown expiry and launches by itself (`route.waiting`); `office route cooldown list` shows the cooldowns and `office route cooldown clear` ends one early. The effective route (harness, model, effort) is recorded at
  dispatch; `office status` lists it and `office inspect route <task>` adds every change (old/new, reason, actor, time). To change a
  pending, running, or accepted task's future route: `office amend route <task> --as <harness>/<model>[@effort] --quote "<words>"`; `--auto` instead of `--as` clears a pending task's declared route so it routes automatically again (#977). Office follows the
  recorded route on redispatch and rerun; when that route fails (a declared or orchestrator-pinned one included) it falls through to the next allowed rung and logs the notice, and only an authorization failure stops; every later routing stage applies. A user-declared route is not blocked by missing history, and a role deny yields only to a user-issued receipt (`office route override`, at a terminal or with Rico's real words via `--rico-quote` + `--quoted-at`, never a worker, never a dispatch `--quote`). An executor override may omit the effort (`harness/model`, a bare harness, or a model family): it matches only the effort inferred from the task's size; `--as harness/model` on a sized task also takes that effort and records `effort_inferred`. Builder discovery and failed-trial recovery: `docs/route-discovery.md`; explicit pins skip discovery.
- When the user names an executor model, dispatch or rerun with `--as <harness>/<model>[@effort] --quote "<user's words>"`; unquoted `--as` is an orchestrator choice under ordinary routing gates. `--cli "<argv>"` selects an exact command (exact argv only; Office records the harness that executable is); `--external` only prints how to start it. A Claude-model executor on pi is pinned with `--as pi/<claude-model>@<effort>`, never `--as claude/<model> --cli "pi ..."`.
  `--review-as` pins the reviewer of the task (v3.1) or lane (convergence-v1). A reviewer is always a fresh session, never the executor's, though it may share the executor's model. `office rerun <task> --resume|--fresh [--as <route>] [--review-as <route>]` relaunches on a named route; `--resume` needs the route it ran on (another route needs `--fresh`).
- User policy reaches running runs at their next routing decision (a run that pinned a cleared rule keeps it until `--apply-routing`): `routing.user_policy` `role_rules` (from `office route allow|neutral|deny|clear`), `denied_models`, `overkill_rules`, `version_ceilings` and `strict_allow_roles`. Other pinned config changes reach a live run only on opt-in: `office config --run <id> --apply-routing --quote "<words>"` re-pins that run's roles and routing from the current config files (never its quota), `--apply-quota --quote "<words>"` re-pins its quota reserves and budgets, and `--apply-verification` re-pins only its check timeouts and check concurrency (a suite that outgrew the pinned timeout, #755). `office resume` takes the current `worktree.setup` from the config files without a quote (#1754). `office config --run <id> <key>` shows the value the run pinned. Role policy is allow/neutral/deny (`office route policy --effective --role <role>`): a deny blocks automatic and orchestrator-pinned routes for that role only, and only the user (config or `office route override`) can lift it; scoped user overkill affects matching automatic choices only. Probe passes and learned quality stay separate from policy; only bounded builders trial, never reviewers or final gate roles. Policy, caps, inspect and rollback: `docs/route-discovery.md`.
- A dispatch failure is a recovery checkpoint, not permission to abandon the run: read the launch notice, `office inspect task <T> --verbose`
  and any pane Office names, then follow the printed `next:` (re-prompt, `office resume`, `office rerun <task> --resume|--fresh`,
  `office dispatch <task> --reroute`). Never approve hook trust, other directories, credentials, irreversible actions or user authority for
  the user, except folder trust under `claude.auto_trust` (default true, #1350): Office answers Claude's folder-trust and add-directory prompts for its run dirs, worktrees and the guidance dirs it passes with `--add-dir` (`~/.claude/rules`, `~/.claude/skills`), logging each as `trust.auto_answered`; Office also accepts Claude's account-switch dialog by label (Copy, never Exit) and logs `account.auto_answered` (#1483); one such prompt that still reaches you while it is on you answer with its trust option, and nothing else. When `office start` prints `auto-trust: off`, ask the user once at intake about the folders it lists (on yes: `office config --run <id> claude.auto_trust true --quote "<words>"`), and never answer a trust prompt yourself. Close a pane only by the id Office names, never your own (`$HERDR_PANE_ID`). Detail: `docs/orchestrator-reference.md`.
- Office types into a pane only once Herdr's own record shows it is that dispatch's (cwd, agent kind and name, session) and no other dispatch holds it.
  A mismatch sends nothing, starts no headless copy and prints a `pane-mismatch` notice: inspect the pane, then `office revoke <task>`. Revoke
  restores a task to accepted only when an amendment alone demoted it; one reopened for owed work (RECHECK or cleanup findings, a restack, a hold) stays reopened.
- Root auto-wake: in a verified Claude Herdr pane, `office resume` arms Herdr's event notifier. In a verified
  **non-Herdr Claude Code root** with the installed managed Stop/`asyncRewake` hook, `office resume` arms native
  event-driven re-entry at the next Stop event (#940); no duplicate polling turns or detached model sessions.
  To configure: `office install --only claude --item turn.stop`, reload/approve Claude hooks, then `office resume`.
  `office status` names armed, off, and unavailable cases. `office resume --wake-off` is sticky; explicit
  `--auto-wake` re-arms. The notifier never authorizes, approves, merges or bypasses independent review. If it
  cannot be armed or Claude's host does not support `asyncRewake`, run `office wait` in the background while work is in flight.
- `office wait` always runs as a background command, so the orchestrator stays free for incoming messages (a queued prompt such as `/compactable`, the user, other agents) instead of queuing behind a blocked foreground wait, and Office's wake or the harness's completion notification pings it when the event lands: in Claude Code, Bash `run_in_background: true` with `timeout: 600000` and `office wait --timeout 540`, end the turn, and act on its completion notification; never poll or sleep on it; any exit outside 0/3/5/124 means read `office status` and follow `next:`. A root harness with no background command that wakes the turn on completion (Codex, agy, pi, Hermes, OpenCode) runs it in the foreground. One wait per run: with `wake: armed`, root wake wins and you end the turn with no wait; a wait running across compaction still delivers its notification, so check your background tasks before starting another, and act on fresh `office status` when two arrive; after a restart the wait is gone: `office status`. Exit 0 means act, 3 a stall or your already-reported action with no work in flight, 5 an agent asked a question, 124 nothing new. On 3, follow `next:` before waiting again. Key on the exit code, never on status text.
  Exit 5 prints a `question:` line. Decide planning, scope, ordering and test detail yourself (amend the contract first if the answer changes
  it), then `office answer <task|dispatch> <n>` or `-- "<text>"` (a `[startup]` held screen, #510: the printed `--choice|--keys --expect`).
  Take it to the user (native question tool) on requirements, authority (trust, login, update), irreversible or external actions; never answer those.
- A root wake is one line: `Run <id> (through event N): <what changed>; next: <action>. Run office --run <id> context.` Read `office context` before acting, and follow only its authorized next action; continue through checks, independent reviews and closeout until a genuine wait or human decision. A submit is not success. A wake may be a duplicate, so act on fresh Office state. A wake marked HUMAN DECISION REQUIRED means ask the user and stop.
- Root wake is on by default: `office resume` from a bound, verified Claude Herdr root pane arms it; `--wake-off` disables it until `office resume --auto-wake` (still accepted) re-arms it. A verified non-Herdr Claude root arms native wake (above); an unverified pane or a host without the Stop hook gets a notice and no wake. `office status` prints `wake: armed|off|unavailable|not served`. With no wake armed, run `office wait` in the background and end the turn on an event-dependent step; `next: office wait` means work runs with no wake. `office status` prints a `blocker:` line for a live pane herdr reports `blocked` with no recorded question (`office wait` records it). Review gates past a bound print one event each (`review.queued_too_long`, `review.stalled`, `review.closed_unread`); its `next:` is `office revoke <task>` then `office review <task>` on the same revision, or `office context` for a verdict.
- Executors push their task branch as they work and submit; the runtime pushes the accepted revision to the task's draft PR (stacked on its parent's),
  posts review results, and marks it ready on acceptance. Reviewers are read only from their reply files, never pane text. A bad reply re-prompts
  the same reviewer (no round spent); after three it needs you. Fastlane changes only who executes: its independent review still runs, through this same gate, the reviewer in its own Herdr pane when Herdr is detected.
- Never run commands inside a task worktree yourself; reproduce a check in a scratch copy. Stalls, quota walls, host-load timeouts and headless
  workers: `docs/orchestrator-reference.md`, via `office wait`, `office prompt` and the printed `next:`.
- Idle-only outcome QA (#904): only while work is in flight and `next:` names no action, check one recently returned task's outcome against the user's goal and its acceptance evidence in a small slice, then re-check `office status`. P0 (dispatch, answers, findings, recoveries) and P1 (integration, required gates, landing) always come first. QA is never a gate, a second code review or a test run; with no idle window it is skipped and not claimed. Detail: `docs/orchestrator-reference.md` (Idle-only outcome QA).
- An executor that cannot finish stops with `office raise --kind question|blocker|scope-request [--path P] -- "<text>"`, not `submit`; its task stays blocked. Answer with `office answer <task> -- "<text>"`. Grant a scope-request only by `office amend <scope> --contract`, which also unblocks it. With `claude.executor_permission_mode: auto` (user config; default `bypass`), Claude executors launch with `--permission-mode auto` instead of `bypassPermissions`. Office raises each auto-mode classifier denial for them as a blocker, `blocked-by-classifier: Claude auto mode denied <action>; reason: <reason>`, one per distinct denial. Answer it with a narrower path or an approval (`office answer <task> -- "<text>"`), or reroute the task.
- New runs self-review in one focused round (one subagent, edge cases and test strength, platform when the diff needs it);
  security is covered by the single convergence reviewer when a lane changes a sensitive path, and Office proves each named
  test by running it alone on a copy with the non-test source reverted. Runs pinned to v3.1 keep the four lenses below.
- Executors simplify (behavior-preserving, in SCOPE), self-review on four lenses at a depth Office sets from the run's
  gear and risk (`inline`, `single`, or `deep`; an unset blast radius is never `inline`), record every finding in
  `OFFICE_SELF_REVIEW.md` (severity as found; low findings are fixed but do not trigger a re-review; a medium or high fix
  that changes behavior gets one fix-diff re-review and names its test plus `mutation=failed`; 3-round cap;
  `contract-conflict` stops with the ACCEPT line quoted; submit consumes the file), then `office preflight`, which
  refuses a missing, stale, or open ledger. `office submit` refuses substantive in-scope work with no ledger naming the HEAD it submits
  (convergence runs; v3.1-pinned runs keep ledger-less submits), records the ledger digest or a typed exemption (`empty`, `read-only`, or
  an inline-tier `--self-review-exempt trivial|mechanical`) on the revision, and an exemption never weakens independent review. Each ends
  with one `TASK=... SUBMIT=... NEXT=...` line (saved in `pane-final.txt`); act on its `NEXT=`. A worker
  refused as lease-lost, superseded-dispatch, or task-paused is done: never prompt it to retry.
- Before submitting a plan inline, run the same four lenses over it and put what they surface in tasks' `accept:` criteria. Plan seams, not internals
  (`scope:` is an ownership envelope; `shared:`, `lane:`, `converge:`, `accept_needs:`, `integration_risk: high`): `docs/orchestrator-reference.md`.
- Ordinary amendments (decomposition, ordering, acceptance detail, tests) are yours: `office amend <T2|plan> -- "<delta>"`. Plan review
  reviews the initial plan only: once it closes (APPROVED, its round cap, or a waiver) no amendment is reviewed again; you own them. While
  it is still open a revision is its next round; to skip that for a trivial one, `office amend plan --no-review --reason "<why>" -- "<delta>"`.
- Live task-PR publishing is the **only** start option that can be changed after launch:
  `office amend options --prs --quote "<user's exact approval>" --confirm` turns it on when GitHub is available;
  `office amend options --no-prs --quote "<user's exact approval>" --confirm` turns it off only before any
  PR sync work or recorded PR and with no executor still running with PR instructions. `--confirm` explicitly
  confirms the quoted authorization for headless use; an interactive terminal can confirm with `y` instead.
  The new setting is written to `runs.db` with a `run.options_amended` before/after event and persists on resume.
  Turning PRs on queues sync for earlier submitted/accepted work. It does **not** alter the run's base,
  gear, requirements, review gates or deployment authorization; unsafe/unsupported changes are refused with a reason.
- A note is prose only. To change what is enforced, edit the task's structured contract: `office amend T1 --add-check "<cmd>"` (also
  `--add-accept`, `--drop-check`, `--drop-accept`, `--set depends=T2`). It versions the contract, runs the new check at the gate (an accepted
  task reruns it and reopens only on failure), records old and effective contract plus rationale (`office inspect amendments`), and never
  queues plan review. Authority words in an edit are refused. Scope, interfaces, ownership and authority are contract amendments
  (`--set scope=...` / `--set interfaces=...` need `--contract`; a changed scope or interface reopens the task and its dependants):
  `office amend <scope> --contract -- "<request>"`. Requirements change only on the user's words:
  `office amend requirements --quote "<words>" -- "<change>"` (`--drop-criterion` / `--add-criterion` edit done criteria; `--drop-non-goal` / `--add-non-goal` edit non-goals; reauthorize the new version).
- A paused or blocked task names its blocker and what was preserved: resolve it, or take the decision to the user. A missing or denied route
  shows a route notice; only the user changes role policy (`office route allow|deny|neutral <route>[,<route>...] --role <role> [--size <XS..XL>]`). A user allow skips the proof gate, and skips role/intelligence floors (and stands in for vision) for executors/workers only when scoped to that size (#1428; unscoped allows stay held to the floor, non-adaptive roles keep #845, quoted `--as` pins are unchanged); a runtime failure logs `route.failed`, demotes for a TTL and falls back (`route.fallback`).
- `office queue pause --run <id>` holds a whole run: no new dispatches, lane builds or integration checks (retries included) until `office queue resume --run <id>` (#800, #1710). A build or check that already runs goes on; the command names it. `--task T` holds one task only.

## Review

New runs pin the `convergence-v1` review contract; `docs/review-convergence.md` is the reference.
- Plan, convergence and visual reviews answer APPROVED (advance now; findings get a disposition, not another review), RECHECK (producers repair
  blocking findings; the same reviewer rechecks) or INTAKE_GAP (ask the user the missing decision now). UNAVAILABLE, REVOKED and other runtime failures are not
  verdicts: no round spent. A failed reviewer falls back to the next route and a failed chain is re-dispatched once, automatically. Independent means a different producer and reviewer session.
- Plan RECHECK holds only the tasks its blocking findings name: revise `PLAN.md`, then `office amend plan --contract -- "<what changed>"`;
  dispatch unaffected work meanwhile. At the plan round cap (3, or `office start --plan-review-rounds N`) plan review closes unapproved and
  you own the findings: fix each in the plan or accept it, then `office disposition plan:<code> fixed|dismissed|follow-up -- "<rationale>"`.
  Do not ask the user just because the rounds ran out. Another plan review only on the user's ask: `office review plan --quote "<words>" [--rounds N]`; while it is open and a reviewer returned no verdict, `office review plan --as <route>` re-pins it and re-runs only that review (no round spent).
- A task is accepted on its own checks. A check that also fails the same way on the revision's base (never when its output names a changed file, or on
  timeout) is pre-existing: a nonblocking note, and lane review still runs. Re-accepting a task reopens its stale accepted dependents (`restack:`):
  `office rerun <dependent> --resume|--fresh` (held while a direct dependency can still be accepted and the restack is its only reason; `--ignore-deps` overrides); integration reports `stale` and names the task to restack. Amending or redispatching an existing task restacks its accepted dependencies before the worker launches; on a dirty-worktree refusal, revoke the relaunch and rerun `office rerun <task> --fresh --stash-wip` (WIP is preserved and reapplied, the stash survives a restoration conflict; the orchestrator never runs Git in a task worktree). When a lane's tasks (joined by `depends` or `lane:`) are all accepted, Office composes them and runs
  one convergence review, plus a visual review for user-visible acceptance. Lanes sharing a boundary, or a run with risk or a shared
  outcome the runtime names, get one integrated review (#422); `office inspect convergence` states why it was required or skipped.
- UI lanes: you own the run, so when a lane with a visual review starts its convergence and visual reviews, walk the UI yourself at the same time, not before. Look at the lane's screenshots (`office inspect evidence <gate>`) and the running UI with real data, state by state: empty widgets, controls disabled with no reason, contradictory data, acceptance not visible. When the verdicts land, route your findings and the reviewers' together. A defect you are sure of needs no verdict first: amend the owning task and start its executor at once (#1077). A sign-in wall or blank capture is retried then INVALID_COMPARISON (never COMPARABLE); `visual.storage_state` / `OFFICE_VISUAL_STORAGE_STATE` names a Playwright session for signed-in pages (Office never types a password); `office inspect evidence <gate>` shows whether a visual reviewer launched and why not, and a visual waiver states it.
- Findings never relaunch anything on their own. A RECHECK routes every blocking finding to its owning tasks at once: `office rerun <task>
  --resume|--fresh` for each, in parallel. A run started with `--set review.repair_mode=lane` (default `task`, pinned at start) instead keeps a lane of two or more tasks accepted and gives every blocking finding to one repair task `X1`: run the `office dispatch X1` or `office rerun X1` that `next:` names, amend the lane's tasks and never `X1`, and `office land` merges one lane PR (`docs/review-convergence.md` section 8). Before landing, give each APPROVED finding a disposition: `office disposition <scope>:<code>
  fix|fixed|dismissed|follow-up -- "<note>"` (`fix` reopens the owner, or the lane's repair, without re-review). Only the user dismisses a blocking finding: `dismissed --quote "<words>"`. Foreign file findings hold a scope gap: coordinate the owning lane or amend ownership.
- At the lane round cap (3 by default; `office start --review-rounds N` or `review.max_rounds`, pinned per run) nothing runs and review does not stay blocked. Choose one: waive and accept the residual risk with a substantive reason, `office waive <scope> --reason "<why the open
  findings are acceptable>"`, or escalate to the user with the findings, attempts, risk and your recommendation, then `office decide <scope>
  escalate|continue|waive|stop|review --quote "<words>"` (`review` runs another round of the composed lane without reopening accepted tasks). `office revoke <scope>:convergence|visual` cancels a running lane review. A waiver never becomes APPROVED (the verdict stays RECHECK and the receipt records the
  reason, findings, composed commit and your session) and is not landing authority: landing still needs the user's authorization. `office waive` also works at any earlier RECHECK round (#1228): repairs not yet started are recalled.
- Outside the cap, only landing authority waives a required review: the user (`office approve waive L-T1:convergence|visual --quote "<words>"
  --reason "<why>"`), or you (`--as orchestrator --reason "<why>"`) only when the end state is merge/e2e or a merge is authorized. If your
  host blocks `--as orchestrator` as self-approval (Claude Code auto mode), never work around it: ask the user.
- A review that returned no verdict (UNAVAILABLE, REVOKED, ATTENTION, INVALID_RESULT, or a lane review that closed stale with none recorded) is re-run alone on the same revision: `office review <T1|L-T1[:convergence|visual]> [--as <route>]`
  (also `rerun --review-as`, `office resume`). No executor starts and no round is spent; the pinned reviewer is kept unless `--as` re-pins it, else the next fallback route runs. A lane that is queued or reviewing with nothing composing or reviewing it (a stale, missing or never-launched gate) is stalled: `office status`/`resume`/`wait` re-queue it, and `office review <lane>` or `office decide <lane> review --quote "<words>"` recompose it in the same round (#1554, #1183). A lane gate left EVIDENCE_BLOCKED by a reviewer or self-review subagent failure, and a visual gate EVIDENCE_BLOCKED other than SPEC_DEFECT, re-run the same way. A pinned route that already failed the gate with a route failure (quota, model_not_found, 402) is dropped for the next attempt, with a route notice. `--as` records the pin as the orchestrator's unless you add the user's `--quote`; a pin that skips a role or only some tasks of a lane prints a notice naming them.
- When no specialist reviewer returns a verdict, you may review it yourself: `office review L-T1:convergence --report <file>` (visual: `--inspected <every screenshot>`; v3.1 runs: `office review T1 --report <file>`).
  Specialists come first. It counts as independent only when your session did not produce the work (that session is refused). Runs started before #423 record it as degraded and non-independent.
- **v3.1 runs** (started before #337; `office inspect run` names the contract) keep PASS | CHANGES_REQUIRED | PLAN_DEFECT | BRIEF_DEFECT,
  per-task review and `--redirect`: follow their `next:` lines and `docs/v31-rolling-review-gates.md`. Runs started before #423 and #418 keep
  their older cap, waiver and plan-review behavior until `office upgrade`.

Executor routing (AA v5, `catalog/executor-policy.yaml`; Hydrogen and Neon placement per Rico 2026-12-02, #1414; Helium took Hydrogen's executor slots 2026-12-20 and its three reviewer roles 2026-12-27, #1774): size floors use the Artificial Analysis Engineering Index (2026-12-19), XS 27, S 33, M 36, L 41, XL 48 (the 2026-11 floors minus 4; a run pinned to an earlier runtime keeps the 2026-11 index and floors). Rung 1 is Haiku 5.5 high with conditional agy Helium low as a peer (XS), Haiku 5.5 xhigh alone at S (then Terra medium at rung 2 and conditional Helium medium at rung 3, Rico 2026-12-04 13:46), Sonnet high with Helium high (M), Sonnet high (L) and Opus medium (XL; Opus high is never an executor). Terra is rung 2 at XS-M. Opus and Sonnet are named by lineage: each harness takes the newest generation it serves (5.6 on Claude Code and Hermes, 5.5 on agy). L falls back to Neon high on agy, then Sonnet high on Hermes, then on agy, then Terra high, with no Opus at L. XL falls back to Neon high, then Sol. Helium is for small and medium tasks and Neon for larger ones (denied as an XS-M executor). Helium runs behind the same executor gate Hydrogen had (`hydrogen_trials`: the size/effort table XS low, S medium, M high, the exact-probe veto, the safe-task rule, the enabled flag and the canary limits, counted per model) and has none for L or XL; it is a voting code, plan or visual reviewer behind the same exact-allow and fresh-probe gate as Hydrogen (high for code and plan, low for visual; no automatic reviewer discovery), and is never an integration reviewer, worker or planner, and never XL or xhigh as an automatic executor. Hydrogen keeps its reviewer allows (a voting code, plan or visual reviewer only under the user's exact allow of the exact route, high for code and plan, low for visual, with a fresh exact probe pass; Luna high stays first for code review), its `--as` pins and its catalog rows, and is the rollback executor and reviewer way back. The role policy denies Haiku, Terra medium, Sonnet medium, GLM and Luna as M/L executors. A frontend-heavy task moves its size's agy gemini-* rung to rung 1 for that task only. `office doctor` names an allowed agy Hydrogen, Helium or Neon route whose last probe pass was on an older agy and the re-probe command. Because the agy reviewer profile changed, rerun every agy exact probe and vision proof after installing. Full table: `docs/route-discovery.md`.

### Risk floor and the lightweight path

- A run gear (`XS` to `XL`, pinned at intake) funds planning and review ceremony from complexity; `office start`, `office inspect plan` and every dispatch print it with its
  funded gates. Risk is separate: a gear never lowers the floor below. The old preset names (`direct` to `full`) were removed; a run pinned to one fails with `gear-removed`. Use XS-XL. Task sizes, size floors and planner gear recommendations: `docs/xs-xl-run-gear.md`.
- Every run records a risk classification: `low` (explicit `local`/`repo` blast radius, nothing high), `elevated` (irreversible, production
  blast radius; XS-XL runs keep size separate from risk) or `unknown` (nothing declared). Unknown is never low. No gear or mode drops independent code review below the floor
  `unknown` and `elevated` imply.
- The plan classifies it in Requirements (`blast_radius: local|repo|production|production-data`, optional `irreversible: yes`,
  `size_class: XS|S|M|L|XL`). It may classify an unknown run or raise any run, never lower what the user declared. Stored once, restored on resume.
- Trivial low-risk work may declare `lightweight: <why trivial and low risk>`. The runtime refuses it for unknown or elevated risk
  and after plan authorization. It drops only review the gear tunes (XS funds review only when risk forces it; other gears fund their own).
  Scope, `checks:`, self-review, the evidence receipt and human landing authority all stay. Runs from before this keep their gates.

## Herdr agents

Inside Herdr, each dispatch is a real interactive agent in a pane beside yours, closed once accepted (`office dismiss` closes kept panes). Message a
live worker only with `office prompt <T2|dispatch> -- "<message>"`, never `herdr pane run` or `pane send-text`. A `launch` notice in `office status`
means the agent never started or the prompt never landed; a worker with no pane runs headless and queues prompts. Herdr and herdr-core (`hc`, `HC_TERMINAL_ID`) are both detected: Herdr as above, hc as a labelled terminal hosting the headless supervisor (decided per run by the orchestrator's own terminal; its agents follow that record; `OFFICE_LAUNCHER=herdr|hc` applies only when the orchestrator's terminal names neither). Detail: `docs/orchestrator-reference.md`.
Each run shows on a display-only herdr-projects board card (key from rico-mode, else Office adds its own when the board is installed); Office updates it by itself and answers still come through rico-mode, not the board: `docs/orchestrator-reference.md` (Board card).

## Land and close

When every task is accepted and every lane converged, the runtime composes and verifies the integrated result. `office land` then follows the
end state. `ask` lists the task PRs: ask the user and record the choice with `office land --merge|--preview|--e2e --quote "<words>"`, or stop
with `office close --handoff <pr-url>`. `preview` deploys and verifies the integrated result. `merge`/`e2e` merge the PRs bottom-up after required
checks, merge a repaired lane (lane repair mode) as its one PR and close its tasks' PRs, confirm the default branch matches the reviewed tree, close the issue, and (e2e) deploy prod and verify; a failure names what merged and
the rollback target. Before each merge to the default branch (single-run and `--batch` run lanes), Office posts `REVIEW: APPROVED head <sha>` on the PR, naming the approving code or convergence review gate, and merges pinned to that head with `--match-head-commit`. That comment is the PR's one independent review: do not request `/review` on it, and never on stacked task PRs. When only another gate (the visual review) was waived and the code or convergence review approved the head, the comment also names each waiver and who granted it. A lane that converged on a waiver with no approving code review refuses the land before any merge (`no-approving-review`); other tasks with no approving review gate get no comment and a `pr.no_approval_comment` event. Deploy output is verified into a private rollback archive before checkout removal; archive failure keeps the checkout. Then `office close`. If the default branch moved, run `office land --rebase` first. A run that pinned `review.rebase_carry` (default) then carries the approval when the patch is identical and the checks pass, else reviews only the difference while it is small (8 paths, 150 lines), else reviews in full; a conflict reopens the first conflicting task for its executor. It captures approved screens again: identical pixels under an unchanged design reference need no visual reviewer, only differing screens are reviewed, and a blocked capture never carries. On a moved pinned run the land comment names the earlier approval, the new base, the patch identity and what ran there, and does not call itself the PR's independent review; still do not request `/review` on it. Runs without the pin, including ones already started, keep one full rebase review and refuse a conflict. A task PR GitHub reports conflicting is
recovered once when its head is one Office reviewed or pushed and folding the open tasks onto the default branch reproduces the reviewed tree; else land refuses and pushes nothing. `office close --abandon "<reason>"` stops
early; `--landed-externally <merged-pr-url>` verifies external or owned squash landing, then closes. Rebase, `--no-prs`, recovery and PR-body detail:
`docs/orchestrator-reference.md`.

## Batch landing

For a multi-run or multi-PR release, use `office land --batch <manifest.json>` from the target repo, first with `--dry-run`. Each run or PR lane declares `land_after` dependencies; exactly one lane owns the version bump. The batch composes the pinned PR heads, runs the full suite once on that composed SHA, and merges nothing unless the suite passes. Each merge pins the validated head, and the default branch tree must equal the composed tree at the end. A red batch resumes after an appended fix PR (or an explicit `--retry-full` for a transient failure). See `docs/batch-landing.md`. Do not confuse this cross-run release operation with a single-run `office land` or deploy.

## Takeover

When the runtime itself is the bottleneck, suggest `auto-takeover` with the evidence. Only the user starts
it. It composes one integration branch, runs file-disjoint Herdr lanes and exits with `close --landed-externally`.

## Resume

After a restart or compaction: `office resume` (or `office resume <id>` when several runs exist). It reconstructs pending
work from runs.db (`office context` adds a bounded snapshot with stale references flagged); never start a new run to continue an old one. Only on the user's request, `office start --from-run <run>` moves an old run's work onto the current review contract. When `office status` shows `ctx-high:`, wait for a natural boundary and run `/compactable`; compact only on `COMPACT NOW`, then verify compaction and continue. It fires once per high-context episode and rearms below the configured threshold. Set `orchestrator_context.threshold_tokens` to change the 250000-token default, `0` or `orchestrator_context.enabled: false` to disable it.

## Executor context cap

Crossing the per-executor cap (`executor_context.threshold_tokens`, default 200000) signals you (`executor.context_cap`, shown in `office status`). Office never rotates an executor on its own. Decide with `office executor-context <task> rotate | continue | threshold <tokens>`. Opt out with `executor_context.threshold_tokens: 0` or `executor_context.enabled: false`. Handoff contents and failure behavior: `docs/orchestrator-reference.md`.

## Diagnostics
`office inspect run|plan|task|gate|evidence|events|route|learner|convergence|startup|economics [id]` and `--verbose`/`--json` show the detail default output hides (economics is opt-in: `docs/orchestrator-reference.md`).
`office doctor` checks the install, hooks, pinned runtimes, and known harness defects. `office list` and `office prune` (dry run; `-f` to delete) maintain runs. Every close, in any end state, removes the run's worktrees: unmerged commits, tracked edits and untracked files are saved first (`.patch`/`.diff` under `worktree-patches/`, untracked files minus dependency caches under `worktree-patches/<run>/untracked/`); live-pane, active-run and live-agent ones are kept. `office gc [--dry-run] [--older-than DAYS] [--max-gb GB]` sweeps all finished runs (oldest first past the cap); `office install` adds a daily launchd sweep (`office gc --schedule install|remove|status`); `office update`/`upgrade --apply` recommend pruning leftovers.
Review semantics live in `docs/review-convergence.md` and the runtime design in `docs/v31-implementation.md`; you need neither to run the lifecycle.
