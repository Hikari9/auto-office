# Orchestrator operating reference

Detail the root `SKILL.md` links to so the hub stays within its line budget. Authority order when anything here disagrees:
`MANIFESTO.md`, then the runtime (`office ... next:` lines, `docs/review-convergence.md`), then this page. If the runtime
refuses something this page allows, the runtime is right; fix this page.

## Install and update

- `office --version` not found: follow SKILL.md's Install check. Install only after the user picks **Install the CLI**
  (never install silently): `uv tool install git+https://github.com/Hikari9/auto-office` (`pipx install git+https://github.com/Hikari9/auto-office` if `uv` is missing), then `office install` (managed harness hooks and
  runtime registration, with a backup of each config) and `office doctor`.
- Release (the part before any `+`) differs from the directory's `src/office/_version.py`: tell the user and offer
  `office update` (atomic: it builds a new install root and swaps the `office` link in one rename; `--no-pull` reinstalls a
  checkout as it is). Only when `office` cannot start: `uv tool install --force --reinstall "<skill directory>"`, then `office install`. Runs already started keep their pinned runtime.
- Same release: a wheel reports only its release, so later fixes are invisible to `--version`. Run `office doctor`; on
  `install: STALE`, tell the user and offer the same reinstall.
- At intake, run `office update --check`. If it reports an update, ask in the next native question round. A failed or
  offline check is informational.

## Dispatch recovery

