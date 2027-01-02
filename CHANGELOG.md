# Changelog

One line or short list per version, newest first. The version itself lives only in `src/office/_version.py` (see `AGENTS.md`).

## 3.67.1

- A contract amendment that widens one task's scope no longer reopens an accepted task only because the added paths meet its scope (#1556). Before, an accepted task reopened when a later task that builds on it gained one of its test files, and `office revoke` did not restore it. `office revoke` now looks only at changes to the task itself and to the tasks it builds on, and it restores a task that several amendments in a row demoted. A task built on the amended one still reopens, and a task still being worked on is still told about the overlap.

## 3.67.0

- A task that lists folders can count as frontend (#1879). Each declared entry has one vote. A folder votes frontend when at least 60% of its code files at the run's base commit are screen files or the JavaScript and TypeScript beside them, so the hooks and models of components count with them. Tests and fixtures are left out, and a folder without code has no vote. Before, folders were ignored, so most screen tasks got the ordinary M or L list. The plan format and planner guidance now ask for `domain: ui` on a task that mainly changes what people see, and `office inspect plan` says per S, M and L task whether it counts as frontend and why. Floors, allows, denies, lists and order are unchanged. Runs started before this release keep the old rule.

## 3.66.1

- The revert-and-fail proof of `office preflight` runs a named JavaScript test with the task's `node --test` check that selects it, also beside a pytest check (#1878). Before, every named test ran with the pytest command, which cannot load a `.mjs` file, so the task could not submit. `.mjs` and `.cjs` now count as source files: a changed one is reverted, and a fix in one the task adds gets the stated exemption. A file that cannot load, a missing file or an empty run never counts as the test failure. When no check can run the named test, the refusal says so and lists the options. A task whose only checks are `node --test` is now proven too; before it was exempt.

## 3.66.0

- A saved copy of a removed worktree leaves out output a tool can make again (#1848): `.trail/cache`, `graft`, `test-results`, `playwright-report`, `coverage`, `.nyc_output` and `.coverage`, by these fixed names and only when ignored. Each removal report names what was left out with its size. If an environment or key file, a backup, a read-back, a receipt, a note or a Git repository is inside such a folder, the whole folder is saved; `coverage` was skipped without that look before. Deploy checkouts keep every file as before. `office gc` also prints the count, size and oldest date of the saved copies, of the data of runs finished over 30 days ago and of the deploy output, and `--dry-run` names the 10 biggest saved copies. This is a report only: nothing is deleted by age.

## 3.65.0

- `office worktree check <path>...` and `office worktree remove <path> [--apply]` work on any linked Git worktree, not only those of a run (#1848). `check` changes nothing and says remove, save-then-remove or keep, with every reason. `remove --apply` saves unpushed commits and ignored files first, checks again, and runs `git worktree remove` without `--force`: what Git refuses stays and is named. `office close`, also with `--abandon`, prints leftover folders that Git does not register as one line with their count and size; `--json` still lists each one.

## 3.64.0

- Plan, code and integration reviewers have no minimum benchmark score. The preferred order (Luna high, then Opus low) and the role denies decide who reviews, so new releases can review before they are scored. Executor minimums are unchanged. Integration review now denies by name the routes that only the old minimum kept out: Opus 5.6 above low, Sonnet 5.6, Sol 6.2 and Neon. A user config can still set its own minimum in `roles.<role>.floor.min_benchmark_index`.

## 3.63.1

- `XDG_CONFIG_HOME` moves the user settings file (#1862). The file is `OFFICE_USER_CONFIG`, else `$XDG_CONFIG_HOME/auto-office/config.yaml`, else `~/.config/auto-office/config.yaml`; an empty variable counts as unset, and the files beside it (adapters, `catalog.yaml`, `cli-runtimes.tsv`, `override.key`) follow it. Nothing is copied or moved: when an older `~/.config` settings file is left unread, `office doctor` and the commands that write settings name it and how to keep it with `OFFICE_USER_CONFIG`. The settings writes print the path of the file they changed, and a repository write names the repo file. Messages that name the settings file give its resolved path. The supervisor scan test records only the supervisor's own sleeps.

## 3.63.0

- Reviews follow the newest released Opus and Luna. The newest Opus at low and Luna at high now pass the plan, code and integration reviewer benchmark floor with no user allow, and a reviewer allow can name a family as `<harness>/<alias>-latest@<effort>` (for example `claude/opus-latest@low`). `<model>@latest` is refused, and the shipped Luna reviewer rules now bind every Luna generation.

## 3.62.3

- Remove reviewer Python caches after dispatches and finished runs, including during garbage collection (#1848). A spent budget, a gc running beside it, an age limit, a declined cleanup or a completed prune no longer keeps a finished run's cache.

## 3.62.2

- `office gc` no longer repeats a finished run whose repository is gone (its folder is missing from a parent that is still there, or it is no longer a Git repository) as a discovery failure on every pass (#1848). It is counted in one line instead. A folder such a run still holds is listed with its reason. Each sweep decides from disk again, so a repository that returns is swept as before. Leftover folders Git does not register are one line with their count and size; `--verbose` and `--json` still name each path.

## 3.62.1

- The agy quota probe reads the Gemini weekly limit again (#1850). It takes both windows from `agy usage --json` and reports the lower one; before, it showed the 5-hour number as the tightest. Each family names its source, and a number without a weekly window says so. A stalled Google endpoint no longer holds back an answer agy already gave.

## 3.62.0

- Frontend-heavy building tasks have their own order at M and L (#1852). M: Gemini Helium high, then Sonnet 5.6 high. L: Opus 5.6 low, then Gemini 4 Neon high, with quota weighed between them, then Sonnet 5.6 high. Every other L task starts on Sonnet 5.6 high, also with high integration risk or a migration; Opus medium no longer leads. `routing.frontend_gemini: false` switches it off, also for open runs.

## 3.61.19

- A route's record names the true reason it did not get the task (#1851). `not-in-catalog` is used only for a route the catalog does not have; a relaunch keeps the ranking that chose its route. At M and L the slate has four places again, so a route of another model stays a fallback behind the Sonnet routes; the first choice does not change. A Hydrogen or Helium refusal says when the last receipt is for an older agy version.

## 3.61.17

- The route readiness check reads the Codex banner also when codex 0.179.0 prints its two startup lines before it: the stdin line and the timestamped error that the skills scan reached its limit (#1845). Any other text before the banner still proves nothing. A Codex failure stored with the old message no longer blocks a new check for 7 days.

## 3.61.16

- The remaining outdated places in `AGENTS.md`, `CLAUDE.md`, the CLI architecture page, the execution skill and the plugin description match the code again. The web settings page says `quota.*` and `roles.*` apply to future runs, because a run pins them at its start, and names the routing keys that are read live.

## 3.61.15

- `office answer` and `office prompt` no longer report a prompt as held when Claude has answered it and still shows it above its empty prompt box (#1759). The raise is then closed and its task goes on. Text that is still in the box, queued, in a dialog, or on screen before stays held.

## 3.61.14

- A review verdict that `office status` has shown stays read (#1539). A later event of the run brought it back as unread, again and again. A lane review is named by its lane and no longer called the plan's. A lane that waits for the answer to a defect report no longer logs that its composition was re-queued on every pass (#1682).

## 3.61.13

- `office preflight` no longer asks for a merge that is already committed when a restack had a conflict (#1756). A repair the self-review ledger needs in round one, such as a platform lens skipped although `package.json` changed, is no longer called a spent round cap (#1732). It is refused and reported as before, and the brief now names the files for which the lens cannot be skipped.

## 3.61.12

- `next:` names the move that works. A submitted task that needs a restack is named even while a later task waits for it (#1497); it said "no action", and nobody was woken. Repairs of a stacked lane are offered from the bottom of the stack (#1485). After the round cap no waiver is offered for work accepted since the last review, because the runtime refuses it (#1403).

## 3.61.11

- The approval comment `office land` posts on a PR says when the review was a degraded one and no longer calls it the independent review (#1762). The commit status was already right.

## 3.61.10

- A review reply that marks one finding both resolved and blocking goes back to the reviewer with a message that says how to write it (#1622). Office recorded it as an open blocking finding, which only the user could dismiss. Office still never clears a finding by itself.

## 3.61.9

- An executor brief carries the `interfaces:` its task declares, those of the tasks it builds on, and the prose of its own plan block (#1750, #1381). The brief called declared interfaces fixed but never showed them. Plan submit warns about text that reaches no executor: lines under Requirements that are no field, and sections Office does not read.

## 3.61.8

- A plan is refused when a scope entry escapes its brackets (#1752) or a visual `wait` names a time (#1671), and the message says how to write it. Both were accepted and failed later: the scope never matched its file, and the screenshot showed the page before it had loaded. An accepted plan that already has such a scope entry keeps it, as a warning.

## 3.61.7

- `office submit` reads changed file names whole (#1447, #1515). It split a name at its spaces and saw the quoted form git prints for non-ASCII letters, so a file inside the scope was refused as outside it. The opposite is closed too: one file named like two owned files no longer passes as those two.

## 3.61.6

- A database lock another command holds too long is a plain `lock-busy` refusal with a `next:` line, no longer a traceback (#1746). When only the follow-up is blocked, starting queued jobs or storing the plan diagram, the command says what it recorded and succeeds. It used to end with "nothing was written" after its change was saved, so a retry could do it twice.

## 3.61.5

- A task keeps every `checks:` line of its plan block (#1666). Only the last line counted, so an earlier check never ran and nothing said so. Checks of a task joined with commas on one line are refused with a message, because the shell runs them as one command (#1715). It is a warning when no known check program follows the comma, for a run-level check, and for a check the accepted plan already had.

## 3.61.4

- The test for a runner timeout in the checks on merged main no longer depends on how busy the machine is. A second test covers the same timeout on a loaded machine. Tests only, no change in behavior.

## 3.61.3

- The README and the docs it links to match the code again. They now say how run storage is chosen between SQLite and Postgres and how to move it, and they correct outdated commands, options, defaults, routing examples, hooks, version pinning, and cleanup, review and landing rules. Docs only, no change in behavior.

## 3.61.2

- `office gc` compares the size with the cap and says when it is still over, by how much, and how much of it unfinished runs hold (#1824). It said "under cap" whenever it had removed nothing. Past the cap it no longer sweeps and counts the same run twice. The rows `office doctor --probe-vision` records are not listed as runs with a missing close receipt, and a run that does miss it is named with its end reason. A file that is not UTF-8 no longer stops the cleanup of its run, and saved patches keep the exact bytes and line endings.

## 3.61.1

- `office close` leaves older finished runs to an `office gc` or another close that already sweeps them, and says so in one line (#1823). It still cleans up its own run. When a `gc` starts in the middle, the close stops before its next run. A `gc` that died does not hold later closes back.

## 3.61.0

- An approved combined version counts as the review of each PR in it. `office land` now sets the commit status `independent-review` on a PR head when an independent review approved that head or a combined version that contains that exact commit. A commit added to the PR after the approval is not covered and gets no status. Waived and degraded reviews still set none.

## 3.60.0

- `office land` sets the commit status `independent-review` on a PR head before it merges, but only when the commit an independent review approved is that head itself. A review of a composed commit that contains the head sets no status, nor does a waived, degraded or carried one, and land says why. When the repository requires the status, such a merge is refused with `review-status-missing`: review that exact head, set the status, then land again. `AGENTS.md` states the rule for work outside Office.

## 3.59.26

- A lane that conflicted while Office composed it no longer sends `office waive` and `office decide` to each other (#1533). Status and both refusals name what resolves it: the conflicting task. Nothing can be waived there, because no commit was reviewed.

## 3.59.25

- `office rerun P1 --fresh` relaunches a planner whose session ended while a contract amendment waited for it (#1540). `office dispatch P1` and `office rerun P1` pointed at each other, so the run could not go on.

## 3.59.24

- `office amend` refuses to remove a task whose executor is still running, and to add a removed task back while its old executor lives (#1310). The refusal names `office revoke`. When a separate planner's revision removes such a task, Office says that the executor still runs. Such a revision cannot add the task back while that executor lives.

## 3.59.23

- An amendment no longer opens an executor for a task or run held with `office queue pause` (#1755). The amendment waits, the output says so, and `office rerun` is refused until `office queue resume`, as `office dispatch` already is.

## 3.59.22

- An amendment queued for a task that a later plan removed no longer blocks `office land` and `office close` (#1709).

## 3.59.21

- Acknowledging amendments out of order no longer lowers the plan version a session has applied (#1477). A task could stay "submitted" with no review and no next step.

## 3.59.20

- `office rerun --fresh --stash-wip` keeps new files that were added with `git add -N` (#1661), also when a name looks like a Git pattern. They used to be deleted without a word.

## 3.59.19

- **A refusal that now can pass:** `office land` no longer blocks on a run check that fails on the merged default branch exactly as it did before the run's first merge (#1517). The proof is the one integration already uses, run again in the same land against the commit just before the first merge, and at least one other run check must pass. The check is shown as "pre-existing, not green" by land, in status, at close and on the PR, never as passed. A PR comment that could not be posted is tried again by the next land and at close. A new or changed failure, a timeout, a missing program or an empty output still blocks. For a run whose merges an older Office made, the commit is used only when GitHub's merge commits prove it.

## 3.59.18

- `office land` checks before the first merge that every open task PR still merges with a default branch that moved during the run (#1624). On a conflict nothing is merged and `office land --rebase` works.

## 3.59.17

- Run checks on the merged default branch use the run's own check limit (#1659). A check that does not finish gives a refusal that says so and can be resumed with `office land`, instead of a crash after the merge.

## 3.59.16

- The user can waive a lane whose RECHECK reopened its task (#1541). The waiver takes back the repairs that have not started, as `office waive` does. The verdict stays RECHECK. A waiver of one review alone does not take back the other review's repairs, and the refusal names the way on.

## 3.59.15

- A contract revision lands while the task it paused still has a live session (#1543). A changed task that needs that session's files waits for it instead of blocking the revision. When two live sessions would share a file, the refusal names a step that can be done.

## 3.59.14

- The text of an amendment made before a task's first dispatch is in every brief of that task (#1792). Before, it was stored and shown to nobody. `office amend` says when the first brief carries it. Requirements changes reach tasks that have not started in the same way.

## 3.59.13

- A test run that is stopped or killed no longer leaves its throwaway Postgres server running (#1745). A small guard process per server stops it when the test process is gone, and touches only the server it was started for.

## 3.59.12

- After `office update` an old wake supervisor hands its runs to the new install and leaves (#1803). It used to keep them on its old code until they ended. `office update` no longer deletes an install that a process still runs from.

## 3.59.11

- Pictures that a lane repair captured reach the visual reviewer of the next round (#1804). Before, only the pictures of the lane's own tasks did, so a finding that asked for a picture could not be repaired.

## 3.59.10

- Approved pictures that a task's acceptance names by path are copied into the visual reviewer's evidence folder (#1800). The reviewer could not open them when they were anywhere else. Pictures that cannot be found are named to the reviewer and in an event. A gate that ends "not comparable" repeats the reviewer's own reason.

## 3.59.9

- A lane repair no longer judges by an acceptance that an amendment replaced (#1799). A finding raised before the acceptance of its task changed says so in the repair's work list and in the next briefs, and stays open. Review briefs show the findings a repair works on as work, not as acceptance rules.

## 3.59.8

- `office resume` no longer says a lane is running when its composed build was refused and nothing that decides the refusal has changed (#1658). The block and its exact fix stay in `next:` until the run-level checks or the lane's work change; then resume composes again.

## 3.59.7

- A root whose turn ended while a background agent still runs gets its wake (#1748). Herdr reports such a pane as `working`; Office now reads the pane and delivers when Claude Code says it only waits for background agents, the prompt box is empty and no turn can be interrupted. A running turn or unsent text still holds the wake.

## 3.59.6

- The lane review brief names the run-level checks that Office still runs after the review (#1757), so a reviewer does not block on a result that can only come later. Integration still has to pass them before anything lands.

## 3.59.5

- When a task merged a newer default branch, its reviewers no longer get the default branch's own changes as the task's work (#1751). The diff starts at the merged default-branch commit, which Office confirms on the remote; conflict resolutions and everything else that differs from that branch stay in it, and the brief lists the files that came with the merge.

## 3.59.4

- A second integration job of an accepted run no longer repeats the whole suite (#1761). Office skips it only when the accepted revisions, the base, the commit and tree, the install step and every check command are the same as the accepted ones; anything else runs again.

## 3.59.3

- `office queue pause --run` now holds the composed lane build too, and a build or check that dies while the run is paused is retried only after `office queue resume` (#1710, #1761). The command names a build or check that already runs and goes on. `office status` says that the pause is what the run waits for. Before, a lane built as soon as its last task was accepted, paused or not.

## 3.59.2

- Removing a task from the plan queues the integration check when the lanes left are already approved (#1767). `office status` no longer says a check is running when no job is queued, and `office resume` queues the missing one, so a run that is already stuck can land. A removal no longer starts the integration check before every remaining lane converged.

## 3.59.1

- A task that a refused background job blocks now shows what the refusal says to do next (#1781). `office status` prints the refusal's next step in full after the shortened reason, for every job kind, and the `job.failed` event keeps it. Before, only the reason was recorded, so the task was blocked with no recovery command.

## 3.59.0

- A run started with an empty `worktree.setup` can now recover (#1754). `office resume` takes the value the repo's config files state now, before it retries a blocked lane, and records the old and new value as `run.setup_applied`; accepted tasks and finished reviews stay. The build block message, the plan format and `office submit --help` say the Next.js build must be its own check item, and a build that fails for a missing program with an empty `worktree.setup` says so instead of "check command not found".

## 3.58.3

- A lane review can no longer approve past a blocking finding of an Office subagent audit without saying so (#1789). The reviewer answers each one by code: it repeats it as a finding or retracts it with evidence. An `APPROVED` that leaves one out is asked again and then recorded as no verdict, and `office status` names the open codes and the next command; a `RECHECK` that leaves one out keeps it blocking. `office inspect convergence` shows every answer. Before, the audits were only text in the reviewer's brief, and an audit that was reused lost its findings.

## 3.58.2

- An upgrade that replaces the install at the same path no longer stops root wakes (#1786). The running wake supervisor sees that its install changed, finishes the ticks in flight, starts its successor on the new version and exits; the successor reads on from the saved cursors. `office status` prints `wake: not served (<reason>)` instead of `wake: armed` when no supervisor serves the run, and then sends the root to `office wait`.

## 3.58.1

- In lane repair mode, an ordinary amendment that changes only the checks of a repaired lane's task now reaches the repair (#1784). A repair that already submitted runs the new checks on its own commit and reopens only when one fails; a repair still being worked on is told. Before, a new check ran only on the task's commit from before the repair. Task repair mode is unchanged.

## 3.58.0

- A lane review RECHECK can be repaired on the composed lane branch instead of task by task (#1719). Start a run with `--set review.repair_mode=lane`: the lane's tasks stay accepted, one repair task takes every blocking finding, the resumed reviewer reads only the change since the commit it judged (the whole lane when the run was moved onto a newer default branch between the two compositions or the earlier base is unknown; the moved-base difference review is unchanged), and the lane lands as one PR pinned to the repaired head. The default stays `task`, and runs already started do not change. A repository that only merges by rebase keeps repairing task by task. GitHub's branch protection, merge queue, head-pin enforcement, marking of the task PRs and update-branch on a lane PR are not proven by the tests. Rules: `docs/review-convergence.md` section 8.

## 3.57.0

- Gemini Helium is admitted to Hydrogen's three reviewer roles (`code_reviewer` and `plan_reviewer` at `high`, `visual_reviewer` at `low`) behind the same exact-allow and fresh-probe gate, with no automatic reviewer discovery (#1774). `integration_reviewer`, `worker`, `planner`, `xhigh` and XL execution remain hard denies. Hydrogen stays unchanged as the way back. Because `adapters/seed/agy.yaml`'s `reviewer.routes` gains `gemini-helium-high@high`, the `agy` adapter hash changes and every `agy` exact probe and vision proof must be rerun after installing.

## 3.55.2

- Test-only updates align outdated tests with current behavior (#1776, #1777, #1705).

## 3.55.1

- A plan revision with its own review ends the reviews of the revisions before it (#1764). An XL run used to start every remaining audit of every older revision, so five quick revisions could launch thirty reviewers. An older review whose lead has not launched now goes stale at once, a running reviewer is left to finish, and a failed one gets no other route. An older lead that answers while a newer revision's audits run can no longer make one of those audits the plan verdict. `office status` names the audit that is running instead of "no reviewer running yet".

## 3.55.0

- A moved default branch no longer costs a full second review (#1719). A new `convergence-v1` run (`review.rebase_carry`, default `true`) carries its approval when the patch is identical on the new base and the checks pass (never over a file name that is not valid UTF-8, which gets the full review), reviews only the difference while it is small, and reopens the first conflicting task for its executor. Approved screens are captured again, and only those whose pixels or design reference differ are reviewed. The land comment on a moved run names the earlier approval, the new base, the patch identity and what ran there. Runs already started are unchanged.
- On such a run, when a plan amendment removes a task, its work is taken out of the live tasks built on it (#1719). Office does it where that is safe, otherwise the task's executor is told to. A task that still holds removed work is reopened and does not carry. The take-out is all or nothing across files.

## 3.54.1

- `office db move` no longer stops for a job that a dead worker left claimed in a closed or abandoned run (#1739). Nothing could settle such a job, so the move could never start. A worker that is not proven gone still stops the move, and so does any claimed job of an open run.
- `uv.lock` lists psycopg, and the backup test that needs two Postgres majors also looks in `OFFICE_PG_BIN` and on `PATH`.

## 3.54.0

- Postgres is an optional second database backend, and SQLite stays the default. `office db setup`, `move`, `status`, `verify`, `backup` and `query` manage it, and only `office db move` changes the engine. Postgres writes take named run and cross-run locks with no SERIALIZABLE retries, and a backup counts only once `office db backup --verify` has restored and compared it (`docs/storage.md`, `docs/adr/0002-two-storage-backends-one-authority.md`).

## 3.53.3

- The fastlane file check no longer counts Office's own self-review ledger, the artifacts directory or untracked environment directories as out-of-scope work (#1344). A preflight stop stops being reported once that dispatch's preflight passes or it submits.
- `office rerun` holds a restack-only rerun while a direct dependency is not accepted yet, and `next:` names the wait instead of the rerun (#1718). Paused, blocked, cancelled and superseded dependencies hold nothing; `--ignore-deps` overrides.

## 3.53.2

- An older release's supervisor no longer claims the jobs of a run that moved to a newer release line (#1712). `jobs.kick`, `jobs.run_pending` and the claim itself skip them and leave them queued for the newer runtime. Before, the old runtime claimed such a job, refused it and marked it failed, which blocked the lane. A supervisor started from 3.53.1 or earlier keeps the old behavior until it exits.

## 3.53.1

- The root wake claim no longer holds the runs.db write lock while it derives the next action (#1698). It computes first, then re-checks the binding, due receipts and run state in a short transaction that only writes. Changed-file and ancestry answers about two fixed commits are kept for the life of the process. Every write transaction resolves the Office version before it takes the lock, so the first event of a process in a source checkout runs its git outside it. A test guard (`tests/txn_guard.py`) fails any test that starts a process or opens a connection inside a write transaction; the older paths that still do are listed there.
- `office status`, `office wait`, the orphan reaper, reconcile and the job kick no longer open a runs.db write transaction when there is nothing to change (#1699). Each asks with reads first (a dead claim, an orphaned review gate, an exited worker, a stalled lane, a submitted task ready for acceptance, a removed repository, a dismissal review to queue) and takes the lock only for a row that needs it, judging that row again inside the transaction, so a row another process changed in between is left alone. The Git answers a recovery needs (the repository anchor, the Office version a written event names) are read before the lock opens. The watchdog progress sample that `office status` takes waits at most 0.25 s for the lock and is skipped when it is busy; the supervisor's own watchdog still records it. `db.try_transaction` and `db.LockBusy` are the optional-write primitive. A usage-limit stall seen again, and a review episode already on record, take no lock. The test guard now lists these paths as hot and drops `_end_dispatch` and `_finish` from the cold list.
- The Hermes provider probe (`hermes auth list`) no longer runs inside `office status`, `office wait`, a supervisor start or a route read (#1700). Office keeps one stored result, `hermes-providers.json` under the state home, with provider names, credential counts, the outcome and timestamps, and no credential value. Only one process refreshes it at a time, through a lock taken without waiting. A launch of any Hermes route (headless, pane, external, or the sync launcher) refreshes a result older than ten minutes first, outside any write transaction, and onboarding does the same. While the result is unknown, onboarding plans with the pinned providers as usable, as route_policy does. A timeout or error keeps the last good providers and waits five minutes before the next probe. With no good result yet, the provider state is unknown: `office status` says so, and no route is blocked for want of a credential it has not been able to check. A good result older than ten minutes no longer blocks a route on its own negatives: its usable providers join the catalog's pinned ones until the next Hermes launch refreshes it. The supervisor's and watchdog's first event resolves the Office version before the write lock opens, so a source checkout starts its git process outside the transaction.

## 3.53.0

- `office doctor` prints a `claude generations:` line for each Opus, Sonnet or Haiku id that pi's local `anthropic` model list serves and the registry does not hold yet, naming the id and `docs/route-discovery.md`. It says "registry current" when none is newer. `src/office/claude_generations.py` runs `pi --offline --list-models` once with a 20 s bound. A missing pi, a timeout, a non-zero exit or unparseable output reads as "not checked", never as current, and nothing fails doctor. Dated, bedrock, regional and variant ids are ignored. Only `office doctor` calls the check, never the hook fast path or routing, and it never edits the catalog or changes a route.

## 3.52.0

- Claude Opus 5.6 and Sonnet 5.6 are registered and are the Opus and Sonnet defaults on Claude Code and Hermes. `catalog/lineages.yaml`, `routes.tsv`, `provenance.yaml` and `benchmarks.tsv` carry them (Artificial Analysis Engineering Index (2026-12-19) scores read 2026-12-22, comparison in `docs/benchmarks/aa-engineering-index-check-2026-12-22.md`; no Intelligence Index v4.3.2 score exists for 5.6 and none is written). Each automatic claude route passed an exact `office doctor --probe-route`. agy lists only 5.5, so agy rows and defaults stay on 5.5.
- `catalog/executor-policy.yaml`, `catalog/role-policy.yaml` and `roles.*.preferred_seed` name Opus and Sonnet by lineage (`anthropic/claude-opus`, `anthropic/claude-sonnet`). A preference or allow takes the newest generation the harness serves, a deny or size restriction binds every generation, and an unknown lineage fails closed. Registering the next generation needs catalog rows only. The previous generation ranks directly behind its successor at the same harness and effort, so a failed 5.6 falls back to 5.5, and the Sonnet claude-to-agy failover works across generations.
- Behavior to expect: 5.5 on Claude Code is no longer a shipped allow (its denies remain), and an orchestrator on Claude Opus 5.5, on any harness, now gets the planner consent prompt. The published `xhigh` and `max` scores let worker routing qualify Opus 5.6 at those efforts at XL, which no 5.5 score on this index did. A user rule that names a 5.5 id stays literal and does not apply to 5.6.
- Known limitation: Opus 5.6 has no Intelligence Index v4.3.2 score, so on shipped settings Opus 5.6 low fails the plan and code reviewer floor, and those roles can fall to another qualifying route such as Haiku 5.5 high. No shipped waiver or floor change is made. To allow it on your machine: `office route allow claude/claude-opus-5-6@low --role plan_reviewer`, and the same with `--role code_reviewer`.

## 3.51.0

- Move the Hydrogen executor slots to Gemini Helium behind the same gate. `catalog/executor-policy.yaml` `executor_preferred` replaces each `gemini-4-hydrogen` row (XS low rung 1, S medium rung 2, M high rung 1) with `gemini-helium` at the same rung, effort, harness and conditional flag (`policy_version` `owner-xs-xl-peers-2026-12-20-helium-executor`; `worker_preferred` is unchanged). `catalog/benchmarks.tsv` carries Helium's Artificial Analysis Engineering Index (2026-12-19) scores, low 34, medium 47, high 55, xhigh 59, from the same dated snapshot as every executor floor. Helium clears XS 27, S 33 and M 36 at the efforts it runs with, so it needs no floor exception, and it has no (2026-11) row: no November score is borrowed or mixed in. Hydrogen's December scores stay.
- The Hydrogen executor gate (`hydrogen_trials`, with its callers in `candidates.py`, `routing.py` and `dispatch.py`) now covers Helium executors too: the same size/effort table, exact-probe veto, safe-task rule, `routing.hydrogen_trials.enabled` flag and canary limits. Refusal codes and messages name the model that was refused (`helium-xl-excluded`, `helium-no-probe`, ...). The S canary budget, the rolling-20 cap and the per-run caps are counted per model through a nullable `hydrogen_trial_opportunities.model` column (a row without one is Hydrogen's), so a Hydrogen opportunity never spends Helium's budget and the reverse. A runtime pinned before 3.51.0 does not read the column, so it counts Helium's rows against Hydrogen's limits (fail-closed: it launches Hydrogen less often, never more).
- `route_policy.HELIUM_PROBE_ONLY` no longer blocks the executor role at low, medium or high. It still blocks every reviewer role, any XL executor and xhigh, even under a user's exact allow. An explicit `--as agy/gemini-4-hydrogen@<effort>` pin, Hydrogen's reviewer allows and its catalog rows behave as before; Hydrogen is the rollback. `office doctor` lists Helium among the models whose stale exact-probe pass it reports, and the agy quota reserve reads Helium as the Gemini family. `catalog/routes.tsv` Helium rows say they are gate-controlled (`dispatchable` stays `false`, as Hydrogen's is).

## 3.50.4

- Test-only: the onboarding install-origin probe tests (`tests/test_issue_927_onboarding_wording.py`) run the probe SKILL.md documents since #1679 (`O="$(command -v office)"; ...`, which needs `uv-receipt.toml` in the tool dir) and cover the install-root launcher branch. Main had 7 failures in the full suite. (#1690)

## 3.50.3

- `office update` reinstalls atomically on POSIX uv installs: it builds the new version in a fresh install root under the Office data dir, checks `office --version` there, then replaces the `office` entry on PATH with a small launcher in one rename. A failed build leaves the installed office unchanged, and a source checkout moves to its upstream only after that commit built and started (it moves back if the final build fails). Concurrent updates take turns under a lock. `office update --no-pull` reinstalls a checkout as it is. Office-managed Claude hooks now skip with one stderr line instead of exiting 127 while `office` is missing. (#1679)

## 3.50.2

- Lane production builds reuse the host pnpm metadata cache as well as the store, and pnpm 11 reads both: the isolated build environment sets `pnpm_config_store_dir` and `pnpm_config_cache_dir` beside the npm keys, and honors host `pnpm_config_*` overrides first. The store and cache hold package files and index metadata, never tokens or `.npmrc`. (#1667, pnpm 11)

## 3.50.1

- Lane production builds reuse the host pnpm store: the isolated build environment passes `npm_config_store_dir` when the host store (`npm_config_store_dir`, else the pnpm platform default) is an existing absolute directory. The store holds package files, not credentials; the throwaway home, user `.npmrc` and tokens stay out. (#1667)

## 3.50.0

- Executor size floors re-pin to the Artificial Analysis Engineering Index (2026-12-19). AA rescaled the index (mean 4.37 lower, measured on the 28 of the 29 scored model-efforts that also have a November score), so the floors are the November floors minus 4: XS 27, S 33, M 36, L 41, XL 48, and each size admits the routes it admitted before. `catalog/benchmarks.tsv` adds a (2026-12-19) row beside every (2026-11) row (null for Argon medium and high, Sol 6.1 medium and Gemini 3.8 Flash low and medium), `catalog/provenance.yaml` records the AA comparison pages, and the adaptive benchmark prior reads the new label with its midpoint moved 38 to 34. Argon high keeps its XL eligibility through a new `argon-high-xl-owner-authorized-floor` exception (missing score, Rico 2026-12-19). `claude/claude-haiku-5-5@xhigh` carries its published 2026-12-19 score 36, which clears S 33 on its own; its `haiku-xhigh-s-owner-authorized-floor` exception stays but waives nothing while the score is published. Other December-only efforts (Sonnet xhigh, Terra xhigh) are deliberately not added. The default executor role floor in `config/config.default.yaml` moves to the same index at 27. The measurement, source pages and denominators are in `docs/benchmarks/aa-engineering-index-repin-2026-12-19.md`. A run pinned to an earlier runtime keeps the (2026-11) index and floors.

## 3.49.2

- `office land` posts `REVIEW: APPROVED head <sha>` when a lane's visual review was waived but its convergence review approved the head, naming the waiver and who granted it. A lane that converged on a waiver with no approving code review now refuses the land before any merge (`no-approving-review`). (#1615)

## 3.49.1

- Tests: `scripts/coverage_compare.py` compares the default and slow test tiers by coverage (`docs/coverage-compare.md`). 230 slow tests it proved duplicate are deleted, and so are the kilo launch tests and three pinned v3.1 tests. Releases no longer need `VALIDATE_SLOW=1` (`docs/validation.md`). No behavior change. (#1654)

## 3.49.0

- Automatically restack eligible unchanged dependencies with fresh checks and preserve prior lane approval only for the same composed tree.

## 3.48.0

- Run explicitly authorized Next.js builds before lane review and retain verified Office-owned image references for visual recapture.

## 3.47.0

- Preserve exact dismissal authority and require disposition for reported out-of-scope defects before convergence.

## 3.46.0

- Surface costly convergence and visual recovery guidance, and defer overloaded reviewer launches without switching models.

## 3.45.0

- Warn before resuming large cold sessions and document how takeover review and landing are recorded.

## 3.44.2

- Docs: `office wait --help`, the primary help line and SKILL.md state that an orchestrator always runs `office wait` as a detached background command (Claude Code: Bash `run_in_background: true`), so incoming messages are not queued behind it. No behavior change.

## 3.44.1

- Main test failures (#1629): a lane review gate whose job ended without settling it is left to reconcile's orphan settle (UNAVAILABLE, fallback applies) instead of being superseded by lane recomposition, and four test modules are listed in the retirement inventory. Two tests gain the setup they lacked (a task row, a stubbed cooldown release).

## 3.44.0

- L executors default to Sonnet 5.5 high again. Opus 5.5 medium is an escalation row on the L slate and takes rung 1 only for a frontend-heavy task, a plan task with `integration_risk: high`, or planner intent `migration` (Rico 2026-12-14: "Opus for UI/risky L only"). XL is unchanged.

## 3.43.0

- Fix today's Office bugs from run 8da4ddb9 (#1565): change or clear a run's structured deploy commands, and exempt read-only verify commands from the push detector (#711). `amend options --prs` reads the plan's blast radius (#1552). Full raise text is readable by the orchestrator (#1553). A scope-only contract amendment no longer demotes unrelated accepted tasks, and revoke restores amendment-only demotions (#1556). Fix the Workbench copy-link browser test race (#1558). Status shows route skips (#1560). `--apply-routing` no longer silently re-pins quota; use the new `--apply-quota` (#1562). The root-busy wake hold is bounded (#1563). A dead startup question is dropped from status (#1564). An accepted executor pane whose snapshot comes back empty is retried, then closed (#1325). Register the new regression modules in the test retirement inventory.

## 3.42.0

- Scale reviewer startup canary windows by harness and host load (#1599).

## 3.41.3

- Cancel an in-flight visual readiness probe at its wall-clock deadline and keep private startup diagnostics (#1500).

## 3.41.2

- Select affected PR tests even when the changed Office module is a later name in a multi-name or multiline import (#1119); keep the existing cross-module selection limits.

## 3.41.1

- Record four retained regression modules in the test retirement inventory so the full-suite inventory check matches the test tree.

## 3.41.0

- Visual preview readiness supports a bounded per-plan timeout and private start-command diagnostics. Failures before a self-started preview is ready report its exit code or exhausted wait, with its log listed by evidence inspection (#1500).

## 3.40.0

- Visual evidence can capture a viewport or a named element instead of stitching an entire tall page (#1508). A state can also require a specific 4xx response, such as a designed 404 page, without ignoring unexpected HTTP errors (#1206).

## 3.39.7

- Structured harness smoke output now requires a reply-text `READY` marker instead of counting metadata or non-assistant events as answers (#1323).

## 3.39.6

- Preserve indented soft wraps within task `accept:` and `interfaces:` bullets instead of silently truncating them (#1222).

## 3.39.5

- Plan diagrams and revision deltas mark reviewer routes as advisory lane previews on convergence plans; legacy per-task labels and structured route values stay unchanged (#1125).

## 3.39.4

- `office status` and `office context` now suggest finishing closeout after the current integration tree has been previewed, rather than repeating `office land` (#1337).

## 3.39.3

- `office start` checks the remote's advertised default branch before pinning a PR-bound run, so stale local `origin/HEAD` cannot silently split the run base from the PR target (#1353). It pins the already-fetched commit and branch without moving refs, refuses with a fetch hint if the new branch is not tracked, and warns when it pins a cached origin branch offline. Without a usable cached origin branch, it refuses a PR-bound start instead of later picking an unrelated PR target.

## 3.39.2

- `office inspect plan` reports a usage error for a run ID in the plan-version position and points to `--run` (#1332).

## 3.39.1

- A run- or task-level `office queue pause` no longer wakes the orchestrator for an intentionally held executor (#1205). Resuming the queue item restores executor stall reporting; unrelated watchdog signals stay enabled.

## 3.39.0

- Finalize the owner-selected XS–XL executor preference rungs (#1555): Terra joins the small/medium first-rung peers, L prefers Claude Opus medium then Neon medium = Sol medium, and XL has equal Sol high = Claude Opus high = Neon high peers. Enforce Opus medium only at L and high only at XL, deny Sol medium outside L, and hold automatic executor user allows to the existing intelligence floors. Preserve Hydrogen qualification/frontend bias, the explicit Haiku xhigh S score exception, adaptive scoring, and all non-executor policy. Keep exact Opus conformance probes available while rejecting automatic Opus routes with an unclassified policy size. Exact route conformance and live qualification remain release requirements; no trust grants or benchmark scores are invented.

## 3.38.0

- `office land` and `office land --batch` run lanes post `REVIEW: APPROVED head <sha>` on each task PR right before merging it to the default branch, naming the approving code or convergence review gate, and merge pinned to that head with `--match-head-commit` (single-run land merged unpinned before, except on conflict recovery). Office's own review is the PR's one independent review, so a landing PR needs no separate `/review` and stacked task PRs never do. The approval counts only when it covers what lands: an APPROVED convergence-v1 lane scope that contains the task and whose key still matches its tasks' accepted revisions (its passing convergence review is the one named), else, on v3.1 runs, a passing code review of the task's accepted revision. A waived, stale or unrelated review gets no comment and a `pr.no_approval_comment` event. A PR head Office cannot read, or a failed comment post, refuses before the merge: nothing merges unpinned.

## 3.37.9

- Office's start-time planner pick (#1546) sends an L run to a dedicated planner only when its goal signals 5+ tasks: 5+ distinct issue references, or 5+ distinct numbered or bulleted requirements across 2+ issue references. Other L runs plan inline. Before, 3 stated requirements were enough, so a single-feature goal with 7 locked requirements got a dedicated planner for a 2-task plan. On measured L/XL runs a dedicated planner cost about 35% less on runs that reached 5+ tasks, and never recovered its fixed cost on smaller ones. XL stays dedicated; `--planner`, planner consent and resume on amendment are unchanged; the recorded reason names both counts. Re-measured after 8+ dedicated runs close (#1547).

## 3.37.8

- Lane reviewers now see the evidence an executor captured itself (#1544). An executor leaves screenshots or logs untracked in `OFFICE_ARTIFACTS/` at its worktree root; `office submit` copies them (regular, singly linked files only, at most 24 of 10 MB each) into the run's evidence, records each on the revision as `executor_artifact` (shown by `office inspect evidence`), never commits them, and consumes the directory. The lane's convergence reviewer is given each file's path and read access, and the lane's visual reviewer receives the images beside Office's own capture, so a required screenshot set the executor took no longer comes back as missing. The executor brief names the directory.

## 3.37.7

- Claude reviewers get their dispatch directory through `--settings` `permissions.additionalDirectories`, so Claude Code no longer stops them on an add-directory dialog before they can read the brief or write the reply (#1516, #1499).
- Every reviewer brief now carries a per-dispatch nonce right after its role line (#1516), and no verdict is accepted without it. The reviewer acknowledges by writing the nonce to `ack.txt` in its dispatch directory, or by printing it alone on a line of its output or its reply (Office reads the launch's stdout log, supervisor log, last-message file and reply file, and drops the nonce line from the reply). A reply, even one with a valid verdict, that comes with no nonce is a failed launch (`review.canary_failed`): its route is dropped for the gate and the next reviewer route launches at once, with no re-prompt. Every launch form (interactive pane, pane-hosted supervisor, headless, sync, hc, external) has a bounded acknowledgment deadline, past which a reviewer with no nonce is stopped, its pane closed, and the next route launched. A launch whose reviewer can write to its dispatch directory (an external reviewer, or a launch profile with a write grant to it, such as Claude's and Codex's; a profile may also declare `dispatch_dir_write`) must acknowledge within `gates.review_canary_seconds` (180 by default; `OFFICE_REVIEW_CANARY_SECONDS` overrides it; 0 turns the whole canary off). A read-only launch that buffers its output to the end (agy `--print` in plan mode) can show the nonce only when its output lands, so 180 s would stop a working review; its deadline is the review's own hard timeout (the profile's `max_minutes`), else `gates.review_canary_readonly_seconds` (3600 by default; `OFFICE_REVIEW_CANARY_READONLY_SECONDS` overrides it). An external reviewer's window starts when Office records its launch as started.
- A reviewer that ended with no reply file and no reply text is a failed launch on every harness: Office no longer re-prompts the ended session, and the next route runs (a launch pointer that never landed still gets one same-route retry). A reviewer that wrote an unreadable reply is still re-prompted.
- `office review plan --as <route>` now re-pins while the open plan-review round's reviewer has already ended with no verdict: that round is closed as superseded with no round spent, and an attempt queued before the re-pin never launches into it or reopens it. A live reviewer still refuses, and `office status` names the re-pin as the next action in that state.

## 3.37.6

- The prompt hook is bounded, fail-open and stat-only for a pane Office does not manage: `office install` writes a 5 s timeout for the Claude prompt.submit hook (other hooks keep 20 s) and repairs an existing 20 s entry, the hook's lock budget is 2 s inside a 3.5 s wall-clock cap that exits 0 whatever hangs, an unmanaged pane never opens runs.db (a stat-only `.office/proc` index marks native Claude roots), and a budgeted `db.connect` skips the migration slow path as well as the route_audit index build.

## 3.37.5

- Native Windows support lands (#915, #1347, Jerwyn): Native Windows support is completed on top of the CLI port (#915; the port itself landed with #916). Windows gets the rest of the lifecycle: a Toolhelp process table and a process-parameters working-directory listing let route probes and discovery-trial recovery attribute and confirm workers (recovery falls back instead of blocking); route probes run in kill-on-close job objects; npm `.cmd` shims (`codex`, `claude`, `opencode`) launch by name; `office` re-executes in UTF-8 mode and git output decodes as UTF-8; CRLF probe and untracked-file output is normalized; read-only git objects no longer stop worktree removal; replacing an open file retries; `cmd.exe`'s "is not recognized" maps to exit 127; scope and env-file paths reject drive-anchored entries; `tzdata` is a Windows dependency. The test suite runs natively on Windows (fake `#!` harnesses get console launchers, `HOME` mirrors to `USERPROFILE`, `core.autocrlf` is off); POSIX-only tests skip with a stated reason. On Linux, discovery-trial recovery no longer fails closed on every host: a process hiding its `/proc/<pid>/cwd` is skipped when it belongs to another account (init, a system daemon) or started before the dispatch began (`systemd --user`, `(sd-pam)`); any other that hides it still blocks. Four tests that only passed on a particular host now pass anywhere: the sandbox-profile test reads the real profile builder, the Hydrogen seed test pins `agy` 1.x, the Playwright doctor test expects Linux's `--with-deps`, and the real Claude/Codex plugin-install tests launch npm `.cmd` shims by full path. `scripts/office_monitor.py` no longer probes liveness with `os.kill(pid, 0)` (a Ctrl+C on Windows). `install_hooks.sh` configures the harnesses under the `HOME` it is given (Windows Python resolves `~` from `USERPROFILE`, so it edited the real user's settings when a caller pointed `HOME` elsewhere), writes native `C:/...` paths, and shell-quotes each hook command (`C:/Program Files/nodejs/node` split at the space). On Windows, a reviewer's Claude Code permission rules name paths in the POSIX form Claude Code matches (`/c/Users/...`; a `C:\...` rule never matched, so the read and write fence did not apply), and plan checks, land verify and deploy commands, worktree setup and the visual dev server run under Git for Windows' bash with Git's tools on PATH (cmd.exe could not run `scripts/validate.sh --pr`, `&&` chains or `VAR=1 cmd`; it remains the fallback without Git), each check in a job object so a timeout reaches its grandchildren. On every OS, `office disposition|prompt|answer ... -- <text>` works on Python 3.11 and 3.12, whose argparse leaves the words after `--` unparsed (it was a usage error), and a missing browser's `evidence_blocked` remedy names the same Playwright install as `office doctor` (`--with-deps` on Linux). Also on Windows: a plan check that runs `python3` gets a shim to the real `python` when PATH has none (Windows installs ship no `python3`, and WindowsApps' one opens the Store); `scripts/validate.sh` uses the venv's `Scripts/python.exe` there and strips CRLF from the PR test selection (a Windows-written selection collected no tests), and `select_pr_tests.py` writes LF (the scoped-gate digest pins follow); a codex transcript is matched to its brief through the JSON-escaped path (a Windows path's backslashes are doubled in JSONL, so session-id backfill and external-reviewer replies never found it); a benchmark snapshot file no longer has a `:` in its name; and deploy rollback archives copy file modes without `os.fchmod`; `office web start` recognises its server by a launch token rather than the pid (on Windows the server runs as the venv redirector's child, so start always timed out); `office preflight` shell-quotes the `agent.env` it tells an executor to source; and the install-drift check compares POSIX relative paths and reads a `file:///C:/...` install source correctly (every packaged resource read as drift). Without a load average, Windows never classes a check timeout as host load. Tests: a child given an isolated `HOME` on Windows gets the same `USERPROFILE`; the `agy` keychain, Node-less hook install, Claude sandbox and quoted submit-path expectations follow the host; tests close the SQLite connections they open, signal themselves with `signal.raise_signal` (`os.kill` on Windows terminates the pytest worker), delete a fake harness's launcher with it, stop the root-wake supervisor their run started, and skip lsof/process-group port reclaim on Windows; the pinned-gate fixture builds a Windows-layout venv and enables Git symlinks, and the revoke test no longer probes or reaps pids the POSIX way; test check and deploy commands name paths in POSIX form, lock probes use `office.portable`, the env teardown never stops its own worker (a `proc` root-wake binding records the in-process hook's pid), and POSIX-only cases (zombies, inherited flock fds, mode bits, newline file names, load average) skip on Windows. Upstream code added since is ported too: route-probe cleanup checks a holder with `portable.pid_exists` and tells which tracked processes still run from the Windows process API (there is no `ps` and no zombie state), and `agent.env` is written with LF so a shell can source it. Probe cleanup on Windows also ends a job it still holds after the leader exited: the leader-ownership check from #1296 stops signalling the group id then, and a child the tracker never saw would otherwise survive (Windows shows no process environments and has no `lsof`). The hand-off to a run's pinned runtime no longer calls `os.execve` on Windows, where it ends in an access violation, splits an argument at a space and loses the exit code: `portable.execve` runs the pinned runtime as a child and exits with its code. The new Hermes, route-probe and onboarding tests use native paths, the platform path separator and quoted shell paths, and the dispatched-run snapshot restore removes read-only git objects. Two tests read the host: `test_hydrogen_visual_rung_is_conditional_and_not_dispatching_without_the_user_allow` failed wherever `agy` is not installed and `test_route_policy_inspection_by_size` wherever `claude` is not, so each now reads its harness as installed. `agent.env` exported Windows' own `PATH` form, so a Git Bash that sourced it (a pane, an agent's shell) could find no program and `. agent.env && office submit` failed with `office: command not found`: the `PATH` line now converts it with `cygpath`, behind Git's own tools. And the "Adding a new directory" prompt for an Office-owned directory was never answered on Windows, because only a path starting with `/` counted: a drive path now counts. Review of #1347, Windows ownership and containment: (1) a job's worker now holds its own slot of the execution lock, because a Windows lock is never inherited; before, killing only the supervisor freed the lock while the worker and its checks ran on, and a second attempt could start beside them (#403/#404). (2) `portable.popen_group` fails closed: a child whose job object cannot be created, configured or assigned is ended before it runs (`ContainmentError`) instead of being resumed uncontained, and a held job that cannot be read is no longer signalled by its bare pid. (3) A headless agent now really runs in a job object (`_spawn_agent` used a plain process group): the supervisor owns it, so the kernel ends every member when the supervisor exits or is killed; the job is named after its leader, so `stop_worker_tree` reads and ends its members from another process (`portable.group_members`, `kill_group`) and blocks when it cannot read them. What Office detaches (`portable.popen_detached`: job runners, supervisors, watchers) leaves an agent's job. The three POSIX-only group recovery tests have native Windows counterparts. The shared root-wake supervisor (#1460) works on Windows: it starts outside its caller's job object, its lock and pid files have no colon in their names there, and the worktrees size pass counts a stray file without `st_blocks`. The workstation's Settings view answers in about half a second on Windows instead of about five: the Model Registry it includes looked `hermes` up on PATH once per route. Settings also drops a read that started before a scope change, even when the scope has changed back since, so a stale value is not shown as current. The #1486 lock tests run on Windows too: `office doctor --lock` needed nothing, and the bounded hook waits are tested against a root-wake lock held with `portable.lock_exclusive`, the call root wake itself uses.

## 3.37.3

- A route that is out no longer stops a task to ask which route to use (#1454). When every planned route is out (quota or usage-limit cooldown, outage, deny), dispatch and rerun fall through to the next allowed rung of the size slate and log `route.fallback`. A route the user or orchestrator declared falls through the same way, with the notice; only an authorization failure stops. When every allowed rung is cooling down (#1501), the task waits for the earliest cooldown expiry and launches on its own (`route.waiting`; `office route cooldown clear` ends a cooldown early). The route-question menus are gone from dispatch, rerun and status.
- The S executor slate is Haiku 5.5 xhigh, then Terra medium, then Hydrogen medium; Neon is denied for XS, S and M; Hermes is split off in the shipped defaults; `office route policy --effective` shows each rule's source (#1454).

## 3.37.2

- The test retirement inventory and its contract-suite legacy table list the eleven test modules main added without a row (#1504), and the inventory Totals line counts them.

## 3.37.1

- Shipped role policy now carries rules that lived only in user config (#1457): pi Luna is never an executor or worker; Sonnet 5.5 medium/high and Opus 5.5 above low never review code or plans on pi or Hermes either; Sol (6.2, 6.1, 5.6) is never a code or plan reviewer.

## 3.37.0

- Visual reviews no longer stall on a reviewer that skims a large screenshot set (#1501). A vision profile may set `max_images` (agy: 120), and a bigger set routes to another harness. A full verdict that leaves screenshots undescribed now moves to the next reviewer route instead of re-dispatching the same route. Route cooldowns after a usage-limit, rate-limit or quota wall now last `quota.cooldown_minutes` (10 by default) instead of the provider's whole usage window, and a repeat hit cools the route again. `office route cooldown list` and `office route cooldown clear <route>|--all --quote "<words>"` show and end them, and each clear is recorded in route_audit.

## 3.36.3

- The prompt hook bounds its runs.db and root-wake lock waits to one 3 s budget and records a missed write as pending (#1486); `office doctor --lock [--json] [--threshold SECONDS]` reports who holds the runs.db write lock and for how long, read-only, and exits 1 past the threshold (docs/doctor-lock.md).

## 3.36.2

- Office accepts Claude Code's account-switch dialog on the panes it drives (#1483): after an account switch, executor and reviewer launch, startup holds, prompt delivery and root wake pick an always/permanent option if offered, else "Copy to <account> and continue", then "Copy" on the confirm screen, by label and never Exit or Go Back. A prompt swallowed by the "nothing was sent" notice is sent once more. Each answer is logged as `account.auto_answered`.

## 3.36.1

- Cut Office background load (#1460): root wake runs in one shared `office _supervisor` per runtime and Herdr server instead of one `_wake_supervise` process per armed run, with unchanged wake timing, and a killed supervisor is restarted by the next `office status`, `office wait` or arm (dispatch `_supervise` processes stay one per agent). `office install` writes a 20 s timeout for Office hooks. The deploy-artifacts `du` size scan is cached with a TTL, and an unmeasured size shows as "at least".

## 3.36.0

- An eligible orchestrator plans every plan revision and amendment inline, and `office amend` takes `--orchestrator` (#1438).
- XL executor rung 1 Opus 5.5 medium (#1439) shipped in 3.35.2 via #1442; this release aligns its tests and docs with that rung.
- A dedicated planner Office picks at start for size (#1459) keeps planning amendments; #1438's inline handoff applies only to runs started before that pick was recorded. `office amend route` refuses `--fresh`.

## 3.35.3

- hc dispatches open as splits beside the orchestrator (#1463): an orchestrator terminal with a space and no `herdr.tab` label passes the tab herdr-app shows it in. Inside its own hc terminal (the terminal's program is an ancestor of the office process), Office drops the `HERDR_ENV`/`HERDR_PANE_ID` (and workspace and tab ids) its core inherited from a herdr pane, even when that pane is still open, so dispatch, wake, prompt and close run as hc; `office doctor` names the ignored pane. The herdr skill documents detecting either environment and the commands for each. On macOS, `office install` and the first worktree write `.metadata_never_index` in the state home and worktrees root; `office doctor` warns when it is missing.

## 3.35.2

- Scope harness preferences to selected roles and use Opus medium as the first XL executor route (#1442).

## 3.35.1

- A reviewer whose gate went stale, closed or missing before its result settled now has its herdr pane reclaimed (snapshot, close, ledger row) once its dispatch has ended (#1443); a reviewer still running keeps its pane.

## 3.35.0

- Executor intelligence floor (#1428): a user allow means "may use" and skips the size benchmark floor only for the sizes it names; an unscoped allow, a planned fallback after a demotion, best-fit rank and adaptive exploration are all held to the floor (Haiku 5.5 high no longer passes M). Reviewer floors are unchanged by decision (follow-up #1434). `docs/routing-floor-audit.md` lists every executor and reviewer route-selection path with its floor status and proving test.

## 3.34.1

- A run's bound root pane now outranks ambient Herdr env for placement (#1425): a watcher or detached job carrying another workspace's `HERDR_PANE_ID` splits beside the bound root, never rewrites `launcher.json`, and panes split in another workspace move to `foreign_panes` and still close with the run.

## 3.34.0

- Planner eligibility by model + effort, never harness (#1420): `office start --orchestrator <harness>/<model>@<effort>` declares the orchestrator route, an accepted planner (gear planner table at that effort or higher, planner preference, planner-role allow, minus a planner-role deny) plans inline with no question, an unlisted one gets a `planner-consent` refusal before any run exists, and `--planner dedicated` now needs `--quote` (a gear preset no longer queues a planner).

## 3.33.5

- Gemini routing (#1414): the exact user-allowed `agy/gemini-4-hydrogen@high` is a voting code reviewer again (removed by #1282); the agy reviewer launch profile also covers Neon medium and high (still denied for review until the user allows them); executor slates put Hydrogen at rung 1 for XS (low), S (medium) and M (high) beside the Claude route and Neon high at rung 2 for L and XL (Neon is denied as an XS-M executor); `office doctor` names an allowed agy Hydrogen or Neon route whose last passing probe was on an older agy, with the re-probe command, and `office route policy` says the same on a row blocked only by a stale probe.

## 3.33.4

- Test fixes: the v12 additive-schema allowlists now name the nullable `dispatches.supervisor_claim` column, and `cleanup.sweep` reports a run missing from the DB as kept instead of raising `AttributeError`.

## 3.33.3

- Visual gate (#1415): sign-in and blank captures are detected and retried, signed-in storage state is used for capture, and the reviewer launch is recorded.

## 3.33.2

- `claude.auto_trust` (default true, #1350): Office answers Claude Code folder-trust and add-directory prompts for its own run dirs and the guidance dirs it passes with `--add-dir` (fixes panes stalled on `~/.claude/rules`), records each as a `trust.auto_answered` event, and with it off answers none and lists the folders at `office start` for an intake question. Per run: `office config --run <id> claude.auto_trust true|false --quote "<words>"`.
- Closeout cleanup proves a merge-only convergence branch merged on git older than 2.38 (no `merge-tree --write-tree`, e.g. Apple Git 2.37) by comparing contents, so `office close` no longer keeps it.

## 3.33.1

- S executor canary (#1360) lost and is reverted (#1372 backed out): Haiku 5.5 xhigh scored 37.0% first-try accept (27 tasks) against Sonnet medium's 34.9% (149), but 1.89 vs 1.63 rework dispatches per task, 1.37 vs 1.17 RECHECK rounds per task and 1147 s vs 462 s first-dispatch wall time. The S slate is Sonnet medium, Terra medium, Hydrogen medium (conditional) again.

## 3.33.0

- fix(windows): the `office` CLI runs natively on Windows (#915). New `office.portable` replaces `fcntl`, `killpg`, `os.kill(pid, 0)` (which kills on Windows), `start_new_session`, `os.uname` and `os.getloadavg`; binary-safe `os.open` flags; README documents the git install (the PyPI `auto-office` is a different project), Python pinning and Windows notes; D142-7 superseded.
## 3.32.1

The launcher backend is decided per orchestrator, not per process. The orchestrator's own terminal picks herdr (a herdr pane) or hc (an hc terminal), and Office records it in the run's `launcher.json` (pane, or hc space and `herdr.tab`). A process belonging to one of the run's dispatches (a worker's submit, a supervisor's relaunch, with that run's `OFFICE_DISPATCH_ID`) follows the record instead of its own terminal, so an orchestrator in a herdr pane no longer gets workers or reviews in hc because an earlier agent ran there (Journey 5703672e, T6). Runs from before the record follow their herdr layout. `OFFICE_LAUNCHER=herdr|hc` now applies only when the orchestrator's terminal names neither. hc launches copy the orchestrator's `herdr.tab` label as well as its space, and `office prompt` on an hc reviewer says why it cannot be typed to.

## 3.32.0

herdr-core (`hc`) launcher backend. Office detects both multiplexers through one function, `dispatch.pane_backend()`: Herdr (`HERDR_ENV=1`) behaves exactly as before, and inside an hc terminal (`HC_TERMINAL_ID`, or `OFFICE_LAUNCHER=hc`) each dispatch's headless supervisor runs in a visible hc terminal labelled `office.run`, `office.dispatch`, `herdr.title` and the orchestrator's `herdr.space`, launched with an explicit PATH because the core's is minimal. The dispatch records launcher `hc` and is tracked by the supervisor pid like a headless one; a failed `hc run`, or a terminal that ends or never starts its supervisor within `OFFICE_HC_START_WAIT` seconds (default 20), is removed and falls back to a detached process with a launch notice. A supervisor now claims its dispatch (a compare-and-set on the new `dispatches.supervisor_claim` column, taken before preflight and the agent start) so the startup handshake measures supervisor entry rather than agent startup, and a late second supervisor, for example one in an hc terminal the launch gave up on, exits without acting. The hc launcher and terminal are recorded as soon as `hc run` answers, a claimed dispatch is stoppable even before its launcher is recorded, and a supervisor rechecks that its dispatch is still open (and unsignalled) right before starting the agent. A supervisor process that dies without recording an end (a killed hc core or terminal, a crash) is now settled as `lost` after a 60 second grace, for the detached `process` and `process-fallback` launchers as well as `hc`: `office wait` no longer polls it for hours, and `reap_orphans` closes the review gate it held. Closing or cancelling a run removes only its labelled hc terminals, and `office doctor` reports the hc binary, core reachability and a minimal core PATH.

## 3.31.24

Office stops worktrees piling up (#1393). Close, in any end state, now removes the run's own worktrees instead of keeping every one it cannot prove merged: unmerged commits, tracked edits and untracked files are saved first (`.patch`, `.diff`, `.wip-*.diff` under `worktree-patches/`, untracked files minus regenerable dependency and build caches under `worktree-patches/<run>/untracked/`). Live panes, active runs, live agents and locked worktrees still keep theirs. `office gc --max-gb GB` caps total worktree size, removing the oldest finished runs first; gc reads origin once per repository and sizes with `du` (#1387). `office install` adds a daily launchd sweep (`office gc --older-than 2 --max-gb 50`; `office gc --schedule install|remove|status`). `office update` and `office upgrade --apply` recommend pruning leftover worktrees: a TTY is asked (default Yes), anything else gets the command printed.

## 3.31.23

Opt-in auto permission mode for Claude executors (#1391). `claude.executor_permission_mode` (user config only, default `bypass`) set to `auto` launches the Claude worker's headless and pane forms with `--permission-mode auto` instead of `bypassPermissions`; the swap happens at launch, so the seed adapter and run pins are unchanged. The executor monitor reads the Claude session transcript and raises each auto-mode classifier denial as a `blocked-by-classifier` blocker on the `office raise` path (status line, `office wait` exit 5, root wake), naming the task, the denied action and the reason; an identical denial is raised once while its raise is open.

## 3.31.22

Office cleans up merged worktrees (#1384). The cleanup engine proves merges squash-aware: ancestry of the default branch, a squash or per-commit patch match, every commit title on it, or a merged PR whose head is the commit. Removal no longer needs the commit itself on origin, so squash-landed task worktrees and branches go. Unmerged work is kept and saved as a `.patch` under `worktree-patches/`; dirty trees, live runs and live Herdr pane cwds are kept. New `office gc [--dry-run] [--older-than DAYS]` sweeps every finished run across repos, every close (including abandon) runs a time-budgeted gc over older runs, and `office prune -f` goes through the same engine and never force-removes unmerged work.

## 3.31.21

`office route override` accepts a partial route (#1378). With `--rico-quote` and `--quoted-at`, it accepts `<harness>/<model>` with no effort, a bare harness (`agy`, stored as `agy/*`) or a bare model family (`gemini`, stored as `*/gemini`). The effort is inferred at dispatch from the task's own size. It is the executor-policy rung effort for that size, otherwise the lowest catalog effort for that model that meets the size floor. An ambiguous or missing match is refused with the choices listed. A partial receipt matches only that inferred effort, never another, and an unsized task matches nothing. The receipt records `effort_source = size` in a new nullable column, which the MAC covers only when it is set, so existing receipts still verify. `--as <harness>/<model>` without an effort on a sized task resolves the same way, and the route records `effort_inferred: "size S"` so nothing treats the effort as user-chosen. Partial overrides apply to executor and worker roles only. Worker refusal and the quote rules are unchanged. An S task on `agy/gemini-4-hydrogen` now runs @medium.

## 3.31.20

S executor canary (#1360). The S slate is Haiku 5.5 xhigh on Claude Code and Hermes (rung 1 peers), then Terra medium, then conditional Hydrogen medium. The role policy allows Haiku xhigh as an executor at S only, and Sonnet 5.5 medium stays allowed at S for speed. Haiku xhigh has no published Engineering Index score and clears the S floor through the `haiku-xhigh-s-canary-1360` floor exception. `claude/claude-haiku-5-5@xhigh` passed its exact probe (2026-11-27) and is dispatchable, and `hermes/claude-haiku-5-5@xhigh` is a new catalog row. A slate row marked `canary: <name>` now leads routing at its size when it qualifies and heads the task's seed (it admits no route and lifts no gate; the decision records `executor_canary`), since adaptive scoring alone ranked the unscored Haiku xhigh below Terra medium. When the #1168 Hydrogen canary is also active, the executor canary leads, and the Hydrogen canary is neither applied nor booked for that task. The pre-canary state and the observation and decision rule are in `docs/route-discovery.md` (S canary (#1360)).

## 3.31.19

The self-review revert-and-fail proof reverts data files as well as source files (#1373). It reverts the non-test sources as before, plus every data file outside a test directory that the base already had (YAML, TSV, JSON, Markdown, `pyproject.toml`). Reverting runner configuration the task changed can fail a genuine proof at collection. That blocks the proof and never passes it. In a task that also changes source, which is when the proof applies at all, a medium or high fix that lives in a data file can now be proven. So can a stale test brought in line with a data change. A loader is reverted together with the data field it validates, so the reverted checkout no longer errors at collection. Several kinds of file keep the submitted version: data under a test directory (fixtures, `tests/conftest.py`), Git LFS files, submodule gitlinks and added files. Only an added source file earns the "fix may live in a new file" exemption. An added doc or data file does not. The proof cache version moves to `main-proof-8`.

## 3.31.18

`office submit` refuses a plan with an unsized task (T2). On a non-greenfield run, a plan task with no `task_size:` is refused as `plan-invalid` naming every unsized task, and an amendment that adds one is refused the same way. Greenfield keeps its XL pin, and tasks an already-approved plan left unsized survive ordinary amendments.

Executor slates follow the scoreboard (#1356). XS is Haiku 5.5 high, Terra low, then conditional Hydrogen. S is Sonnet 5.5 medium, Terra medium, then conditional Hydrogen. L is Sonnet 5.5 high on Claude Code, Hermes and agy, then Terra high, with no Opus, Sol or Neon. M and XL are unchanged. Sonnet 5.5 may run on claude, agy or hermes. The shipped role policy denies Haiku medium and high at M and L, Terra medium at M and L, Sonnet medium at M and L, GLM max at M and L, the Luna executor at M and L, and Opus medium at L. A frontend-heavy L task has no agy gemini-* rung to promote.

## 3.31.17

Four tests failing on main after #1364/#1366 pass again. The task-size helpers (`task_size`, `largest_size`, `recorded_size`, `UNSIZED`) move from `state` to the dependency-free `task_descriptors` (`state` re-exports them), so `route_learning` no longer pulls in `yaml` and `scripts/routing_evidence_report.py` run from a checkout without site-packages keeps its episodes section. The dispatch-size test expects `unsized` for an unsized task, matching #1363. `tests/v31/test_issue_1363_dispatch_size.py` gets its retirement inventory and legacy table rows.

## 3.31.16

The vision conformance probe's dispatch record now stores `size_class` as `unsized` instead of leaving it empty (#1365). The probe has no task, so it never takes the run size.

## 3.31.15

Every dispatch records the task's size (#1363). Executor, worker, planner and reviewer `packet.json` files carry `task_size` (XS-XL, or `unsized`), `task_sizes` (per task; a lane or integration review lists each task it covers and `task_size` is the largest), `run_gear`, `run_size_class` and `fastlane`. The `dispatches.size_class` column is now written for every role (a reviewer records the largest size of the tasks it reviews), `unsized` when there is none; route learning reads `unsized` as an empty column, so its descriptor and run-size fallback is unchanged. `office status` prints a `sizes:` line and `office context` shows each open task's size. Routing is unchanged.

## 3.31.14

`tests/v31/test_lineage_supersession_811.py` builds its catalog rows with an empty user catalog overlay and keeps only codex rows (#1361). It read the host's overlay at import, so a `pi/gpt-6.1-terra` row added with `office model add` replaced the shipped codex row and 17 tests failed on that host.

## 3.31.13

The agy quota probe now reads the `daily-cloudcode-pa` host agy 1.5 itself uses, falling back to `cloudcode-pa` only on failure (#1339). The production host reported idle 100% windows and no Gemini 4 bucket, so Hydrogen passed the reserve gate with about 0% left. The probe also reports a `gemini-4` family, which reads as exhausted when no bucket is reported, and agy `gemini-4*` routes gate on it.

## 3.31.12

Orchestrators run `office wait` as a background command (#1340). SKILL.md, the orchestrator reference and the `office context` turn rule now say to start it in the background (Claude Code: `run_in_background`), end the turn at that waiting point and act on the completion notification by exit code, so a queued prompt such as `/compactable` lands at the waiting point instead of whenever a foreground wait returns. Harnesses with no background command that wakes the turn keep the foreground wait. The reference documents compaction during a background wait and makes armed root wake the single waiter, so a background wait never wakes the root a second time.

## 3.31.11

`office close` on a run closed with `--handoff` and later merged by `office land --merge` now closes as landed (#1333). The terminal replay reused the stored handoff, so it tried to mark the merged PR ready, printed "handed off" and kept the worktrees. When the recorded merge covers the accepted integration, the replay clears the handoff, records the landed state and runs base sync and worktree removal. A handoff chosen after the run had already landed stays a handoff, and a merge record for another integration tree keeps the handoff path.

## 3.31.10

`tests/v31/test_landing_recovery.py` (added by #1312) gets its `keep` row in the test-retirement inventory and the contract-suite legacy table, so the inventory and record tests pass on main again.

## 3.31.9

Hermes panes start again when `hermes` on PATH is an installer wrapper that forwards to the git checkout's own wrapper (#1321). The launcher resolver stopped at the outer `exec <path> "$@"` script, so Office wrote no launcher shim, Herdr never detected the pane's Hermes, and every `herdr agent start --kind hermes` timed out into the headless fallback. The resolver now follows forwarding wrappers (bounded, loop-safe). `office harness smoke` no longer passes a clean exit that never answered: a line of the reply, or of the text inside a JSON reply, must be the READY marker alone, else the result is `no_answer`.

## 3.31.8

A convergence RECHECK on an orchestrator-inline (fastlane) or other live task session no longer loops on `worker-live` (#1318). Acceptance released the live session's lease, so its repair submit was refused as `lease-lost` and `office revoke` changed nothing. Now the RECHECK re-lets a fresh lease to the live session when no overlapping scope is held, and `office revoke` also fences a live session's released lease and records the end of an orchestrator-inline dispatch, so `office rerun --fresh` and `office dispatch` relaunch it.

## 3.31.7

Main is green again: three tests that 3.31.4 broke now pass (stale test expectations, no runtime change). Making `claude/claude-opus-5-5@high` dispatchable moved two routing outcomes the tests assumed. A planned slate whose routes are all dispatchable but out of quota or overkill now stops on `no-route` instead of falling through to ranked fallbacks, and the overkill test asserts that refusal. The automatic executor for the wait tests moved to codex, where Office deliberately ignores herdr's `working` status, so the tests that rely on `working` pin a claude dispatch (the weekly-warning test failed intermittently because the harness pick varies per run).

## 3.31.5

`office close --landed-externally` no longer fails a run whose run-level check is `scripts/validate.sh --pr` (#1312). The squash-landing proof re-ran every check on the merged default-branch commit, where the PR selector's diff against its merge-base is empty, so the gate always failed closed with `landing-checks-failed`. The PR selector's integrity-checked integration attestation on the reviewed composed commit is now carried instead, recorded under `squash_proof.checks.carried` and labeled scoped. Every other run and task check still re-runs on the merged commit. An unattested scoped check is not carried, and an unmerged PR still refuses.

## 3.31.4

Route probes no longer fail `isolation-missing` on a zombie they do not own (#1296). A long-lived Claude hook daemon outside the probe (TokenEconomizer's te-hookd) starts a child for the probe's Claude session and never reaps it. The exited child stayed a zombie in the probe's lineage, and cleanup counted it as a live process, so every claude probe made while the daemon ran failed. Cleanup now confirms only processes that still run, and fails closed when process states cannot be read. With the fix, `claude/claude-opus-5-5@high` passed its exact probe (attempt e1e142e6) and is dispatchable again, so XL executor rung 1 is back.

## 3.31.3

- The orchestrator judges new work at intake (#1300). `office start --new-work yes|no "<why>"` records `gates.greenfield_detection` (`judged_by: orchestrator`, `new_work`, `why`), shown by `office inspect run`; Office counts nothing and has no detection config. New work with no `--gear` is refused as `greenfield-candidate` with no run created, and `next:` names `--gear greenfield` and `--gear XS|S|M|L|XL`. `--gear greenfield --new-work no` warns once, records and starts. `--gear greenfield --fastlane` is now allowed: the orchestrator leads the one cohesive build at the XL floor and the convergence review stays required. A greenfield fastlane overflow hands off with `office rerun` only, since its one-task plan cannot be split. SKILL.md Start step 3 tells the orchestrator to always pass `--new-work`.

## 3.31.2

- Herdr landing test pins its reviewer harness: the reviewer re-prompt Enter test now asserts the configured retry count for a non-Codex reviewer, and a new test keeps the Codex one-Enter cap (#790). Routing drift had moved the fixture onto codex, failing main.

## 3.31.1

Removes the Auto Office 3.0 runtime and the six old gear presets, with no backward compatibility.
- **Gears:** `direct`, `direct+review`, `light`, `quick`, `express` and `full` are gone from config, code, docs and skills. `office start --gear direct` is now an invalid choice. A run still pinned to one fails on resume, status and dispatch with the `gear-removed` error (`config.require_supported_gear`), which says to start a new run with `--gear XS|S|M|L|XL`. `office close --abandon` and `office inspect` still work on it.
- **3.0 runtime:** `office raw`, `legacy.py`, `compat.py`, 3.0 run discovery in `office list` and `office resume`, and the doctor and install lines about it are removed. `runtime.new_runs: "3.0"` now errors that 3.0 was removed. The `compat_calls` table stays in the schema, unused.
- **Scripts:** `office_runtime.py` and the 3.0 helper scripts are deleted, along with the root tests that only exercised them. `validate.sh` now validates seed adapters with `office harness validate --file`.
- **Faster tests:** Tests start from a dispatched-run snapshot (#1302). A test marked `@pytest.mark.dispatched("builder")` restores the state the module function `builder(env)` leaves (trust, start, approve, dispatch), built once per module, instead of driving the lifecycle itself. Applied to the revoke and review-only cases in `test_lane_gate_revoke.py` and `test_review_reroute.py`. `scripts/validate.sh` accepts `VALIDATE_WORKERS` up to 4 as an opt-in for an idle host; the default stays 2 (`docs/validation.md`). The validate.sh digest in `verification_coverage.py` is updated.

## 3.31.0

Executor routing follows the Artificial Analysis Engineering Index (2026-11) table: size floors XS 31, S 37, M 40, L 45, XL 52 and Haiku 5.5 / Sonnet 5.5 / Opus 5.5 first rungs, with conditional Hydrogen at XS low, S medium and M high only, a frontend bias that moves the size's agy gemini-* rung to rung 1, and Hydrogen no longer a code reviewer (Luna high then Opus low).

## 3.30.1

Cheaper per-command lifecycle polls (#1302). An Office process reads its own start time from `ps` once and reuses it (claims, supervisor identity); start times of other pids are still read live on every check. `repo_identity` asks Git for the toplevel and common dir in one `rev-parse`. A lane-gate test that made 467 subprocess calls now makes 242.

## 3.30.0

Hermes is a reviewer again (requirement r3, accepted risk): `adapters/seed/hermes.yaml` restores the reviewer profile with `--yolo --accept-hooks` and no `--in`, and a post-run fingerprint detects, but cannot prevent, worktree writes. The vision profile returns too (7b2a3ffc^ form: `--toolsets file,terminal,vision --in {sandbox_dir}`, headless and pane); capabilities stay [builder, review], so vision needs its conformance proof. The completed=true readback from 7b2a3ffc stays.

## 3.29.0

Onboarding asks one harness-preference round when installed harnesses run the same model (Hermes and claude both run Sonnet): `office onboard --harness-preference office|keep|recommended`. Recommended derives `routing.harness_preference` weights from monthly USD per harness and provider, shows the arithmetic, and records the overlap as seen so it is not asked again. `office onboard --json` lists Hermes providers by name and status only.

## 3.28.19

Fastlane (#1297). The orchestrator can lead a task itself, inline or with its own cheaper subagents, instead of Office routing an executor. An independent code review is always required.
- **Flag:** `office start --fastlane` forces it at any size or risk, and `--no-fastlane` turns it off. The choice is pinned in `gates.fastlane`.
- **Default:** without a flag, Office uses fastlane for XS tasks at low risk. Otherwise it needs all three checks to pass:
  - quality: `inline_quality:` names the orchestrator's route, and that route meets the task size's executor floor
  - time: no tasks could run in parallel
  - cost: a measured `inline_advantage`
  
  If Office is not sure, it delegates. It never chooses fastlane on unknown or elevated risk.
- **Overflow:** the orchestrator context passes `orchestrator_context.threshold_tokens` (now 250k), or the task touches files outside its scope plan. Either one rides the existing `ctx.high` notice and makes every later task delegate. The handoff tells the orchestrator to compact inside Herdr. Elsewhere it only suggests compacting.
- **No executor route:** a task the orchestrator leads does not need an executor route to qualify. In that case Office records the orchestrator's own `inline_quality` route, which is also where work goes if fastlane overflows. If that route is missing too, dispatch refuses and says why.
- **Cost:** the economics ledger reads Claude subagent transcripts as `root-subagent` and counts them toward the led task. Inline route records say whether cost is measured.

## 3.28.17

Gemini 3.8 Flash is retired (Rico, 2026-11-19): a shipped deny covers every effort in all nine policy roles, and its catalog rows stay as history. A user can still lift it with `office route neutral`. The shipped visual reviewer seed is Hydrogen@high > Terra low > claude Opus low > agy Sonnet medium (claude Sonnet medium fails the visual role floor). Hydrogen still needs the user's exact allow, so without it Terra low judges. Tests that used Flash as a generic agy route now use live routes.

## 3.28.16

Gemini 4 Argon low is registered (non-dispatchable, effort confidence unknown). Exact agy probes pass for Argon low, medium and high (#690).

## 3.28.15

Hydrogen@high can review visuals. agy's vision launch uses plan mode, and the vision probe reads a pane-hosted supervisor's captured stdout from the dispatch dir.

## 3.28.14

Main is green again (#1273). A plan-reviewer re-pin records the pin's actor: an unquoted `office review plan --as` is the orchestrator's, as #1115 made it for code reviewers, not the user's. Tests that set routing policy in a run's pinned config now set the live policy (#1120). Tests that submitted an empty tree now make a real change or submit `--no-change` (#1138). Eighteen new test modules get their inventory and legacy-table rows. The plugin install contract test skips system events Claude Code 2.1.326 sends before `init`. Its scoped-gate pin is updated. Two check tests set a quiet-host load factor that the `env` fixture then wiped, so a busy host turned their failing check into UNAVAILABLE; the factor is now set after `env`. The visual readiness 502 probe test uses a fake clock instead of a 0.3s wall-clock window.

## 3.28.13

Convergence verdicts no longer lost or stale (cluster C2, #1242). A lane RECHECK that also has a finding no task owns still sends the owned findings to their tasks (#1220). An ownership amendment assigns that unowned finding to the task that now owns its file (#1135). A lane APPROVED records the contract versions the reviewer saw, and a review still running is not carried over to a same-tree recompose after an amendment (#1036). Revoking a lane review also closes its self-review subagent gates that were not yet supervised, and `office close` names the open gates it waits on (#1202). `close --handoff` and `close --landed` keep the stored convergence and integration state, so a later `office land` still sees them (#1227). In a rebased run, a restack conflict with a dependency launches the executor with the conflict recorded instead of refusing every relaunch (#1035). The convergence brief lists each task's commit and message and marks `office:` commits as Office's own (#360). Also repairs the #1138 regression in the added-task review test (it now submits `--no-change` with a code review).

## 3.28.12

Route probe reads work under any row factory (#1160). The probe and trial counts (`allocation`, the rolling trial window) read rows by position, so `reserve()` failed with `KeyError: 0` on a connection whose row_factory returns dicts. Office's own connection uses `sqlite3.Row` and was not affected. They now read the first column whatever the row type. A reservation test now runs reserve, in-flight refusal and stale expiry under a dict row_factory.

## 3.28.11

Claude reviewers hand back with `office review submit` (#1268). Their grant allows only the exact `office review submit --file <dispatch>/review-submit.txt` command, but the review brief offered stdin too. On 3.28.9, one reviewer piped its review in and was denied, and another had chained commands denied, decided Bash was off, and never tried the submit. Both fell back to the reply file. The brief and prompt now name only the submit file and the exact command, run on its own, and say a denial of any other command does not cover it.

## 3.28.10

Routing pins and quota walls (#1243). A launched reviewer that fails (empty reply, model_not_found, 402, quota) is a no-answer that falls back instead of EVIDENCE_BLOCKED, a failing pinned reviewer is dropped with a notice, and `office review L-T1 --as` recovers a lane or visual gate blocked that way (#1139, #1218, #663). Review pins record who set them and emit a route-change notice (#1115). The live user routing policy wins over a run's pinned copy, so `office route clear` reaches running runs (#1120), and `office config quota.reserve_percent` shows the per-role reserves that apply (#1116). pi pins resolve a bare model alias to its provider/model slug or refuse (#1185). A quoted `amend route` qualifies like a quoted `--as` (#858), RECHECK `next:` no longer offers a `--resume` that requalification would refuse (#752), and an amend refused for its route names `office amend route` instead of `office dispatch` (#814). Regression test for pi's credit-balance wall (#771).

## 3.28.9

Self-review proof and submit gates (bug cluster C4). The revert-and-fail proof keeps pytest option values, drops xdist distribution with `-n`, reverts every non-test source including templates like `.lava`, and names environment failures instead of calling them test failures (#1122, #1124, #1129, #1174, #1241). A check that could not run is never pre-existing (#1175). The combine commit for multi-dependency bases is deterministic (#1113). An unchanged-tree submit on a task with accept criteria needs `--no-change` and independent review (#1138). Blocked hints name the actual preflight refusal, and an open finding at the round cap is the orchestrator's decision (#1130). An ack-only rerun restacked with the same patch keeps its self-review ledger (#1127). The lane review brief says the consumed ledger is never in the tree, so its absence is not a finding (#576).

## 3.28.8

The Claude reviewer add-dir prompt is answered on the live screen (#1260). 3.28.7 stopped passing the state home, but the live pane draws a blank line between "Adding a new directory:" and the path, so Office read no path and left the prompt for the run's own dispatch dir unanswered. The path reader now skips blank lines before the path.

## 3.28.7

Claude reviewers no longer stall on "Adding a new directory" (#1239). Current Claude Code asks once per untrusted `--add-dir`. Reviewer and vision launches added their dispatch dir and all of Office's state and data homes, so a reviewer pane stopped at a prompt Office did not recognise, then at a second one for the whole state home. Reviewer read roots are now the run's own state dir plus the guidance dirs. Office answers the prompt ("Yes, add it", session only) only for a directory it owns for the run, and several in a row. It never answers for the state home or any other directory.

## 3.28.6

Stale root wake shown as detached (#1237). A pane that resumed or started another run moves its orchestrator binding there, but the old run's wake row still named it, so `office status` printed `wake: armed` for an unrelated agent's pane and guidance dropped the `office wait` step. Delivery already refused that pane. Status now prints `wake: detached (...)` with the awaiting-attachment count, and guidance treats the run as unarmed until `office resume` from its orchestrator.

## 3.28.5

Per-task self-review audits on XL only (#1233, Rico 2026-11-17: "Separate panes on XL only"). A new run funds Office's own per-task audit, a separately routed reviewer session before the convergence review, on XL only (`review.self_review_audit_gears`, pinned at start). S, M and L tasks go back to the executor's in-session fan-out: the focused self-review starts one subagent per lens in parallel, with the same ledger and one round. XL keeps its audits and the Goldfish plan review. Runs started earlier keep auditing S through XL.

## 3.28.4

pi reviewers hand back with `office review submit` (#1231). The pi reviewer pane form never gets bash, so every pi review fell back to the reply file. Office now writes a per-dispatch pi extension that registers one tool, `office_review_submit`, which runs exactly `office review submit --file <dispatch>/review-submit.txt` with no shell, the same narrow grant codex and claude reviewers get. bash stays off and the headless pi reviewer keeps its vetted read-only argv. opencode and agy reviewers still hand back by reply file.

## 3.28.3

Orchestrator waiver at any RECHECK round (#1228, Rico 2026-11-17). `office waive <lane> --reason` is accepted at any round whose review returned RECHECK, not only at the round cap, with the same substantive-reason rule; the verdict stays RECHECK and landing still needs the user. Repairs that RECHECK routed and that have not started are recalled to their accepted revisions; a repair already running or submitted is refused (`repair-in-progress`).

## 3.28.2

Dropped lane review recovery (#1228). A lane review that closed stale with no verdict (a member changed while the reviewer was working) is no longer carried by a same-tree recomposition, which left the lane "reviewing" with nothing running: the recomposition starts a new review. When no recomposition is coming, `office status` names the recovery and `office review <lane>` re-runs the dropped review on the current composition. The dropped reply is never recorded.

## 3.28.0

Reviewer dispatch rewrite (#1191). A reviewer that fails to settle is replaced on the next route by one `review_fallback` job and a whole failed chain is re-dispatched once; a revoked reviewer ends `REVOKED`, not as a failure; every reviewer role reads one pin helper; reviewers launch async with a packet, lease and session id and run on a detached snapshot; `office review submit` is the one completion transport. `scripts/review_no_verdict_rate.py` reports the no-verdict share of done review gates from `runs.db`.

## 3.27.1

Quoted route overrides. `office route override` also accepts `--rico-quote "<verbatim words>"` with `--quoted-at "YYYY-MM-DD HH:MM"` (Manila): a non-worker caller relaying the user's real words issues a receipt without a terminal or the 'authorize' prompt. Workers (`OFFICE_DISPATCH_ID`) are still refused, the quote must be non-trivial, not future and within 24h, and every other check is unchanged. Receipts record issuer kind (terminal or quoted), quote, quote time and `HERDR_PANE_ID`, all in the HMAC body (older receipts keep their original body), and `--list` shows them.

## 3.27.0

The agy Hydrogen reviewer launches in a Herdr pane like the worker (#1027 parity), with plan mode as the write barrier. The pane hosts the same headless `agy --mode plan --print` run (`interactive.supervisor: true`, `wall_cap: true`) and Office captures its stdout as the reply, so no agy permission setting is relied on. The profile keeps `routes: [gemini-4-hydrogen-high@high]` and `verify_worktree_unchanged`, passes no permission bypass, `--mode auto` or `accept-edits`, and a stalled pane ends at `max_minutes` as a reported no-verdict result. Headless stays the fallback when Herdr is unusable. The adapter hash changed: rerun `office doctor --probe-route agy/gemini-4-hydrogen@high` after the reinstall.

## 3.26.0

Credit reporting and an agy-wide cooldown (#1195). The agy probe reads agy 1.5.x's keychain token, reports the AI credit balance, and reads low credits as exhausted. An agy `RESOURCE_EXHAUSTED` or AI-credits failure now sets an agy-wide cooldown instead of cooling one route. The PR gate maps hyphenated scripts to their underscore test modules, so `scripts/agy-usage.py` selects `tests/test_agy_usage.py`; a hyphenated script with no matching test still fails closed.

## 3.25.0

H5 (Rico 2026-11-15): Hydrogen also reviews plans. `plan_reviewer` joins `code_reviewer` in the Hydrogen review roles, with the same gates: only the exact `agy/gemini-4-hydrogen@high` route, only under the user's exact allow for that role, behind a fresh exact probe, through agy's route-scoped read-only `reviewer` profile with the before/after fingerprint (a plan review fingerprints the run's repo root). With that allow, `roles.plan_reviewer.preferred_seed` accepts the route. Visual review stays closed: agy's `vision` profile runs with `--dangerously-skip-permissions` and no worktree check, so it has no write barrier. The `office route policy` header and `office route allow` message now say an allowed Hydrogen route also needs a fresh exact probe. Integration review stays closed.

## 3.24.1

Codex visual reviewers can hand back with `office review submit` (#1186 follow-up). The codex `vision` profile now carries the same `submit_grant: codex-rules` and trusted dispatch dir as the code reviewer, so the one exact submit execpolicy rule applies. Claude visual reviewers already had the #1186 shell, and agy visual reviewers run with a full shell.

## 3.24.0

Claude reviewers get a shell (#1186). `--restricted` dropped Bash unless `--tools` named it, so the #1030 `office review submit` allow never applied and reviewers read code without running anything. Reviewer and vision profiles now name their tools and, where Claude Code's OS sandbox runs, pass sandbox settings: built-in read-only commands (git log/diff/show, ls, cat, grep, find) and targeted test runners (pytest, `pnpm test`, `npm test`, `node --test`) run sandboxed with no network and no writes outside the dispatch dir and temp; only the exact submit command runs outside the sandbox. Hosts without a sandbox keep the submit-only shell.

## 3.23.1

H4 follow-up (#1178): a pinned Hydrogen code reviewer (`office dispatch --review-as`, `office review --as`, rerun and the review gate's pin checks) needs only the run, not a task scope, since a reviewer has no task size; it still needs the exact `code_reviewer` allow and a fresh exact probe. An executor still needs its classified task.

## 3.23.0

H4 (#1178): the Hydrogen code reviewer now actually dispatches. agy gains a headless, read-only (`--mode plan`, no permission bypass) `reviewer` profile with `verify_worktree_unchanged`, scoped by the new profile field `routes` to `gemini-4-hydrogen-high@high`, so no other agy model gains a reviewer launch form (candidate building, `office route policy`, `office harness validate`/`smoke` and `build_argv` all honor the scope). An unsized Hydrogen allow no longer carries a size scope that refused size-less reviewer routing. A manual `--review-as` no longer stands in for the user's exact `code_reviewer` allow. `office route policy` reports a missing harness or launch profile for every role, not just executors.

## 3.22.3

Research (#1168): Hydrogen shadow-review results, dispositions and escapes for live PRs #1172, #1173, #1176 and #1177; the shadow lane surfaced #1178.

## 3.22.2

`office route policy` no longer repeats "dispatches (dispatches (" on user-allowed Hydrogen rows. Adds the H3 Hydrogen code-reviewer learning (#1168).

## 3.22.1

H3 follow-up (#1168): a `preferred_seed` may order a catalog-disabled route that the user exactly allows for that role. So `agy/gemini-4-hydrogen@high` can sit in the code-reviewer order, while routing still enforces the Hydrogen exact-probe veto. `office route policy` now shows that route as a voting code reviewer, not as a canary trial.

## 3.22.0

H3 (#1168): `agy/gemini-4-hydrogen@high` may serve as a voting `code_reviewer` when the user exactly allows it, and it still needs a fresh exact probe pass. Every other reviewer, planner and worker role keeps the Hydrogen veto.

## 3.21.0

Hydrogen S executor canary (#1168): `routing.hydrogen_trials.canary_tasks` (0..10, read from the live config, shipped default 0) makes an eligible low-risk S task prefer the user-allowed `agy/gemini-4-hydrogen@medium` until the budget is booked, one per run, then routing reverts to normal scoring; canary rows are hidden from the trial path's window and per-run count (#1169, #1171). agy maps effort `xhigh` (#1169). Research: out-of-band Hydrogen shadow-review lane and planted-bug scorecard in `research/hydrogen-shadow/` (#1170).

## 3.20.2

Research only (#862): AA v5.0.1 evidence sidecar, read-only Office outcome extractor and A/B/C shadow calibration replayed on local outcomes. No winner over a base rate; production v4.3.2 scoring, floors and #1143 policy unchanged (#1144).

## 3.20.1

Honor exact, size-scoped user allows when admitting Hydrogen executor candidates (#1166).

## 3.20.0

An exact user allow of an agy Hydrogen executor route now dispatches as a normal executor route (exact probe pass required, no canary reservation, S/M/enabled/risk checks skipped) and `office route policy` says so (#1163, #1162).

## 3.19.3

Strengthen manual Hydrogen routing and dict row factory regression coverage (#1158).

## 3.19.2

`route_probe` cache and reservation reads now build dicts from `cursor.description` so callers passing a plain `sqlite3.Connection` without `row_factory = sqlite3.Row` (such as `routing.route` -> `hydrogen_trials.manual_conformance` on rerun) no longer crash (#1156).

## 3.19.1

`office route policy` unsized Hydrogen rows now note when the automatic canary is disabled, and `tests/test_routecmd_hydrogen.py` pins `dispatches is False` vs `dispatches is None` (#1151).

## 3.19.0

agy identity readback for exact conformance probes: the probe adds `--output-format stream-json --effort <effort>` (probe launch only), reads the model from the first `init` event, derives effort from the slug's tier suffix and checks the reply from the result event. agy rows no longer refuse with `no-identity-readback`; dispatch argv is unchanged.

## 3.18.1

`office route policy` no longer says `office route allow` makes a Gemini 4 Hydrogen route dispatch (#1147, #1149). Hydrogen rows now name the canary veto: the role, the exact agy effort for each size, the `routing.hydrogen_trials` limits, and the exact conformance probe they still need. The view also says that agy probes currently refuse with `no-identity-readback` (#1148), so enabling the canary alone does not open it. Follow-ups: #1151.

## 3.18.0

#1143: owner-approved XS–XL executor peer rungs, narrow Terra High M policy, verified account/pool quota cooldowns, identical RECHECK escalation and append-only atomic 3-in-20 Hydrogen S/M trial ledger. Hydrogen remains OFF pending real conformance and fallback evidence; XL, visual review and authorization safety are unchanged.

Stage Gemini 4 Hydrogen Low/Medium/High/Xhigh as external-evidence, non-dispatchable Antigravity executor routes with missing pinned AA v4.3.2 scores and owner-approved advisory XS–XL seeds (#1142, #1143). Correct source provenance disclosures so third-party slugs never masquerade as local conformance; add exact-effort/argv, role safety, lineage, benchmark-isolation and distribution-parity tests. No Hydrogen canary, score cutover or visual-review replacement is enabled.

## 3.17.0

Registers Claude Fable 5.2 (`claude/claude-fable-5-2@low|medium|high|xhigh|max`) as a gated, planner-only, non-dispatchable catalog model (#1133). Its AA v4.3.2 scores are null; AA v5.0.1 scores are reference evidence only and never drive selection (#862). A hard role boundary refuses Fable for every non-planner role and for planner until an effort is separately qualified, including under user allows, aliases, `--as` and signed policy overrides.

## 3.16.0

Each run shows live on a display-only herdr-projects board card (`docs/board-card.md`): the key comes from rico-mode (`OFFICE_BOARD_CARD`, `office start --card`), or Office adds its own whenever the board is installed, never two per run. The card carries the run's state (blocked says "answer in rico-mode"), progress, the plan, every executor and reviewer route with its fallbacks and reasons, and every review round with its findings. New `office card status|link|sync`; config `board.card: auto|off`.

## 3.15.63

Fixes from this run: #1087, #1086, #1084, #1083, #1085, #1068, #958, #1081, #1082, #567, #758, a per-role quota reserve default, and SKILL.md back under its size budget.

## 3.15.62

`office route policy --effective` names each route's per-size states when they differ from the unsized verdict (#1099). A user role rule written after a run pinned its policy reaches that run's next routing decision, and `office route allow|neutral|deny` says so (#1100). `office route clear` says a run that pinned the rule keeps applying it until `office config --run <id> --apply-routing` re-pins it. The pi registration test reads status for the run it started, not a bare status (#1107).

## 3.15.61

Reviewer re-prompt counts a written reply file or an agent reported working as submitted rather than stopping on held scrollback (#1106 H4).

## 3.15.60

A reused route that a user deny now rejects is dropped and the rerun re-picks from the approved plan (recorded as a route change); `amend route --auto` clears a stale reroute on the parent dispatch; status shows the route the next launch takes from the same selection the rerun uses, and a planned route that will not run is shown with its rejection reason, never as `(planned)` (#1106 H3).

## 3.15.59

A lane visual review now needs one OBSERVATION line per screenshot (no bare APPROVED), and the reviewer infers which UI sections must be shown from the acceptance and plan, reporting uncovered ones as findings (#1078).

## 3.15.58

Orchestrator guidance: walk a UI lane yourself while its convergence and visual reviews run, then route your findings with the reviewers' (#1077).

## 3.15.57

Executors on a harness whose adapter sets subagents: false (opencode) are told to do their task and self-review in their own session, instead of starting a subagent that can hang (#1074).

## 3.15.56

A free-tier route that hits its usage limit again the same day, with no known reset time, now gets a doubling cooldown (capped at local midnight) instead of being re-picked every half hour (#860).

## 3.15.55

The self-review revert proof now finds the pytest command in checks like 'uv run --with pytest pytest ...' instead of taking --with's package value as the runner (#1072).

## 3.15.54

The convergence review brief now tells reviewers that a check failing only because their read-only checkout has no provisioned environment (.venv, packages) is not a blocking finding against the work (#1044).

## 3.15.53

In a v3.1 run, a superseded plan-review round's late result no longer queues a review for a revision the orchestrator vetoed with --no-review (#962).

## 3.15.52

A just-queued self-review subagent gate is no longer reported as a stall: its lane's convergence review job owns it (#961).

## 3.15.51

A lane convergence review whose job failed or ended without settling it is now settled UNAVAILABLE, so office resume and the fallback can run it again instead of it staying queued (#1022).

## 3.15.50

A failed scripted visual step (a click that timed out, a state that never appeared) now reaches the lane's vision reviewer as evidence with a screenshot instead of an automatic RECHECK (#384, step 1).

## 3.15.49

- test: retire the exhaustive model-roster and duplicate tests, with a traceability record in `docs/test-retirement.md` and an inventory check (#871 PR C, #1037).
- chore(ecosystem): raise the hub (247 -> 250) and auto-adapter (53 -> 55) skill line budgets to what main ships; the trim is tracked in #1025.

## 3.15.48

Credit-limited routes can carry an opt-in daily dispatch budget (quota.daily_dispatch_budget); at the budget the route reads as quota-exhausted so reviewer chains fall through, with a warning at 80% (#831).

## 3.15.47

A reviewer the orchestrator revokes is no longer recorded as a route failure, and no fallback reviewer is started for it (#1007).

## 3.15.46

office dispatch and inspect warn when a --review-as pin has no effect because the run's gear runs no code review (#727).

## 3.15.45

Orchestrator guidance adds idle-only outcome QA: progress and required gates first, small optional QA slices only while waiting, never a gate (#904).

## 3.15.44

When a contract amendment already covers a worker's scope request but could not be confirmed delivered, status, the undelivered notice and office answer now name office answer as the way to resume the worker instead of contradicting each other (#799).

## 3.15.43

A herdr agent that is working on its brief, with the pointer no longer in its composer, no longer triggers a 'brief pointer did not land, re-prompt it' notice (#583).

## 3.15.42

The amendment authority filter no longer refuses text that names an email field or address; only outbound email phrasing (email the users, bulk email, emails to customers) counts as an authority action (#543).

## 3.15.41

An amendment that changes only a task's visual.url or visual.start keeps the accepted task accepted and reruns its lane's visual capture, with no executor and no round spent (#728).

## 3.15.40

office close --handoff <pr> closes a run whose blocked integration was composed by hand, recording integration_composed_by_hand; the close refusal names the unapplied amendment (#729).

## 3.15.39

office status keeps an open executor's stop signal, or an executor pane idle without submitting, as a blocker: line with its resolving next: until it resolves (#671).

## 3.15.38

A contract amendment's ripple delivery tells each dependant which task's contract changed and that it is not theirs, instead of telling it to apply the amendment (#960).

## 3.15.37

Plan submit now shows a planner route entry that routing dropped as a notice, and office queue help says pausing a whole run also holds its integration checks.

## 3.15.36

A dependent task's base now composes sibling tasks' appends to the same declared shared: registry as their union instead of refusing the dispatch with dependency-conflict (#537).

## 3.15.35

`office model verify <harness>/<model> --evidence <run>/<task>` promotes a model added with office model add to a local-evidence: source on cited acceptances under independent review; explicit only (#656).

## 3.15.34

`office amend route <task> --auto --quote "<words>"` clears a pending task's declared route so it routes automatically again, and records the change (#977).

## 3.15.33

`office config --run <id> --apply-verification --quote "<words>"` re-pins a running run's check timeouts and check concurrency from the config files, and `office config --run <id> <key>` shows the value the run pinned (#755).

## 3.15.32

A task's worktree setup that exits 127 (command not found) now stops the dispatch with an office doctor hint instead of launching an agent without dependencies; other setup failures stay a notice (#364).

## 3.15.31

Resubmitting a task's accepted tree unchanged (for example after an amendment demoted it) is empty work: no self-review ledger is owed, and the revision records an empty exemption (#781).

## 3.15.30

Adapters can set `quota_probe.unknown_is_unlimited: true` so an unknown quota reads as full headroom; routing stops skipping harnesses that have no probe (#1002).

## 3.15.29

- feat(review): narrow grant (Rico-approved). claude and codex reviewers may run exactly `office review submit --file <own dispatch dir>/review-submit.txt` and nothing else: an exact claude allow plus explicit read-only Bash denies, and a per-dispatch codex execpolicy rule. pi gets no grant (#1030).

## 3.15.28

- feat(review): `office review submit` (stdin or --file) lets a reviewer hand back its verdict for any review kind. It validates the reply for its gate, records it at once and ends the reviewer's wait. Reviewers get only a per-dispatch submit secret, no other Office authority (#1030).

## 3.15.27

- feat(brief): one neutral executor-brief line allows the harness's subagents for the task itself at the executor's discretion. Scope, checks and submit stay its responsibility (#1031).

## 3.15.26

- feat(wake): the root-wake prompt is one line, `Run <id> (through event N): <what changed>; next: <action>. Run office --run <id> context.`. The standing rules moved to SKILL.md (#1029).

## 3.15.25

- chore(harness): remove the gemini harness; agy replaces it (#1028). agy's Gemini models, the gemini model-family floor and agy's ~/.gemini token paths stay.

## 3.15.24

- fix(convergence): a lane finding code is unique across its gate kinds, so `office disposition L-T1:F11` cannot miss a same-coded visual finding (#398).

## 3.15.23

- test(convergence): the retract-in-ingest test expects four convergence reviews, since #768 re-reviews a same-tree recomposition after a contract change.

## 3.15.22

- fix(convergence): a same-tree recomposition after a contract or acceptance change is reviewed again, not carried (#768).

## 3.15.21

- fix(convergence): an EVIDENCE_BLOCKED lane whose block is not the visual capture names `office resume`, not a visual capture amend (#870).

## 3.15.20

- fix(preflight): the stale-ledger line never prints two identical shas (#806).

## 3.15.19

- fix(convergence): a full sha matches an abbreviated composed commit (#893), and a stated commit with the composed commit's tree is the same review (#782).

## 3.15.18

- feat(amend): a live run can amend its PR options after the user confirms (#937).
- feat(land): ordered batch landing across runs and PRs composes and runs the full suite on a branch before advancing main (#943).
- feat(gear): opt-in greenfield lean gear with one strong executor and a final convergence review (#936).
- feat(executor): a per-executor context cap (default 200k) signals the orchestrator; Office never rotates on its own, and `office executor-context <task> rotate | continue | threshold` records the decision with a durable handoff (#939).
- fix(plans): a check with command substitution is no longer misreported by the plan validator (#905).
- feat(wake): auto-wake for non-Herdr Claude Code orchestrators through the bound root's Stop hook (#940).
- fix(doctor): fail when headless Chromium cannot launch, and disclose a skipped visual review at closeout (#942).
- feat(closeout): label each acceptance criterion as verified live or against fakes (#945).
- fix(route): `office route policy --effective` agrees with `dispatch --as` (#899).
- fix(quota): retry a 20s quota probe timeout and fall back to the last known quota (#941).
- feat(status): per-task tokens and cost in `office status`, Codex included (#944).
- fix(guide): the `next:` line names a rerun while the worker is still live (#913).
- refactor(review): new runs default to one-round, one-subagent executor self-review with a test-strength lens and an automatic revert-and-fail proof; security review moves into convergence; v3.1-pinned runs are unchanged (#938).
- feat(status): a nonblocking `oversize:` signal when a dispatch's observed context, wall time or cost outgrows its size class (#917).
- fix(preflight): accept a low-risk `fixed` disposition without a test path (#908).
- docs(onboarding): the missing-CLI question is asked once per session, and the origin probe tells GitHub, checkout and index installs apart (#927).
- feat(plugin): the plugin ships a curated 16-skill set with the original full `/auto-office` and a standalone `/auto-review`, generated into `plugin-dist/` (#926).

## 3.15.17

- fix(panes): a vision conformance probe pane is labelled "vision probe" and closed once its reply is read (#910).

## 3.15.16

- feat(queue): `office queue pause run:<id>` holds the run's automatic integration checks until `office queue resume` (#800).

## 3.15.15

- fix(watchdog): a dispatch in a reused pane reads only the output below its own setup line, so a revoked executor's usage limit never stalls it (#753).

## 3.15.14

- fix(review): a FINDING that quotes `verdict ==` no longer hides the reply's VERDICT line (#894).

## 3.15.13

- test(review): three route-refusal tests use kilo, a harness with no reviewer profile, as their builder-only example. #993 gave pi a read-only reviewer profile, so the old pi example launched and failed preflight instead of being refused.

## 3.15.12

- feat(review): reviewers launch like executors. pi reviews in a Herdr pane (its pane form may write only its reply, and the worktree guard still applies), and its read-only headless form is the CLI fallback. A pane-capable reviewer that ran headless is announced in status (#1027).

## 3.15.11

- fix(routing): an exhausted route (0% headroom) is never within the quota reserve, even when a run pins `quota.reserve_percent: 0`, so Codex at 0% weekly no longer stays the first reviewer.

## 3.15.10

- fix(routing): an ineligible planner `route:` entry drops alone with a notice. The eligible ones keep the planner's order and slots (#875).

## 3.15.9

- fix(review): a Herdr pane reviewer that hit its harness quota wall (the adapter's own signature in the pane's last lines, e.g. opencode "Free usage limit reached") moves the chain to another harness before any re-prompt.

## 3.15.8

- fix(checks): a check whose interpreter lacks its own test runner (`python3 -m pytest` with no pytest) is UNAVAILABLE with the fix, not CHANGES_REQUIRED (#739).

## 3.15.7

- fix(review): a reviewer routes from the run's current pin, not the snapshot its job loaded, so an `--apply-routing` re-pin reaches self-review subagents inside an in-flight convergence job.

## 3.15.6

- fix(config): `office config --run <id> --apply-routing --quote` re-pins the `quota` block too, so a lowered `quota.reserve_percent` reaches a live run.

## 3.15.5

- fix(config): a stale preferred_seed entry in another role no longer blocks config writes or `office route allow`. Only seeds the edit changes are validated, and an unchanged stale seed is a warning naming the command that replaces it (#874).

## 3.15.4

- fix(land): a GitHub error while reading required checks (rate limit, 5xx, network) is `checks-unavailable` with a retry and stale-gh-cache hint, never `checks-failed` pointing at `office rerun` (#772).

## 3.15.3

- fix(land): restack reads the pushed task branch head. A failed accepted-revision push leaves an ancestor that is a safe lease (#538). A head pushed by hand per `next:` whose tree is the accepted revision merged with the base is adopted instead of re-conflicting, and `next:` names `office close --landed-externally` (#676).

## 3.15.2

- fix(convergence): a stacked task's in-place edit of a `shared:` file composes when the composition still holds the file exactly as the task's recorded base (#773); sibling edits are still refused. The `next:` hint no longer says to serialize tasks that already depend on each other.

## 3.15.1

- fix(start): `--no-prs` skips the unsafe-run-base refusal, and explicit `--base` is documented and shown in `office start --help` (#730).
- feat(model): `office model add --role` registers a reviewer like an executor; `pi/gpt-6-luna@high` is a read-only reviewer whose whole rendered command is allowlisted (#993).
- fix(wake): stop duplicate "new lifecycle transitions" wakes. A newer actionable wake is held (default 180s, `OFFICE_WAKE_COALESCE_SECONDS`) while the previous one is delivered but unobserved, then one wake carries the latest event id when the root observes or the window ends; queued/running gate progress no longer changes the wake signature. #723's at-least-once delivery is kept (docs/root-wake.md).
- fix(install): Auto Office is not on PyPI, and the `auto-office` name there is an unrelated project. The install check, README, docs and CLI hints install from `git+https://github.com/Hikari9/auto-office`, and `office update --check` reads the release from GitHub main instead of PyPI.
- docs: point run gear executor slates to policy and clarify the truncated Sonnet fallback (#963).
- fix(skill): the install check's consent stays the native **Install the CLI** choice (#924), not a separate approval stop; the legacy release-identity test and the orchestrator reference follow it.
- test: cover route amendments without a worker environment (#963).
- test: cover review-only reruns when the preferred alternate route is unavailable (#963).
- fix(status): show pre-existing check failures alongside the accepted revision (#963).

## 3.15.0

- Orchestrator stalls: office resume arms root auto-wake by default (--wake-off opts out) and status shows whether wake is armed; queued-too-long, stalled and closed-unread reviews raise a wake event with a next: line (#922, #919); no false stalls for panes waiting on monitors or running self-review subagents (#895); a written reviewer reply is ingested even while the pane reads busy (#918); the office CLI exits 75 with a retry message mid-reinstall and records office.reinstalled (#920); route.recovered event and status line when a quota/auth-avoided route is available again (#921, #946).
- fix(visual): refresh proven reviewers immediately, probe eligible fallbacks beyond four, preserve rejection reasons in status, and share lane-review helpers (#910).
- fix(questions): worker brief prefers durable office raise; the real AskUserQuestion menu from rock-pages e789954a T6 is pinned as a wake fixture, since the footer parser already detects it (#911).
- fix(jobs): terminal outbox rows keep their claim token as provenance, restoring the #705 squash-close close-replay contract after #883 (#898).
- test(review): realign the codex Enter-recovery fixtures with #882's composer behavior so the review-reprompt tests pass again (#898).
- fix(plan-review): a stale PASS ends plan review while a stale round keeps open defects and ATTENTION blocking, the round-budget rule is one shared helper, and a round already in flight reviews an amended revision without re-queueing (#892).
- test(gates): run-check fixtures fail with the task's change, not on base, and the #809 M executor slate is read from effective policy instead of a frozen tuple (#892).
- fix(amend): `--as` is refused on every amendment except `office amend route` with nothing recorded, and `amend route` refuses any plan-amendment flag given a value, empty or not, rather than dropping it, with the drift guard derived from the parser; an executor, including one in its task worktree without its dispatch env, cannot record a route change through `amend route` (#896).
- fix(gates): full-suite checks run under `verification.full_suite_timeout_seconds` (default 7200) only when the command is exactly `scripts/validate.sh` or `./scripts/validate.sh`, alone or with `--full`; launchers, `env`, chains and redirections keep `check_timeout_seconds`. A check timeout names its limit and the setting to raise, and only Office's own kill records a timeout (#897).
- feat(plugin): ship the root auto-office skill in the Claude Code plugin, with CLI-detect onboarding that gates the PyPI install on the user's choice (#914).

## 3.14.0

- catalog: `codex/gpt-6.1-terra` low, medium and high are dispatchable on recorded `office doctor --probe-route` passes (codex-cli 0.163.0, 2026-10-27); none, xhigh and max stay probe-eligible.

## 3.13.0

- refactor(policy): externalize executor/planner size slates, benchmark floors, restrictions and authorized exceptions into one validated catalog policy (#871 PR A).
- test(contracts): lean policy-driven runtime contract suite with handwritten metamorphic oracles and fault-injection proofs (#871 PR B).
- test(gate): switch ordinary PR validation to the lean contract suite and affected-domain selection, with truthful scoped attestations (#871 PR C).

## 3.12.0

- fix(routing): demote provider-wide quota pools on usage limits and reject unsafe live reroutes (#860).
- fix(rerun): make stale accepted dependent reruns actionable and serialize restacks (#856).
- fix(close): stop claimed integration checks and prevent retries after an externally landed close (#836).
- fix(review): treat crashed OpenCode reviewer panes without replies as route failures (#827).
- fix(review): resubmit held Codex brief pointers with composer Enter fix and log reviewer fallback reasons (#790).
- feat(economics): add shadow delegation assessment and sampled efficiency reporting with measured win gates (#502).

## 3.11.2

- fix(validation): compare integration failures against the pinned base, report tracked check mutations, fence stale plan reviews and revalidate accepted-task amendments (#629, #819, #802).

## 3.11.1

- fix(probe): accept printed harness-major route IDs in doctor probes; refuse stale majors before launch (#858, #627).

## 3.11.0

- feat(routing): M executors prefer Haiku 5.5 High with exact audited size-scoped floor exception, retaining independent dispatch conformance and Sonnet operational fallback (#861).

## 3.10.2

- fix(routing): honor harness-major user rules for declared routes and register Argon lineage; align release tests with current routing and catalog policy.

## 3.10.1

- test(gate): run changed-file-targeted `--all` tests for each PR and pre-push; attest scoped Office landing checks separately from the explicit full suite (#854).

## 3.10.0

- feat(catalog): move the shipped model seed to strict, normalized TSV routing and benchmark tables plus YAML provenance; keep legacy in-memory objects, run hashes, lineages, user overlays and policy unchanged (#852).

## 3.9.0

- feat(routing): a user role allow (or exact `preferred_seed` entry) makes a route dispatchable with no proof, qualification or trust gate and overrides a catalog or user-overlay `dispatchable: false`; a runtime route failure is logged (`route.failed`), demoted for a TTL and falls back to the next eligible route; `office route policy --effective` shows what dispatches and why, and `office route allow a,b` reshuffles several routes at once (#845).
- feat(routing): committed role policy is size-scoped allow / neutral / deny from one data file, `catalog/role-policy.yaml` (#850 sections 1-3). Executor follows the #809 slate by size (Haiku, Gemini 3.8 Flash, GPT-6.1 Terra, Sonnet 5.5 on claude and agy, XL Opus on claude only, GPT-6.1 Sol, conditional GLM) and denies Astra and 5.6 Sol/Terra; code and plan reviewers are Luna high > DeepSeek max > Opus low (claude, then agy) with Sonnet medium/high and Opus above low denied; the visual reviewer is Gemini 3.8 Flash low/medium and GPT-6.1 Terra low. User `role_rules` accept `sizes`, `office route allow|neutral|deny|clear --size XS,S` writes them and `office route policy --effective --size XL` shows one size.
- feat(routing): the #809 size slates are the default executor routing (#846, #850 §1 and §4). A sized XS-XL run nominates its slate ahead of a flat `roles.executor.preferred_seed` (a per-size seed you set still wins), slate routes that qualify rank ahead of every route outside the slate (the others stay behind as fallbacks), and an unpinned planned slate whose primary is outside the slate re-routes at dispatch. `status` names the preferred route when a task runs on another. The orchestrator plans every gear, including L and XL; a standalone planner runs only on `--planner dedicated`, routed by run gear: M Opus 5.5 low, Astra low, Argon 4 low; L medium; XL high.
- catalog: register Gemini 4 Argon Medium (unscored, #809 L-only exception) and High (AA v4.3.2 score 53) on agy as non-dispatchable rows pending launch-banner conformance; slugs verified via `agy models` (#809, #850).

## 3.8.2

- perf(test): `office wait` uses a monotonic deadline and a clock/sleeper seam; deterministic wait tests run on a virtual clock (#796, #797).

## 3.8.1

PATCH: #809 conformance follow-up (#841).

- An M run executes a task inline only for a one-task, low-risk run with a structured, strictly positive, beneficial `inline=<n> dedicated=<n> <unit>: <evidence>` estimate (evidence of at least 12 characters and 3 words); zero, negative, non-finite, equal, dearer and placeholder estimates delegate, and S follows the same estimate rule. Runs pinned before the XS-XL gear model never go inline.
- New-run help prefers XS-XL; a historical gear alias prints a compatibility notice and keeps its pinned gates.
- Tests: the scripted-fake routing hides every agy row (Gemini as well as Claude), so a fake worker no longer runs as a real process that drains convergence jobs past an in-process monkeypatch (`test_a_failed_subagent_blocks_convergence_and_spends_no_round` failed about half the runs).

## 3.8.0

MINOR: role-scoped routing policy (#837, advances #627). Backward compatible.

- Policy: role-scoped `allow` / `neutral` / `deny` replaces the `proven` / `valid-unverified` / `quarantined` trust gate. New routes are neutral and eligible; a deny excludes a route for that role only. User config outranks shipped defaults; repo config and `--set` cannot write role rules.
- CLI: `office approve trust` is deprecated: it still runs, records nothing, and prints the new `office route allow|deny` pointer (historical trust acts stay as audit evidence). New `office route policy|allow|neutral|deny|clear|override|migrate`. `office route override` is a user-issued, signed, time-boxed one-off deny override bound to a run, role and route; a quote or orchestrator pin cannot lift a deny.
- Config: new `routing.user_policy.role_rules` and `strict_allow_roles` (user tier only); shipped reviewer `strict_seed` is now `false`. Existing `denied_models` and ceilings keep working unchanged. Pinned older runs keep their pinned runtime.
- Migration: `office route migrate` (dry run), `--apply`, `--rollback`.
- Runtime pinning (#843): a later MINOR or PATCH of the same MAJOR now serves a pinned in-flight run (`version.serves`) and moves it onto its own line at the next idle boundary (`upgrade.auto_adopt`); a live executor no longer strands the run. Only a MAJOR bump, or a line in `version.BREAKING_LINES`, needs `office upgrade`.

## 3.7.0

Rolls up everything landed on `main` since 3.6.6 (the version was not bumped per PR before this release).

- Routing: new-model trials on bounded production tasks, pin-loop fix, strict reviewer seed (#815); quoted override effort ceiling (#818); `routing_seed` no longer hashes `plan_version` (#820); seeded reviewer fallbacks cut by the trust floor are named (#825); Claude effort readback for the conformance probe (#832); no free-route substitution for an available paid preference.
- Catalog: GPT-6.1 Terra with effort-aware 6.1-over-5.6 Sol/Terra supersession (#811); `claude-opus-5-5@low` dispatchable on recorded probe evidence (#835); Pi/Kilo MiMo 2.6 Pro and Flash routes retired (#786).
- Runtime fixes: stalled orchestration recovers with current legal actions (#747); route authority preserved and accepted-task reroutes requalified (#745); squash landing provenance verified before closing runs (#748); runs anchored to durable Git repository roots (#746); fetched bases and dependency composition preserved (#743); review authority packets refreshed and foreign-scope repairs blocked (#742).
- Docs: Codex first-launch trust and hook-review screens (#807); reviewers on luna@high with opus@low the only fallback.
- Versioning: single source `src/office/_version.py`; `pyproject.toml` reads it dynamically; the `VERSION` file and manifest versions are removed; mandatory per-PR semver bump in `AGENTS.md`.