A dispatch failure is a recovery checkpoint, not permission to abandon the run. Inspect the launch notice and
`office inspect task <T> --verbose`. Each dispatch's `launch` lines show the argv Office actually rendered for the Herdr
attempt and any headless fallback, with prompt transport, adapter hash and harness version. Prompts and credential values are
redacted there and in the private `launch.json`.
Before a visual capture starts its server, Office checks the local capture port (#507). It stops a holder only when it can
prove that holder is a leftover of an ended executor, headless or Herdr pane. The proof is that the holder runs in the agent
process group Office recorded for that dispatch at launch and started while the dispatch ran. If that group's leader still
runs, its start time must also equal the one recorded at launch. A pane dispatch with no recorded start is never matched.
Even then, Office does not stop it while another executor is live in that worktree. The stop is recorded as a
`visual.reclaimed` event. Any other holder becomes `CAPTURE_BLOCKED` naming the port, PID, command and whether an ended
dispatch may own it. A server that left the agent's group (for example via `setsid`) is always reported and never stopped.
When Office names a failed Herdr pane, read it yourself with `herdr pane read <pane>`
(or the saved `pane-tail.txt` once Office closed it) to find the startup dialog, dead harness, quota wall, or other blocker.
When a harness opens on an interactive startup screen (an update notice, a trust, login or what's-new screen),
Office keeps its Herdr pane and records a startup prompt instead of falling back to headless at once (#510). `office status`
and `office wait` (exit 5) print it as a `question:` line with the screen, its options, a snapshot path and the answer
command: `office answer <dispatch> --choice <n> --expect <fp>` or `--keys esc --expect <fp>` (`--keys` takes up to six of
esc, enter, up, down, left, right, tab, space, 1-9). Office checks that the pane still shows that exact prompt and that the
launch holding it is alive. It refuses a stale or concurrent answer. Once the harness is ready, Office delivers the brief once.
An answer that opens another screen is recorded as a new round with a new fingerprint. An unanswered prompt
(`OFFICE_STARTUP_PROMPT_WAIT`, default 900s), a closed pane or a dead launcher ends in an attributed headless fallback, or in
no relaunch when the dispatch was revoked meanwhile. `office inspect startup [dispatch]` lists every prompt and how it ended.
Office never answers one on its own: choosing Update now, trusting a folder, logging in or granting permissions is the
user's decision. With `claude.auto_trust` on (the default, #1350), Office answers a folder-trust or "Adding a new directory" dialog
only for the run's own dirs (run and dispatch dirs, task worktrees) and the guidance directories it passes with `--add-dir`
(`~/.claude/rules`, `~/.claude/skills`; never another added dir such as the user's repo or `$HOME`), and records each as a `trust.auto_answered` event naming folder, pane and dispatch.
Office also accepts Claude's account-switch dialog ("This session belongs to another account") on its panes and the root pane by label (Copy, never Exit, Go Back or Use current account), whatever `claude.auto_trust` says, resends a prompt it swallowed once, and logs each step as `account.auto_answered` (#1483).
With it off (`office config --user claude.auto_trust false`, or one run: `office config --run <id> claude.auto_trust false --quote
"<words>"`) Office answers none, and `office start` lists the folders to ask the user about once at intake. Never approve hook trust, other
directories, credentials, irreversible actions, or user authority on the user's behalf. Close a pane only by the id Office
names, never by matching screen text, and never your own (`$HERDR_PANE_ID`). Then follow the printed `next:`: re-prompt a live
pane, `office resume`, `office rerun <task> --resume|--fresh`, `office dispatch <task> --reroute`, or the documented
external/manual launch. Stop only when those are exhausted or a user decision is required.

## Route discovery and trial recovery

Read [route discovery](route-discovery.md) when inspecting a probe/trial decision, changing user routing preferences or disabling discovery. Invocation support, learned effectiveness and adapter trust are separate evidence; a probe pass grants no trust or final gate authority. Automatic trials are builder-only, bounded and reversible, with the recorded known-working fallback and normal independent review/verification. Discovery ships enabled for executor/worker in the config default, so only runs started after that release can discover. A pinned older run, a `v3.1` run and a 3.0 run stay off, and `routing.discovery.enabled: false` at user or repo tier disables it for future runs. In the first live trial a headless launch did not write `agent.env`, so the executor could not run the `. <agent.env> && office submit` line and the trial was recorded `abandoned`. Headless launches now write it, and a second live trial reached `trial-accepted` with no manual step (evidence doc). Do not report an `abandoned` trial as a clean trial.

For a trial launch failure before meaningful work, confirm the entire failed worker process tree has exited before releasing its lease/session and starting the recorded fallback. An unconfirmed exit blocks replacement; preserve work already started for explicit recovery. Manual pins skip discovery and never silently fall back. Use `office inspect route <task>` and `--json` for immutable attempt evidence, cap state, preference source and recovered launches. Config edits affect future runs; changing a live run's pinned routing remains an explicit opt-in.

## Route floors

Every executor and worker pick holds to the task size's intelligence floor, including a user allow with no `--size`, a fallback after a runtime failure, `--reroute`, a reused route on `rerun`, best-fit ranking and exploration. A worker allow skips the floor only for the sizes it names (`office route allow <route> --role worker --size M`); an executor allow never skips it (#1555). Only the user's own quoted route (`--as ... --quote`, `amend route`) and Hydrogen's own gate are exempt. Reviewer floors, pins and fastlane are listed path by path in [routing floor audit](routing-floor-audit.md). Read it before changing any route-selection code, and add a row and a test for any new path.

## Waiting, questions, stalls

`dispatch --as` and `rerun --as` record orchestrator choices with ordinary routing safety gates. Add `--quote "<user's words>"` only for actual user authority. `amend route` can record an accepted task's future route without rewriting its submitted producer; its next legal reopen uses that route. Revoking new acceptance work does not mark the new criteria satisfied.

- Run `office wait` as a background command, never in the foreground, and end the turn there. A foreground wait keeps the
  root mid-turn for minutes, so a prompt queued for it (`/compactable`, a user message) lands whenever the wait returns, mixed
  with acting on its result. In the background the turn ends at the waiting point, queued prompts land there, and the wait's
  completion notification starts the next turn. Claude Code: Bash with `run_in_background: true`, then end the turn; act on the
  notification's exit code; never poll the output file or sleep. Keep the wait's own timeout under the command timeout
  (`office wait --timeout 540` with Bash `timeout: 600000`) so it ends with 124, not a kill; any exit outside 0/3/5/124
  (a killed command) means read `office status` and follow its `next:`. A root harness with no background command that wakes the turn
  when it finishes (Codex, agy, pi, Hermes, OpenCode) keeps the foreground wait.
  - Compaction: `/compact` summarizes the conversation and leaves the session's background commands running, so a wait
    started before it still delivers its completion notification afterwards and is acted on by exit code. The summary may
    drop that a wait is running: check the session's background tasks before starting another. If two waits do finish on
    the same event, the second notification is a duplicate: act on fresh `office status`, as for a duplicate wake. A restart,
    `--resume` or crash ends the background command with no notification: run `office status`, and start a new background
    wait when it prints `next: office wait`.
  - Root wake: run at most one waiter per run. With `wake: armed` (Herdr or native Stop/`asyncRewake`), root wake wins:
    end the turn with no `office wait`, because a background wait would wake the same idle root a second time for the same
    event. Root wake loses nothing a wait would catch: its watchdog runs the same agent-question scan as `office wait`, and
    the notifier re-checks the fresh action signature before sending, so it never repeats an action already taken. Start a background wait only when status shows `wake: off`, `wake: unavailable` or `wake: not served`; that is when it prints
    `next: office wait`.
- `office wait` exits 0 (act), 3 (stall or an already-reported action with no work in flight), 5 (an agent asked a question), 124 (nothing new). On 3, follow `next:` before waiting again. An amendment awaiting an ended executor's acknowledgement is a blocker and names a fresh recovery; resume is offered only when the adapter and stored session support it. Key on the exit code.
- An `office` command exits 75 (EX_TEMPFAIL) and prints `office: install is being rebuilt, retry in 5 s (<ExceptionType>: <module>)` on stderr, with no traceback, when the install is replaced as the command starts (for example during `uv tool install --force`). Retry the same command after a few seconds, because nothing ran. A failure whose origin is outside the office package (a dependency that fails to import) is not a rebuild: the command exits 1 and prints its cause with a reinstall hint, naming `uv tool install --force --editable <checkout>` for a checkout or `uv tool install --force git+https://github.com/Hikari9/auto-office` for a release. If a reinstall is already running, the hint says to retry after it finishes. A replacement that breaks a command after it has started still raises a traceback; check the run before retrying it. The root wake supervisor records one `office.reinstalled` event once the install is healthy again, and that event wakes the root to resume the run. The event waits for a fresh-process probe that imports the CLI and resolves the version. While the supervisor's ticks keep failing it retries with backoff, up to 30 s between ticks.
- Exit 5 prints a `question:` line (dispatch, pane, question, options, answer command). Decide planning, scope, ordering and
  test detail yourself: amend the contract first if the answer changes it, then `office answer <task|dispatch> <n>` (a number
  presses that option in a selection widget; `office prompt` types text, which a widget ignores) or
  `office answer <task|dispatch> -- "<text>"`. Take it to the user only when it hints at requirements, authority, or an
  irreversible or external action.
- `office status` makes one `herdr agent list` call and prints a `blocker:` line for a live pane herdr reports `blocked` with no
  recorded question. `office wait` records it; status records nothing.
- Root wake (#922) is on by default. `office resume` from a bound, verified Claude Herdr root pane arms it; `--wake-off` turns it
  off for the run and it stays off across later plain resumes; `office resume --auto-wake` re-arms it. `--auto-wake` is still accepted. Outside Herdr, or when Herdr cannot verify the pane, resume prints a notice
  and arms nothing. `office status` prints `wake: armed`, `wake: off`, `wake: unavailable (<reason>)` or `wake: not served (<reason>)` on every non-terminal run. `not served` means the run is armed but no wake supervisor serves it now (#1786).
  A turn that ends with work running and no wake armed is never woken, so run `office wait` in the background and end the turn on an
  event-dependent step. Status ends with `next: office wait` in that state. `office context` repeats this rule.
- **Outside Herdr, a Claude Code root can now be woken natively (#940):** `office install --only claude --item turn.stop`
  installs the managed `Stop` command hook with `asyncRewake: true` (Claude Code must load/approve this hook), alongside
  the existing session-start and prompt-submit hooks. After `office resume` inside a *verified Claude process*,
  the root's normal Stop event starts a background, one-per-run listener to the Office event ledger; when a new
  authoritative action arrives it exits **2**, providing a scoped system reminder to the **existing** idle Claude session.
  No Herdr pane, agent restart, synthetic user prompt or model polling is used. `office status` reports
  `wake: armed (Claude native Stop/asyncRewake; arms on next Claude Stop)` or `listener active`; `--wake-off`
  disarms both transports. If the hook is not installed, this is a detached shell, the session is not bound,
  or the caller is an executor/subagent, wake remains unavailable and `next: office wait` is the fallback.
  The listener ends on a new user prompt, session rebind, run closure or hook timeout (24 hours); a later Stop
  re-arms it. A terminal/closed Claude session cannot be reawakened. Check `office status` if a host disables hooks.
  Native exit 2 means *notification issued*, not action completed; the root must read `office context` and obey
  all permission/review gates. See [root-wake](root-wake.md) for the safety contract and manual fallback.
- Review gates past a bound are classified once per episode (#919). `office status`, `office wait` and the root-wake watchdog
  record each episode as an orchestrator event, which wakes an armed root. `office wait` exits 0 on `review.queued_too_long`
  and `review.closed_unread`, and exits 3 on `review.stalled`:
  - `review.queued_too_long`: a task review still queued past `OFFICE_REVIEW_QUEUED_S` (default 900). Task reviews only; plan
    reviews show on the plan review status line. A queue nothing drains (owner `queued`) gets `office revoke <task>`, then
    `office review <task>` on the same revision. A live or unknown job gets `office wait` first.
  - `review.stalled`: a running reviewer past `OFFICE_REVIEW_NO_PROGRESS_S` (default 900) or `OFFICE_REVIEW_WALL_S` (default 3600).
    Next: as the stall line says.
  - `review.closed_unread`: a review closed past `OFFICE_REVIEW_UNREAD_S` (default 900) whose verdict has not been shown to the
    orchestrator. Next: `office context`, then act on the verdict. Every status (the root's `office status`, `office resume`, the
    session-start hook, and an `office wait` wake) prints up to three unread closed verdicts as `verdict shown:` lines, or the
    episode line past the bound, and marks only those read. The rest print on a later status. `office context` marks nothing read.
  - A healthy running review emits nothing.
- An executor idle 60s without submitting (or whose process died) is a stall: `office wait` exits 3, and the stall line names the
  dispatch, any refused-submit reason, its `pane-tail.txt` and the next command. Fix the blocker, then
  `office prompt T2 -- "<message>"` or follow that command. A worker refused as lease-lost, superseded-dispatch or
  task-paused is done: never prompt it to retry.
- Check suites share a host-wide cap (`verification.check_concurrency`). A quota wall blocks the worker without a relaunch;
  rerun after the reset or with `--as`. A check or test-runner timeout while host load exceeds twice the CPU count is
  UNAVAILABLE, not a failure: `office resume`.
- A task `checks:` command must install what its tests import (e.g. `uv run --extra visual ...`). A suite that skips every test
  exits 5 and fails the gate.
- Never run commands inside a task worktree yourself: tools leave files (`uv run` writes `uv.lock`) and `office submit` then
  refuses them as out of scope. Reproduce a check in a scratch copy.

## Route audit retention (#1486)

`OFFICE_ROUTE_AUDIT_RETENTION_DAYS` (default 14, or `off`) sets how old a `route_audit` row gets before its `disclosure_json` is compacted. Compaction reuses the freed pages for later rows but does not shrink the database on disk (there is no VACUUM).

## Idle-only outcome QA (#904)

The orchestrator may sanity-check what executors returned against what the user asked for, but only in time it
would otherwise spend waiting. It never delays a run. Order of work, every time `office status` or `office wait`
returns:

1. **P0, unblock progress.** Dispatch ready tasks, answer raised questions within your authority, act on reviewer
   findings, failures, recoveries and amendments, and run any actionable `next:`.
2. **P1, required lifecycle.** Integration, required checks and reviews, verification, authorized landing, closeout.
3. **P2, idle-only QA.** Only when work is in flight and `next:` names no action: take one small slice. Compare the
   user's goal, the task's current acceptance criteria and contract with the executor's completion report and the
   evidence already recorded (status, summaries, check results, reviewer verdicts). Read a targeted part of the diff
   only when the evidence looks thin. Then re-check status before another slice; a new P0 or P1 item preempts QA.

What QA is not: a landing gate, a second code review, a test run, or a reason to dispatch an extra agent. It does
not approve the orchestrator's own work or bypass review authority. A concrete gap goes through the normal
mechanisms (`office amend`, `office rerun`, `office prompt`, or the report path). With no idle window, QA is skipped,
and a summary says so rather than claiming it ran. Keep it cheap: aim for about 3% of run tokens and stay under
5%. These are targets, not measured baselines.

## Planner eligibility (#1420)

The orchestrator plans by default. `office start --orchestrator <harness>/<model>@<effort>` declares its own route, and Office
decides from the canonical model and the effort alone (never the harness) whether that route is an accepted planner, before any
run exists: `hermes/anthropic:claude-opus-5-6@medium`, `hermes/claude-opus-5-6@medium` and `claude/opus@medium` are one model at
one effort. Accepted: a row of the run gear's `planner_preferred` table (catalog/executor-policy.yaml; XS and S read the M table,
greenfield the XL table) at that effort or higher; a model+effort in the user's planner preference (`office onboard --planner`,
`roles.planner.preferred_seed`, exact effort); or a model+effort allowed for the planner role (`office route allow ... --role
planner`, exact effort). A planner-role deny matching the orchestrator's model+effort removes it, even from the table.

- Listed: the orchestrator plans inline, nothing is asked, and `--planner dedicated` is refused (`planner-listed`, naming the match).
- Unlisted, no `--planner`: `planner-consent` refusal, no run, board card or plan directory. It names the orchestrator's model+effort and
  the accepted planners. Ask the user through the native question tool, then rerun with `--planner inline --quote "<words>"` or
  `--planner dedicated --quote "<words>"`. An unlisted model counts as unlisted with that reason.
- No `--orchestrator`: inline as before, with a notice to declare it; `--planner dedicated` still needs `--quote`.
- A gear preset's `dedicated_planner: true` is ignored with a notice.

Office's pick (#1459, `planner_eligibility.choose_planner`): with no `--planner` and a listed or undeclared orchestrator, Office
picks `dedicated` when the intake size (`--size-class`, else a sized `--gear`) is XL, or L whose goal signals 5+ tasks
(#1546): 5+ distinct issue references (`#12`, `owner/repo#12`; `MIN_DEDICATED_ISSUES`), or 5+ distinct numbered or bulleted
requirement lines (`MIN_DEDICATED_REQUIREMENTS`) across 2+ issue references (`MIN_REQUIREMENTS_ISSUES`); otherwise `inline`. An Office-picked dedicated is not
refused as `planner-listed`, and with no qualifying planner route it falls back to inline as before. An unlisted orchestrator still
gets `planner-consent`. `--planner` overrides the pick under the rules above. Gates record `planner_choice_by` (`office` or
`user`) and `planner_choice_reason`; `office start` and `office inspect run` print them.

Planner resume on amendment (#1459): a dedicated planner queued after an earlier one ended resumes that session through the
adapter's native resume form (the one `office rerun --resume` uses) when the last planner ended `success` with a recorded session
id, the route and model are unchanged, the adapter declares a resume form, a herdr or herdr-core pane can host it, its agent is
verifiably gone, and the session is under the `executor_context` rotation limit. The resumed brief carries only the delta: the
contract request, new answers, open plan-review findings and the PLAN.md path. Otherwise the planner starts fresh with the full
brief; past the rotation limit the fresh brief carries the executor-style handoff summary. Each later planner records
`planner.resumed` or `planner.fresh` with its reason, shown on its dispatch line by `office inspect task P1`.
`office amend <scope> --contract --fresh -- "<delta>"` forces a fresh session (on a live planner, its follow-up revision).

**Plan revisions and amendments (#1438).** The same rule holds for every later plan revision, not only the first plan. A run's
planner mode is frozen at start, so a contract amendment (`office amend ... --contract`), a plan-review RECHECK fix and the
follow-up revision after a planner ends each re-check the run's recorded orchestrator against its pinned config, the way intake
did. When the orchestrator's model and effort are accepted planners, it revises the plan itself: Office switches the run to
inline, seeds `.office/plans/<run>/PLAN.md` from the current plan, dispatches no planner, and `next:` names the PLAN.md to edit
before you rerun `office amend plan --contract`. A separate planner revises only for an orchestrator that is not listed, and
only because intake recorded the user's consent. A planner already running owns the revision it was briefed with; the request
queued behind it goes to the orchestrator when that planner ends. Office never queues a planner (`planner-eligible`) for a
revision an eligible orchestrator owns. A run started with `--planner dedicated` and no `--orchestrator` has nothing to check
(this is how run 854bfb2c kept dispatching planners for an eligible opus-medium orchestrator): each contract amendment says so,
and `amend.amend(..., orchestrator="<harness>/<model>@<effort>")` records the declaration and re-checks. A run pinned before
#1420 has no eligibility record and keeps its pinned mode.

The decision and the quote are recorded in the run's gates (`planner_eligibility`) and the `run.started` event, and `office inspect run`
prints them. `--quote` without `--planner` is a usage error.

## Planning inline

Start from the fetched remote default branch. For a PR-bound run, Office checks which branch origin advertises as its default,
then pins that branch for task PRs and its fetched commit for the run, even when local `origin/HEAD` or the checkout is stale.
It does not fetch or change refs: fetch first when newer upstream work is expected, or if start reports the branch has not been
fetched. An explicitly selected stale base still refuses. When origin cannot be reached, Office warns and pins the exact
cached origin branch and its commit together. Without a usable cached origin branch, start refuses a PR-bound run; restore
access and fetch first, or use `--no-prs` for a local run.

Run the four self-review lenses (`skills/office-submit`) over the plan and write what they surface into tasks' `accept:`
criteria. Plan the seams, not the internals: `scope:` is an ownership envelope (module or domain dirs plus their tests); name
exact files only where tasks collide or depend. Append-only registries several tasks touch (gate manifests, endpoint/grant lists,
policy maps, shared mocks) go under each task's `shared:`. Tasks that must land together share a `lane:`; lanes sharing an
outcome, a `converge:`; acceptance needing another lane's result, `accept_needs: T2`; a risky composition,
`integration_risk: high` (each adds one integrated review).

## Herdr agents

Inside Herdr, Office starts each dispatch as a real interactive agent in a pane beside yours and confirms the brief pointer
landed. A pane closes itself once its result is accepted, after saving `pane-final.txt`; a failed end keeps it open.
`office dismiss <T2|dispatch|--all>` closes kept panes; `OFFICE_KEEP_PANES=1` on `office dispatch` keeps them for debugging.

- A `launch` notice in `office status` means the pane agent never started (the dispatch ran headless) or the prompt never landed
  (re-prompt it). When startup fails before Herdr registers an agent, Office keeps the pane, snapshots its last screen, names
  recognized startup interstitials and prints the pane id.
- Before it types into a pane (the brief, `office prompt`, a review re-prompt) Office reads Herdr's own record of that pane: its cwd must be the
  dispatch's worktree, the agent kind must be the one the dispatch started, `herdr agent list` must name the dispatch's agent there, the
  reported session must match the recorded one, and no other dispatch may hold the pane's reservation. Each send re-checks the reservation
  under the pane lock, which is held for that one send only. Any mismatch sends nothing, starts no headless copy and prints
  `pane-mismatch: <why>; brief NOT sent`: read the pane, then `office revoke <task>`.
- opencode workers and reviewers get panes like every other harness with a Herdr kind: `opencode mini --model <slug>#<effort>` (a reviewer adds
  `--standalone --agent office-reviewer`, its per-dispatch permissions), labelled and identity-checked before the brief is sent. `mini` has no
  timeout of its own, so the pane watcher stops an opencode pane past `max_minutes` (60, or `OFFICE_WORKER_MAX_MINUTES`) as `timeout` and
  closes the pane, keeping `pane-final.txt`. A `Free usage limit reached` or `Rate limit exceeded` wall in the pane is classified from the pane
  tail like any pane agent's. Office reads opencode's session store (read-only) only to confirm the brief landed and to record the session id;
  a review is read from the reply file only. Without Herdr the headless `opencode run` form runs.
- `office revoke` restores a task to its accepted revision only when an amendment delivery alone demoted it. A task reopened for work still
  owed (open RECHECK or APPROVED-cleanup findings, a `restack:` pause, a hold for an amended dependency) stays reopened.
- Office presses Enter for a prompt left typed but unsubmitted. A notice saying it is still unsubmitted means
  `herdr pane send-keys <pane> Enter`, not a re-prompt, which would send it twice.
- To message a live worker or reviewer, run `office prompt <T2|dispatch> -- "<message>"`: it sends with `herdr agent prompt`,
  confirms it landed and presses Enter for one left typed. Never use `herdr pane run` or `pane send-text` on an agent pane;
  Claude takes their Enter as part of the paste and leaves the text unsubmitted.
- A headless worker (`process-fallback`, no pane) cannot be typed to: `office prompt` queues the message ("queued: ... runs
- **herdr and herdr-core are both detected.** Inside Herdr (`HERDR_ENV=1`) dispatches run exactly as above. Inside herdr-core (`HC_TERMINAL_ID` set, `hc` on PATH) Office opens one labelled hc terminal per dispatch (`office.run`, `office.dispatch`, and the `herdr.space` and `herdr.tab` of your own terminal so herdr-app shows it as a split beside you; a terminal with no `herdr.tab` label uses the tab `herdr-app ls` lists it in, else `adopt:tb:<address>`) that hosts the headless supervisor and tails its log; the dispatch records launcher `hc`, is tracked by the supervisor pid like a headless one (so `office prompt` queues, it cannot be typed to), and `--cli` or a native resume still needs a herdr session (a resume runs headless in the hc terminal). Closing or cancelling the run removes the run's hc terminals (label `office.run` only). The orchestrator's own terminal picks the backend and Office records it in the run's `launcher.json` (pane, or hc space and `herdr.tab`); a process belonging to one of the run's dispatches (`OFFICE_DISPATCH_ID` of this run: a worker's submit, a supervisor's relaunch) follows that record instead of its own terminal, and an orchestrator outside both runs detached. Runs from before the record follow their `herdr-tab.json` layout. `OFFICE_LAUNCHER=herdr|hc` applies only when the orchestrator's terminal names neither; `office doctor` reports hc. The core's PATH can be minimal, so Office passes PATH explicitly. An hc core started from a herdr pane passes that pane's `HERDR_ENV`/`HERDR_PANE_ID` to every terminal; inside its own hc terminal (the terminal's program is an ancestor of the office process) Office drops them, even when that pane is still open, and the hc terminal line unsets them, so the orchestrator is treated as hc; `office doctor` names the ignored pane.
  headless; it sees this on its next office command"). It is not an amendment and needs no ack. A headless fallback shows in
  `office status` and `office wait` as "runs headless (herdr fallback): <why>". A `rerun --resume` that falls back headless
  resumes the recorded session when the adapter declares `headless_resume_argv`, else it says it started fresh.
- Claude's "Allow external CLAUDE.md file imports?" dialog is named in that notice and never answered by Office;
  `office doctor` warns when CLAUDE.md imports files outside the repo.
- To relaunch by hand: `office revoke T1`, then `office dispatch T1 --external` (plus `--as` for another model); it prints the
  `herdr pane run`, `herdr agent start` and `herdr agent prompt` commands. A prompt has landed when the agent reports `working`
  or its pane shows a running turn. agy reads `idle` mid-turn: judge an agy pane by its footer and `git status`.

## Board card

A run shows on one display-only herdr-projects board card: the card rico-mode made (`OFFICE_BOARD_CARD`, or
`office start --card <id>`), else, with the board installed, a card Office adds itself (`--no-card` or
`office config board.card off` to skip it). Office updates it by itself after each command, job and wake tick: the
state line (intake, plan review, blocked with `answer in rico-mode`, executing with progress, merge-ready, done) and
a description with the plan, every route and fallback with its reason, and every review round with its findings.
Nothing about the work changes: answers to a blocked card still reach you through rico-mode, and you record them as
always (`office approve plan --quote`, `office amend ...`). `office card status` shows the link and the last error;
`office card sync` resends; `office card link <id>|--create` attaches one to a running run. Detail: `docs/board-card.md`.

## Review recovery, checks and stale dependents
- A reviewer that fails to launch or leaves no reply is retried by Office on the next eligible route, and a whole failed chain is re-dispatched
  once, so `UNAVAILABLE` reaches you only after that. A reviewer you revoke ends as `REVOKED`: no fallback runs and no route is excluded. Re-run
  it with `office review ...` or `office resume`. Reviewers launch asynchronously and hand back with `office review submit`.

- A review that returned no verdict (UNAVAILABLE, REVOKED, ATTENTION, INVALID_RESULT) blocks its gate with a runtime status, not a verdict. Re-run only
  that review of the same revision: `office review <T1|L-T1[:convergence|visual]> [--as <harness>/<model>[@effort] [--cli ARGV | --external]]`,
  `office rerun <task> --review-as <route>` or `office resume`. No executor starts and no round is spent. A pinned reviewer is kept unless `--as`
  re-pins it (checked against the reviewer role before any pin is written); without `--as` the next fallback route runs, and a re-run never
  resumes the earlier reviewer over a named or pinned route. A terminal run is refused.
- `office review L-T1:convergence|visual --report <file>` is the orchestrator reviewing a lane itself (visual: `--inspected <every screenshot>`);
  a v3.1 run takes `office review T1 --report <file>` for a task whose code review no reviewer answered (#326). Specialists come first. A v3.1
  task review is recorded degraded and non-independent and is never a waiver. Any of them is refused for the session that produced the work and
  inside a worker or reviewer dispatch.
- A failing task check is re-run on the revision's base commit. It is pre-existing only when it fails the same way there (same exit status and
  failures); never when its output names a changed file, when the revision changes no file, or on timeout. Under `convergence-v1` a pre-existing-only
  failure is a nonblocking note and the lane review still runs; on a v3.1 run the checks gate passes without cancelling code review, and a waiver of
  checks re-queues the reviews checks had cancelled.
- Re-accepting a task reopens its accepted dependents whose revision does not contain the new one: each is paused `restack: ...` and `office status`
  prints a rerun command supported by its stored session and adapter. If the original route is unavailable, inspect the route before selecting another.
  An amendment/redispatch reusing a task worktree restacks accepted dependencies before the executor starts (issue #696).
  If tracked WIP blocks restack, revoke the failed relaunch and run `office rerun <task> --fresh --stash-wip`:
  Office saves tracked/untracked WIP under its own `refs/office/wip/` ref (never the shared `refs/stash`), merges the dependency, and restores the WIP.
  A restoration conflict appends the WIP to `git stash list` and reports its immutable commit for recovery; the orchestrator must not run raw Git in the worktree.
  A conflicting restack leaves HEAD unchanged and tells the executor to merge every missing accepted dependency, resolve within its scope, and rerun checks.
  Integration refuses a stale composition with `INTEGRATION stale: <T> accepted on ... does not
  contain <dep> accepted on ...; restack <T> onto <dep>` instead of reporting a merge conflict.
- A multi-parent restack first selects the accepted dependency tips that contain the other parents. A dependency already merged
  by the worker still becomes the recorded scope-diff base. Shared-append verification uses that accepted base and skips paths the task never changed.

## Landing detail

- If the default branch moved after `office start`, run `office land --rebase` first: it re-composes the accepted work onto the new
  head and re-runs the run checks. When run checks fail and the default branch moved past the compose base, Office does this
  rebase itself once per new head.
  - A run that pinned `review.rebase_carry` (the default for new `convergence-v1` runs) carries the earlier approval when the
    patch is identical on the new base and the checks pass, and reviews only the difference while it is small (8 paths, 150
    changed lines). Otherwise the rebase gets the full review. A conflict moves the run onto the new base and reopens the first
    conflicting task for its executor; then rerun it as `next:` says.
  - Such a run also captures the screens of every lane with an approved visual review again. Screens with identical pixels need
    no reviewer unless their design reference changed; only the differing ones are reviewed. A blocked or signed-out capture never carries.
  - When a plan amendment removes a task, such a run takes that task's work out of the live tasks built on it, or has their
    executors do it, and reopens a task that still holds it.
  - A run without the pin (started before this release, or with `review.rebase_carry: false`) gets one full review of the
    rebase, and a conflict refuses and prints the steps to compose by hand.
  - Rules and limits: `docs/review-convergence.md` section 13.
- A run started with `--set review.repair_mode=lane` lands a repaired lane as one PR from its repair task, pinned to
  that head, and closes the lane's task PRs after it merges. Office refuses before any merge when the lane review does not
  cover the repair's commit, a task's commit is missing from it, or the PR head moved. It needs merge commits or squash
  merging; rebase-only repositories repair task by task. Rules and limits: `docs/review-convergence.md` section 8.
- At land, a pinned run merges a head GitHub's update-branch made only after Office proves the same patch, checks and screens
  on it (`approval-not-carried` otherwise, with nothing merged; `office land --rebase` decides it).
- A task PR GitHub reports `CONFLICTING`/`DIRTY` (a branch-policy refusal is not a conflict and is not recovered) gets one recovery attempt per
  land. Office fetches the default branch and the task branch, then proves all of: the remote head is one Office accepted, restacked or recovered; the
  PR merges with the default branch without conflicts; and folding every open task onto it gives the reviewed integration tree. Only then does it
  push a merge commit to the task branch (a force-with-lease on the head it read), wait for GitHub to see it and merge pinned to that commit. A
  moved branch, a conflict, a tree mismatch, a failed fetch or push, or git older than 2.38 (`merge-tree --write-tree`) refuses with the reason and
  the by-hand steps; a refusal pushes nothing, and a timed-out push is reported as unknown, not as nothing pushed. The `pr.recovered` event records the
  heads and base.
- Office rewrites only the block above the PR body's `<!-- office:pr ... -->` line; put criteria that report data below it.
- If GitHub access becomes available after a run started with `--no-prs`, ask the user to authorize
  `office amend options --prs --quote "<user's exact words>" --confirm` before switching. Office records a
  `run.options_amended` event, enables subsequent task PRs and queues PR sync for already accepted work.
  Disabling PRs after a PR exists, a sync job was queued, or an executor has live PR instructions is unsafe
  and refused; changing gear/base/review gates is not a supported live option amendment.
- With task PRs off (local, no GitHub, `--no-prs`), push the integration branch it names, open a PR with `Closes #<issue>`, and
  `office close --handoff <pr-url>`. `office close --abandon "<reason>"` stops early. Every close (landed, handoff or abandoned) ends with a worktree gc: Office removes the closing run's worktrees and checkouts in every end state (#1393). Work a merge proof does not cover (reachable from the default branch, a squash patch match, or a merged PR whose head is that commit; a landed run's own online commits count as superseded) is saved first: commits as a `.patch` plus a full `.diff`, tracked edits as a `.wip-*.diff`, all under the state home's `worktree-patches/`, and untracked or ignored files (minus regenerable caches such as `node_modules`, `.venv`, `dist`) under `worktree-patches/<run>/untracked/` (deploy checkouts keep every file under `deploy-artifacts/<run>/` as rollback output). Ignored output a tool can make again is left out by fixed names (`.trail/cache`, `graft`, `test-results`, `playwright-report`, `coverage`, `.nyc_output`, `.coverage`) and named with its size in the removal report; an environment or key file, a backup, a read-back, a receipt, a note or a Git repository inside such a folder saves the whole folder. Then the worktree is removed. Live runs, live agent processes, locked worktrees and any live Herdr pane's cwd are never touched. Local `office/<run>/*` branches are deleted only on a merge proof, and remote branches never are. The close-time pass over older runs has a time budget. `office gc [--dry-run] [--older-than DAYS] [--max-gb GB]` sweeps every finished run across repos, reading origin once per repository, and past the size cap removes the oldest finished runs' worktrees first. It also prints how much the saved copies, the data of runs finished over 30 days ago and the deploy output hold (`--dry-run` names the 10 biggest saved copies); these lines are a report, and nothing in those stores is deleted by age. `office install` installs a daily launchd job running `office gc --older-than 2 --max-gb 50` (`office gc --schedule install|remove|status`). `office update` and `office upgrade --apply` count leftover worktrees (finished at least 2 days ago, no live pane, no active run) and ask to prune them on a TTY (default Yes), or print the recommendation and command otherwise. A finished run whose repository is gone (its folder is missing from a parent that is still there, or it is no longer a Git repository) is counted in the `office gc` output rather than listed, unless a folder it still holds is listed; every sweep decides from disk again. Leftover folders Git does not register are one output line with their count and size, and `--verbose` names each path. `OFFICE_NO_AUTO_GC=1` turns the close-time pass off.
- After the compose-by-hand recovery for a blocked integration (for example a rebase conflict), `office close --handoff <pr-url>`
  closes the run when the ref is a pull or merge request: it records `integration_composed_by_hand` and settles the integration
  status and unapplied amendment deltas, which the refusal names. Other blockers (tasks not accepted, reviews running) still refuse (#729).
- If `office land` stops after the task PRs merge, retry it: recorded merges are skipped, default-branch verification resumes,
  and a recorded successful deploy is not repeated. After it succeeds, run `office close`.
- `office close --landed-externally <merged-pr-url>` also recovers squash merges. Without original-commit ancestry, Office requires
  the current accepted integration and review gates, a fresh fetch proving the supplied merge is on the pinned default branch, and
  either every task's owned PR merged with its accepted head or exact equality with the reviewed integration tree. Historical Office
  restack/recovery heads need the same independent tree proof. A different tree never qualifies through an unchecked path subset.
  Office re-runs the approved run and task checks on the merged commit, records their output and the proof in the archive receipt,
  and refuses if checks fail or the accepted work, requirements, or gates change. Squash proof is separate from commit ancestry;
  it creates no authorization and does not merge, deploy, or close the issue. If neither proof applies, ask the user and add
  `--quote "<words>"` only for their explicit confirmation that the PR landed this run's work.
- Deploys run in a fresh checkout of the landed commit. Each deploy and verify step reports its cwd (`deploy ok: <cmd> (cwd <path>)`),
  and a failure names the same cwd, so a path a command expects is checked against that checkout.
- Before removing a deploy checkout, Office copies and verifies all untracked and ignored output into a private
  `deploy-artifacts/<run>/<checkout>-<id>/` archive under the state home. The deploy log, close output and archive receipt name it;
  `manifest.json` maps the original checkout paths to files, hashes, modes and symlink targets. Links are copied without following
  them. These archives survive `office prune`; retain them for your rollback policy. An archive failure keeps the checkout and
  refuses cleanup. `office close` also preserves output left by an interrupted deployment before becoming terminal.
- `office land --detect` warns when a deploy command names a repo path the fresh checkout lacks (gitignored or untracked, e.g. `.env`
  or `myaccount/.env` passed to a sourced script). Fix it by listing the path under `deploy.env_files` in the config: Office copies each
  listed file into the deploy checkout with its mode preserved, never stages or commits it, and refuses an entry outside the repo.

## Root context snapshot

To start from an existing PR branch without creating task PRs, run
`office start "<goal>" --no-prs --base <pr-branch>`. Office pins that ref's commit;
the branch must be available in the caller's checkout. Without `--no-prs`, the
run base must be safe for task PRs targeting the tracked default branch.

`office start` resolves the base and pins configuration from the caller's checkout, then records the durable repository root
identified by the shared Git directory. A removable linked caller such as `.claude/worktrees/agent-*` is not the run's Git cwd.
Inline plan drafts live under the recorded root; use the path printed by `start` and `status` when operating from a linked checkout.
Dedicated planners continue to author their drafts in their own dispatch worktrees.
For a linked caller with a separate external Git directory, that common directory is the durable Git anchor; inline drafts live
there too. A primary checkout using `--separate-git-dir` keeps its actual working root. Pinned configuration does not change when
the durable root has different config files; status reports the difference without assuming anyone edited the files.

When an older run's recorded repository disappears, `office status`, `wait` and `resume` recover to the primary/shared-Git root
only after proving it has the recorded common Git directory. The base, pinned policy and review records stay unchanged, and a
`run.repository_reanchored` event records the old and new paths. If no such root is available, `repository-unavailable` names the
missing path and tells you to restore it before `office resume`. Unsubmitted edits in a deleted caller checkout cannot be recovered
from Office; submitted plans and revisions remain in the run's authority and evidence.

A capture whose Playwright browser executable is missing reports `CAPTURE_BLOCKED` immediately, with no visual verdict or review
round spent. Follow its printed command to install the matching browser, verify with `office doctor`, then `office resume` to
capture again. The required screenshots still block landing; changing reviewers or amending the visual contract does not install
the browser. Browser installation and a live capture remain host-dependent verification, never inferred from a synthetic test.

A capture that lands on a sign-in wall (a sign-in route such as /login, /signin or /auth, or a visible password field) or on a blank
page (a near-uniform screenshot) is never COMPARABLE. It is retried with exponential backoff (`visual.capture_attempts`, default 3;
`visual.backoff_base_seconds`, default 2), each attempt is recorded in the capture receipt, and a wall that outlasts the retries reports
`INVALID_COMPARISON` with reason `auth_wall` or `blank` and no further blind recapture. To capture a signed-in page, set
`visual.storage_state` (or `OFFICE_VISUAL_STORAGE_STATE`, which wins) to a Playwright storage-state JSON for a test persona: a path
from the repo, absolute, or with `~` and `$VAR`. Office loads it into the candidate browser context only; a missing, unreadable or
invalid file reports `CAPTURE_BLOCKED`, and the receipt keeps a path digest, never the file. Office never types a password: a
`type` step into a password field is refused at plan submit and at capture. Every visual gate also records whether a visual reviewer
launched, and if not why (`auth_wall`, `blank`, `storage_state`, `capture_blocked`, `route_denied`, `no_vision_proof`, `quota_reserve`, `no_route`),
as a `visual_reviewer_launched` or `visual_reviewer_not_launched` evidence row (`office inspect evidence <gate>`); a visual waiver
states that reason.

`office context [--json] [--since SEQ]` prints a bounded, read-only snapshot of the run for a root that restarted or compacted: goal,
requirements and plan versions with hashes, open tasks, pending gates, blocking findings, recent amendments and authorizations,
referenced evidence with its hash status, the `next:` action, and the event cursor (`--since` lists up to 20 later events). It is
assembled from the Office database on each call and writes nothing; `office status` stays the lean default. Every `stale:` line is a reference
that no longer matches: a PLAN.md draft that differs from the stored plan, evidence that is missing or re-hashes differently, a run
pinned to another release line, or state that changed while the snapshot was read (rerun it).

## Orchestrator economics (opt-in)

Usage collection is off by default (`economics.collect: false`); while off nothing reads session logs or writes usage rows,
and `office inspect economics` says collection is disabled. `office config economics.collect true` opts in, then
`office economics ingest` (on demand, never from a hook) reads the token/cache usage each harness recorded in its own transcripts
for this run's dispatches and the bound root session into the database table `usage_events`. Root-session turns outside the run's binding
window are stored as `outside` and excluded. Input, output, cache-read and cache-write tokens are separate; a field the harness did
not report is unknown, never 0. Codex input includes its cached input, which is subtracted once. Transcript cost is `unknown`
(no price table); `--file <jsonl>` imports normalized rows with `cost_kind` actual, estimated-nominal, quota or unknown.
`office inspect economics` shows usage by role and phase, cache share, cold resumes (only a resumed dispatch whose first measured
turn wrote cache and read none; a long gap alone is not evidence), and coverage. `office config economics.collect false` stops it.

## Bug reports

Reporting an Office defect is the orchestrator's job, not the runtime's. The runtime prints a non-blocking `bug?:` line when an outcome looks
like a defect, and `office self-improve` prints the workflow plus the run's current `bug?:` signals. It starts nothing and records nothing. Follow `skills/auto-self-improve/SKILL.md`: dedupe, sanitize, then `gh issue create` on Hikari9/auto-office,
directly or through a cheap read-only subagent. Issues only; never fix the bug or open a PR as part of it.

## Historical material

Everything under `references/OFFICE-SKILLS-V3-*.md`, `docs/v3-*.md` and the 3.0 spokes (`skills/auto-planning`,
`auto-execution`, `auto-review`, `auto-verification`, `auto-loop`) is 3.0-era reference. It explains where rules came from. It is
not operational policy for 3.1+ runs, which follow `office status` and `docs/review-convergence.md`.

## Shadow delegation and efficiency inspection (#502)

Every dispatch of multiple tasks now writes a compact `delegation.shadow` **operational decision event** to the existing run event ledger before fan-out. It compares direct task dependencies and ownership-envelope overlap, records the actual serial/parallel request and proposed independent/cohesive strategy, and explicitly says when full-run economics or cache policy are unknown. This event does not change dispatch order, inline/delegated execution rules, routing, protected work, user overrides or review. It is not a model-use or token collector, and requires no additional hook I/O.

`office inspect efficiency` reads observed Office-attributed usage and recent shadow events on demand. Economics collection remains opt-in and off by default (`economics.collect: false`); neither this command nor shadow dispatch reads transcripts, scans sessions, estimates billed dollars or enables telemetry. A root percentage is the share **of observed token components**, never proof of entire-run cost. Missing fields, outside-Office turns, actual USD, nominal estimates and subscription quota remain distinct. Unknown review/rework/admin costs are not silently zero.

For controlled comparisons, `python eval/v31/compare_economics.py cases.json` accepts a JSON array with matched `pair_id` and `arm` (`baseline` or `treatment`), identical `task_shape`, `harness` and `billing_mode`, `verified_completion: true`, non-negative `integrated_defects`, measured values in `metrics`, and explicitly verified `complete_metrics`. Metrics are withheld unless both arms complete; reported actual USD comparisons require API billing and `cost_kind: actual`. It needs at least three complete, matched pairs with non-worse verified defects before identifying an improvement as claim-ready. **No real matched run dataset has been supplied in #502; no efficiency improvement is claimed yet.**

## Claude executor permission mode

`claude.executor_permission_mode` (user config only, default `bypass`) picks how a Claude executor is
allowed to act. `bypass` launches the claude adapter's worker form with
`--permission-mode bypassPermissions`, as before. `auto` launches the worker's headless and pane forms with
`--permission-mode auto`, so Claude Code's auto-mode classifier reviews each tool call. Office swaps the
flag when it builds the argv at launch, so the seed adapter and run pins are unchanged, and the setting
takes effect on the next launch. Claude reviewer and vision forms (`dontAsk`) and every other harness ignore
it. A repo config or `--set` value is ignored with a warning. Enable it with
`office config --user claude.executor_permission_mode auto`.

Classifier denials: the supervisor reads the Claude executor's session transcript (and its subagent
transcripts; the headless log when no transcript is found) every 15 seconds. A tool result that starts
with `Permission for this action was denied by the Claude Code auto mode classifier` is a denial; a
`gave no verdict` result is not. Each distinct denial becomes the `blocked-by-classifier` outcome: an
`executor.classifier_denied` event with the denied action and reason, and a raise on the
`office raise --kind blocker` path. The task is blocked, `office status` lists it, `office wait` exits 5
and an armed root wake fires. The line names the task, the action and the reason. Answer with
`office answer <task>` (a narrower path or an approval), or reroute the task. The same denial on the same
dispatch is raised once.

## Executor context cap (#939)

The per-executor cap is separate from the orchestrator's ctx-high notice. Pinned
`executor_context.enabled` (default true) and `executor_context.threshold_tokens`
(default 200000; 0 disables) live in `config/config.default.yaml` and ordinary run config.
An invalid threshold falls back to 200000 and `office status` says so.

Measurement: the supervisor checks attributable Claude and Codex session transcripts every
15 seconds while the executor runs. Claude
uses the last assistant message's input plus cached-input usage, excluding sidechains. Codex
uses the last turn's input and output count, never cumulative lifetime totals. Unobserved or
unsupported harnesses are not guessed and cannot claim an enforced cap.

Signal: crossing the cap writes one `executor.context_cap` event (which wakes the root) and a
`signaled` marker on the executor dispatch. Office takes no other action. The marker clears when
the session drops below the cap; the next crossing is a new episode.

Decisions (the root's only way to act):

- `office executor-context <task> rotate`: refused when rotation is disabled for the task, the
  task has no live executor, the live writer changed while the snapshot was taken, or a rotation is
  already requested. An executor session (`OFFICE_DISPATCH_ID` set) is always refused. One transaction writes a
  `requested` handoff snapshot (task state, worktree HEAD, git status and diff stat, existing
  task commits as evidence to verify, remaining ACCEPT items, open findings) and enqueues a
  deduplicated `rotate_executor` job. The snapshot never asserts completion. A private copy is
  at the run's `dispatches/<old-id>/context-handoff.json` (0600).
- `office executor-context <task> continue`: acknowledges a `signaled` marker. Refused when no
  signal is pending.
- `office executor-context <task> threshold <tokens>`: records a per-task cap as an
  `executor.threshold` event. Whole tokens only; 0 disables rotation for the task.
- Repo-wide: `office config --repo executor_context.threshold_tokens <tokens>`. A running run
  keeps the policy it pinned at start, so use the task form for the current run.

Opt-outs: `executor_context.threshold_tokens: 0` or `executor_context.enabled: false` disables
the signal and rotation. `enabled: false` also overrides a per-task threshold.

If a requested rotation cannot proceed (the task moved, or the executor submitted), its handoff
becomes `skipped` with an `executor.rotate_skipped` event, which wakes the root; decide again.

The rotation job stops the old executor's process tree and verifies it has exited before it
creates a fresh dispatch on the same task, branch and worktree. The replacement brief carries the
handoff. Dependency restacking is skipped so uncommitted WIP stays put. The exhausted session is
never resumed, and the stop is not counted as a route failure or a retry. If the stop cannot be
verified, the task is blocked with a visible reason and no replacement launches. A submitted or
superseded executor is not restarted.

`office status` shows the pending signal and each requested, restarted, or blocked handoff. `--json`
exposes them as `executor_handoffs`. The DB row is authoritative; the file is a projection, and a
file-write failure never causes a second launch.
