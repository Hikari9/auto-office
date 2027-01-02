# Review convergence (`convergence-v1`, #337)

This is the operator and implementer reference for the review contract new Auto Office runs use.
It replaces the review policy of `docs/v31-rolling-review-gates.md` and the review sections of
`docs/v31-implementation.md` for new runs. Those documents still govern runs pinned to the `v3.1`
review contract (see [Compatibility](#1-contract-pinning-compatibility-and-rollback)).

Code: `src/office/contract.py` (constants, pinning), `src/office/convergence.py` (lanes, shared scopes,
convergence and visual review, waivers, dispositions, operator decisions, receipts),
`src/office/plans.py` (plan review), `src/office/briefs.py` (`VERDICT_RULES`,
`CONVERGENCE_REVIEW_FORMAT`, `CONVERGENCE_PLAN_REVIEW_FORMAT`, planner and executor guidance).

The design in one sentence: executors build and self-check inside an ownership envelope, and
independent review happens once per ownership/composition lane on the composed result, with a round
ceiling (three by default) and every user-owned decision surfaced at once.

## 1. Contract pinning, compatibility, and rollback

| Fact | Detail |
|---|---|
| Where a run records its contract | `gates_json.review_contract`, written at `office start` and never changed afterwards. |
| Run with no recorded contract | Started before #337. It stays on `v3.1` permanently. |
| Default for new runs | `convergence-v1`, from `review.contract` in `config/config.default.yaml`. |
| Rollback | Set `review.contract: v3.1`. It affects runs started afterwards only. A started run is never reinterpreted. |
| Moving old work to the current contract | `office start --from-run <run>` (below). Never an in-place rewrite. |
| Stored verdicts | Never rewritten. A `v3.1` verdict is displayed with its label, for example `PASS (v3.1)`. |
| Initial-only plan review (#418) | Ships in Auto Office 3.4. A run on the 3.3 line keeps 3.3's plan-review behavior until `office upgrade` moves it. The upgrade is refused while its plan review waits on an `office decide plan` choice, was stopped by one, or re-reviews after APPROVED; finish or waive that on 3.3 first. Review history is carried unchanged. |

`office start --from-run <run> ["<goal>"]` creates a new run under the current contract that carries
the old run's frozen requirements and puts the old plan's body at the new run's `PLAN.md` path as a
draft. Authorization, plan review and all review records start fresh. The new run records
`landing.derived_from` (source run, its contract, plan version, time) and a `run.derived` event; the
old run gets an appended `run.successor` event and is otherwise untouched. Review the draft, then
`office submit` as for any plan.

`office inspect run` prints the contract on its first line (`review contract <name>`).

## 2. Lifecycle

```text
office start ──> plan ──> initial plan review ───────────────────────┐
                    ^        │ APPROVED: review closes; dispatch; findings -> disposition
                    │        │ RECHECK: revise; named tasks (+dependants) held; same reviewer
                    │        │ INTAKE_GAP: ask the user; affected tasks held
                    └────────┘ (3 substantive rounds, then review closes and the
                               orchestrator owns the findings; never reopened by an amendment)
                                                                        │
          approve plan ──> dispatch tasks (parallel / stacked) <────────┘
                               │
         executor: build in envelope -> checks -> focused self-review (1 round; v3.1: four lenses, <=3) -> preflight -> submit
                               │
                    task accepted on deterministic checks (no per-task independent review)
                               │
         all tasks of a lane accepted ──> compose lane onto run base (one composed commit)
                               │
              ┌────────────────┴─────────────────┐
     convergence review (if gear funds     visual review (if a task's acceptance
     independent code review)              is user-visible), same commit
              └────────────────┬─────────────────┘
                               │ APPROVED: lane converged; findings -> disposition
                               │ RECHECK: all blocking findings -> owning tasks at once
                               │          -> office rerun each (parallel) -> recompose -> same reviewer
                               │          (lane repair mode: one repair task per lane, section 8)
                               │ INTAKE_GAP: ask the user -> office decide <lane> continue
                               │ (round cap, then office waive <lane> --reason ... or office decide <lane> ...)
                               │
         lanes that share converge:/interface/shared:/files ──> shared scope S-... reviewed once
                               │
         every scope converged (APPROVED or waived) ──> integration: compose all + run-level checks
                               │                       (no separate integration review)
         undispositioned APPROVED findings block ──> office land ──> office close
```

For a root Next.js package with a declared `build` script, Office checks the production build on
the exact composed tree before it queues the lane reviewers. It uses the declared package manager,
or the root lockfile when no manager is declared (npm when there is no lockfile). Before starting the
build, Office requires the plan to authorize that exact command as a run-level check (for example
`- pnpm run build`) that is its own check item: a build chained with `&&` does not count. A manifest, even one already present on the pinned base, is not command
authorization; the underlying source, scripts, and package-manager settings can change.
The build and check-worktree setup run in a fresh checkout with a temporary home and without
inheriting credentials from the environment. The build reuses the host pnpm store and metadata cache
when they exist, so packages and registry metadata are not downloaded again. The store is
`pnpm_config_store_dir`, else `npm_config_store_dir`, else pnpm's platform default. The cache is
`pnpm_config_cache_dir`, else `npm_config_cache_dir`, else pnpm's platform default
(`~/Library/Caches/pnpm` on macOS, `${XDG_CACHE_HOME:-~/.cache}/pnpm` on Linux,
`%LOCALAPPDATA%\pnpm-cache` on Windows). Office sets both the npm and the pnpm variable names, so
pnpm 10 and pnpm 11 read the same directories. Both are shared with the host's own pnpm installs.
The store holds package files and the cache holds index metadata; neither holds auth tokens or
`.npmrc` settings, so sharing them passes no credentials. The temporary home still keeps user
package-manager config out. A failed build or setup blocks the lane and leaves a log; fix the cause
and use `office resume` to retry. The checkout has only what `worktree.setup` installs; a resume takes
the value the repo's config files state now, so a run started without one can recover. A passing build is reused for the same tree in that scope, and
does not change per-task or final integration checks. Nested apps and other custom build layouts
should keep their explicit run-level checks.

## 3. Verdicts, severity, and status

Plan review, convergence review and visual review all answer with one of three verdicts.

| Verdict | Meaning | What happens |
|---|---|---|
| `APPROVED` | No blocking finding. | The work advances now. Remaining findings are tracked as non-blocking and must be fixed or dispositioned before landing, without another independent review. |
| `RECHECK` | At least one finding blocks progression. | The producers repair; the same reviewer (when still available) reviews the next round. |
| `INTAKE_GAP` | The right answer depends on a missing or conflicting user-owned decision that requirements, repository evidence and the existing contract cannot settle. | The orchestrator asks the user at once; what the gap affects waits. |

Every reply also gives `NEXT <recommended next action>`. It is guidance (fix inline before the next
irreversible action, fix concurrently, follow up), never a verdict.

Each convergence brief is regenerated from the current requirements version, user amendments, plan,
task contracts and accepted task revisions, and names the composed commit it reviews. A resumed
reviewer must read that new brief. Recorded dismissals and their rationale accompany later reviews;
raising the same concern again requires explaining materially new evidence or scope.

Requirements amendments can explicitly update non-goals with `--drop-non-goal "<text>"` and
`--add-non-goal "<text>"`. Like done-criterion changes, these require the user's `--quote` and a fresh
requirements authorization. Editing the plan alone does not change frozen requirements.

A finding in a concrete file outside every member task's ownership envelope remains an open
scope gap for the orchestrator. The lane identifies any owning tasks elsewhere and does not dispatch
a non-owning producer. Coordinate the owning lane's repair or amend the ownership contract before
requesting another review; the recorded finding still blocks convergence.

A scope gap does not hold back the findings that do have an owner: in the same RECHECK those owners
are reopened (`changes_required`) and the lane detail names them beside the gap (#1220). After an
amendment changes a lane task's scope, open blocking gap findings are re-attributed to the owners the new
envelopes resolve and the lane settles again, reopening them (#1135). `office disposition ... fix` on a
blocking finding is refused and points at `office rerun <owner>`.

A visual finding whose location describes the page ("volunteer view + labels @ desktop") and names no file has no
envelope to leave, so it is not a scope gap: it belongs to the lane task(s) whose `visual:` block the visual gate
captured (#1409). After an amendment, findings of that kind recorded before this rule are attributed the same way. Once
that task's amended `visual:` block is re-accepted, the visual review runs again, the same reviewer rechecks the
finding, and `office disposition <lane>:<code> fixed` is accepted on the owner's later accepted revision like any
owned finding. A finding that names a code file keeps the rules above (#720). Only the first word of a visual location (up to a space or an `@`) can name one: a file with an extension that starts with a letter, a directory path, or a numbered line. `Header.tsx @ desktop` and `src/ui @ desktop` name one and are a scope gap when no lane task owns it; a version (`v1.2 banner @ desktop`), a viewport pair (`labels@desktop/mobile`) and a description name none.

Severity (`high | medium | low`) says how serious a finding is. Blocking (`blocking | non-blocking`)
says whether progression must wait for another independent review. They are decided separately: a
high finding can be non-blocking and a low one blocking.

Runtime or evidence status is separate from both. Only `COMPLETED` carries a verdict.

| Status | Meaning | Spends a round |
|---|---|---|
| `COMPLETED` | The reviewer answered with a readable verdict. | Yes, if it is a substantive round (section 8). |
| `UNAVAILABLE` | No reviewer route could review (tooling, quota, provider failure) after walking the whole fallback chain and the one automatic re-dispatch (section 8). | No |
| `REVOKED` | The orchestrator stopped the reviewer (`office revoke`). Not a reviewer failure: no route is excluded and no fallback runs. | No |
| `EVIDENCE_BLOCKED` | The evidence the review needs could not be produced (for example a visual capture). | No |
| `INVALID_RESULT` | The reviewer answered but left no readable reply. | No |
| `DEFERRED` | The host was too busy for the reviewer to start in time (section 12). `office resume` retries it. | No |

Visual capture comparability (`COMPARABLE | INVALID_COMPARISON | NOT_APPLICABLE | CAPTURE_BLOCKED`)
stays evidence state, as before.

### Hard seams

A finding whose repair would move a hard seam is never `APPROVED` cleanup. The reviewer marks it
`seam: <seam>` and answers `RECHECK`, or `INTAKE_GAP` when the right change needs the user.

Hard seams: `requirements`, `authority`, `ownership`, `dependency`, `interface`, `acceptance`.

A hard seam shapes a reviewer's verdict. It does not decide when plan review runs: a plan revision
that moves one after plan review closed is owned by the planner/orchestrator and is not reviewed
again (#418).

`PLAN_DEFECT` and `BRIEF_DEFECT` are not verdicts in this contract. They survive only as optional
`root-cause:` metadata on a finding (useful classes: `requirement-contradiction`,
`false-contract-assumption`, `unsafe-or-unauthorized-action`, `double-scope-ownership`).

## 4. Reviewer reply format

Reviewers write only these lines to the reply file their prompt names. Office reads the file, never
the pane.

```text
VERDICT: APPROVED | RECHECK | INTAKE_GAP
FINDING <id> | high|medium|low | blocking|non-blocking | <where> | <what is wrong> | <fix> | owner: T1,T2 [| seam: <seam>] [| root-cause: <class>]
RESOLVED <id>
RETRACT <id> | <evidence it was wrong>          (convergence and visual review)
NEXT <recommended next action>
DECISION <the user decision>   AFFECTS <scope>   WHY <why evidence cannot settle it>   (INTAKE_GAP only)
```

- Plan findings use `P` ids and name affected tasks in `<where>` so unaffected work can start; they
  carry no `owner:` field. Convergence and visual findings use `F` ids and must name `owner:` so
  repairs route to the right tasks.
- A reviewer reports every blocking finding it can identify in one pass. Drip-feeding findings across
  rounds is the failure this contract is built to prevent.
- In a later round the brief lists the open findings of the previous round. The reviewer confirms each
  (repeats the `FINDING` line), marks it `RESOLVED`, or `RETRACT`s it with evidence. A completed
  review supersedes earlier blocking findings it did not restate.
- A tooling, quota or evidence failure is not a verdict. A reviewer that cannot review says so in
  `NEXT` and stops.

## 5. Planning and plan review

### Planner contract: contract the seams, not the internals

Nail down details the builder cannot safely rediscover independently; leave the rest to builder
judgment.

- The planner owns architecture, task boundaries, ownership envelopes, dependencies, shared
  interfaces, and acceptance and test seams.
- `scope:` is an ownership envelope: the module or domain directories a task owns plus their tests
  (for example `src/billing/**, tests/billing/**`). Name an exact file only at a collision point or a
  cross-task dependency.
- `shared:` lists append-only registries several tasks must extend (auth or gate manifests, endpoint or
  grant lists, exhaustive policy maps, shared mocks). They are merged at compose and never count as
  double ownership.
- `lane: <name>` (optional) puts tasks that must land together in one lane. Without it, lanes come
  from `depends`.
- `converge: <name>` (optional) marks lanes that share a requirement, interface or larger outcome, so
  their shared boundary gets its own review.
- `visual:` declares user-visible acceptance. The runtime also flags acceptance that reads as
  user-visible without a `visual:` block and still gives it a gate.
- Approved pictures (#1800). The visual reviewer reads only its evidence folders, so Office copies the pictures the
  acceptance names into them and lists each copy beside its original path. Write such a path in one of these forms:
  an absolute path to a picture, a `*` pattern or a folder of pictures; or, without a leading slash, a picture or a
  folder with its closing slash (`design/shots/`) inside the repository. Put a path that holds a space in quotes or
  backticks. Other wording is read as text. A picture named in one of these forms that does not exist is listed to
  the reviewer and in a `visual.pictures_missing` event.

### Plan review

Plan review reviews the initial execution plan. Reviewer-requested corrections may iterate within
that initial review. Once the initial review closes, later amendments are owned by the
planner/orchestrator and do not automatically reopen plan review. A user may explicitly request
another review.

It runs when the gear funds it (`plan_review`). `office approve waive plan-review --quote "<words>"`
still waives it.

| Verdict | Effect |
|---|---|
| `APPROVED` | Plan review closes; every eligible executor may fan out. Findings stay tracked until fixed or dispositioned, with no re-review. |
| `RECHECK` | The planner (or the inline orchestrator) revises. Tasks named by blocking findings, and their dependants, are held; a plan-wide finding holds every task. Unaffected work may start. The same reviewer reviews the revision. |
| `INTAKE_GAP` | Ask the user at once. Tasks the gap affects are held. Record the answer (`office amend requirements --quote ...`), revise the plan; a fresh round budget reviews it. |

To submit a revision: a dedicated planner is told `office amend plan --contract -- "<the findings>"`;
inline, edit `PLAN.md`, then `office amend plan --contract -- "<what changed>"`.

**The cycle.** The initial review is one cycle. It is open from the first submit until it closes,
and only an open cycle queues a reviewer. Every revision submitted while it is open (a RECHECK fix, an
INTAKE_GAP answer, an ordinary or contract amendment) is reviewed as its next round. The cycle closes
on `APPROVED`, at its round cap, or on a waiver. A closed cycle stays closed: no amendment of any kind
(ordinary, contract, requirements), task boundary, `office resume`, reconcile pass, or late reviewer
result reopens it. A round still queued when the cycle closes is cancelled; if its reviewer answers
later, the result is kept as audit evidence (`plan.late_result`) and applied to nothing.

**A newer revision ends the older review.** When a revision gets its own review, every older review whose lead
has not launched becomes `stale` (`plan.review_superseded`): it launches no further reviewer, and an XL run's
remaining audits of that revision never start. An audit or a lead that is already running is left to finish. The
lead's verdict is archived and applied to nothing, and a failed one gets no other route. A revision submitted
with `--no-review` supersedes nothing.

**The round cap.** 3 substantive rounds by default. The user may choose another cap (1 to 10) for a
run at intake: `office start ... --plan-review-rounds N`. It is pinned in the run's gate policy
(`gates_json.plan_review_max_rounds`, with `plan_review_rounds_by: user`) and a `plan.review_rounds`
event, and survives `office resume`. Repository or user config cannot set it.

**At the cap.** A `RECHECK` on the last round closes the cycle unapproved
(`budget_exhausted_orchestrator_owned`). The RECHECK verdict is stored as given; no APPROVED receipt is
written. No further reviewer runs and the user is not asked merely because the rounds ran out. The
orchestrator owns the outstanding findings (listed in `plan_review.outstanding` and `office status`):
it fixes each in the plan (not re-reviewed) or accepts it, and records why with
`office disposition plan:<P-id> fixed|dismissed|follow-up -- "<rationale>"`. Tasks the findings name
stay held until their findings are dispositioned. A fix that changes requirements or authority still
needs the user, as always. `office decide plan` no longer exists.

**After the cycle closes.** The planner/orchestrator owns every later revision: scope, ownership,
dependencies, interfaces, acceptance, lanes, `converge`, visual applicability, tasks added or removed,
and the plan that follows an authorized requirements change. Those amendments still version the plan
and tasks, deliver deltas, pause and restack dependants, and re-run checks as before; they just get no
plan reviewer. Authority is unchanged: requirements change only with the user's quote and a new
authorization, and an ordinary amendment that adds an external, irreversible or destructive action is
refused as a contract-level change.

**Another review, on request.** Only the user reopens plan review:
`office review plan --quote "<user's words>" [--rounds N]` (default 3). It opens a new bounded cycle on
the current plan, recorded as user-requested (an authorization row `plan:review` with the quote, a
`plan.review_requested` event, `lifecycle: user-requested`). RECHECK iterates inside it like the
initial cycle, and it closes the same way. `plan_review.history` lists every closed cycle with its
lifecycle, outcome, rounds and cap.

`office amend plan --no-review --reason "<why>" -- "<delta>"` stays for an ordinary amendment made
while the cycle is open: it creates plan p+1 and queues no plan-review round for it, recorded in a
`plan.review_skipped` event. It is refused for contract and requirements amendments. After the cycle
closes it is never needed.

Plan findings are dispositioned with `office disposition plan:<P-id> fixed|dismissed|follow-up --
"<note>"`. `fix` is refused for plan findings: the planner fixes them in the plan, then you record
`fixed`.

## 6. Execution

- Executors own exact files, helpers, internal APIs, refactors, technique and extra tests inside their
  envelope. The seams (declared interfaces, dependencies, `accept:`, requirements, authority, other
  tasks' scope) are not theirs: when doing the work right needs a seam to move, they ask (`QUESTIONS`)
  instead of working around it.
- Each task of a new run runs its deterministic checks and one focused self-review round (edge cases
  and test strength, plus platform and build when the diff touches it). Security is not an executor lens:
  the one convergence review of a lane that changes a security-sensitive path (matched by whole
  path-segment words, so `product.py` and `writer.py` do not match) is told to cover it, and a sensitive
  lane gets that review even when the run would not otherwise fund one. Office proves each medium or high
  fix's named test by running it alone on a disposable copy of the commit with the task's non-test source
  reverted: only a test failure counts as red (a collection error, timeout or missing command does not),
  and it must pass unreverted. The test runs with the task's own check: the `node --test` check that
  selects it for a JavaScript test, else the pytest check. No named test, or neither kind of check, records an
  exemption instead of blocking; a named test that only the other kind of check is there for is refused with
  the options. A run pinned to v3.1 keeps the four-lens self-review with a 3-round cap
  and its tiers.
- A task is accepted on its own deterministic checks. There is no routine per-task independent code
  review and no per-task visual gate; both moved to the lane.
- **Pre-existing check failures.** When a task check fails, Office runs the same command on a checkout
  of the revision's `base_commit`. The failure is pre-existing only when it fails the same way there:
  the same nonzero exit status and the same failures. It is never pre-existing when the task's output
  names a file the task changed, when the revision changes no file, or when either run timed out (Office's
  timeout or a test runner's).
  A pre-existing-only failure is not a blocking repair finding: the checks gate is `APPROVED`, no repair
  round is delivered, and the failure is recorded as a nonblocking pre-existing note. The base output is
  kept as evidence on the gate and a `gate.preexisting` event is emitted. Lane review still runs. When a
  task also introduces a failure, only that failure blocks and loops rounds, exactly as before.

## 7. Lanes and shared scopes

| Scope | Membership | Id |
|---|---|---|
| Lane | Tasks joined by `depends`, or naming the same `lane:`. The smallest independently landable workstream. | `L-<lane name>` or `L-<first task>` (for example `L-T1`) |
| Shared scope | Lanes that share a `converge:` name, an interface (one provides what another consumes), a `shared:` registry, a cross-lane acceptance dependency (`accept_needs:`), high integration risk, or changed files. | `S-<lane suffixes>` (for example `S-T1+T3`) |
| Rebase scope | Created by `office land --rebase`: the whole run re-composed onto the new base. | `S-rebase` |

Plan waves are never review boundaries, and having several planners adds no extra review.

When every task of a lane is accepted, Office composes their accepted revisions onto the run base into
one composed commit and runs, on that same commit and in parallel:

- one independent convergence review, on a run with a pinned fastlane policy, on a lane that changes a
  security-sensitive path, or when the gear funds independent code review (`independent_code_review` in the gear
  preset, recorded on the run as `code_review`);
- one specialist visual review, when a task in the lane has user-visible acceptance. Shared scopes
  get no visual review, except `S-rebase` on a run that carries approvals over a moved default branch
  ([section 13](#13-integration-rebase-landing-and-receipts)).
  The orchestrator walks a UI lane itself while these reviews run (in parallel, never as a gate before them)
  and routes its own findings with the reviewers' (#1077, Rico 2026-11-04).
  The visual reviewer's reply lists one `OBSERVATION <screenshot> | <what is on screen>` line per screenshot it was given,
  calling out empty widgets, unexplained disabled controls and contradictory data. A verdict missing any
  of them is invalid and is re-prompted, with no round spent, so a bare APPROVED cannot pass (#1078).
  The reviewer also infers the UI sections and states from the acceptance and plan text, as a person would, and
  reports any that no screenshot shows as a finding.

A shared scope is queued after all its member lanes converged, and gets one more convergence review of
the shared composition. Integration starts only after every lane and shared scope converged
(`APPROVED`, waived, or not required).

`office inspect convergence [scope]` shows lanes, shared scopes, gates, findings and escalations.

### Integrated review (#422)

The lane review is the normal unit. An integrated review is one shared-scope review bound to the exact
composed commit of the lanes involved. It is required when lanes share:

- an interface (`interfaces: provides X` in one lane, `consumes X` in another),
- a cross-lane acceptance dependency (`accept_needs: T2` on a task whose acceptance needs another lane's result),
- a shared outcome (`converge:`) or a `shared:` registry,
- or high integration risk: the run's recorded signal (`risk.integration`: production blast radius or
  irreversible) or a task declaring `integration_risk: high`. Size is not integration risk. Office reads these markers as they are
  and adds no new classification. Absence of a marker is never risk.

Lanes that merely ran in the same wave, with none of these, add no review. When a prior independent
APPROVED review already judged the same composed tree over at least the same tasks, the shared scope
converges as `not_required` with the covering scope named and no second review runs. A single lane is
always covered by its own lane review.

Office records why the review was required or skipped: a `convergence.integrated_review` event (shown in
`office status`), `landing.integrated_review`, the first line of `office inspect convergence`, and the
`integrated_review` section of the landing and archive receipts. The review uses the same RECHECK
routing, round cap and orchestrator cap waiver (#423) as any shared scope. Only runs on the current
contract get it. Runs pinned to `v3.1` are unchanged.

## 8. The repair cycle and round accounting

After a producer repair, a downstream task built on its superseded revision
may restack without an executor. Office waits for the task's direct dependencies
to be accepted, then compares the complete old and new task patches, including
blob contents and file modes. Only a clean, exact match gets a new immutable
revision with fresh task checks. The old accepted revision remains in the
record; the new one goes through normal acceptance and lane review. Prior
approval can carry only when recomposition proves the same tree. Conflicts,
ambiguous patches and tasks without checks stay on the manual restack path;
new check failures require a producer fix.

`review.repair_mode` decides what a `RECHECK` repairs. In task mode (`task`, the default):

1. Office routes the whole batch of open blocking findings at once to every task named in their
   `owner:` fields; those tasks become `changes_required`.
2. The orchestrator runs `office rerun <task> --resume|--fresh` for each owning task, in parallel.
   Findings never relaunch anything on their own.
3. When every repaired task is accepted again, the lane recomposes (a new composed commit).
4. The same reviewer reviews round n+1 when it is still available, with the previous round's open
   findings listed. When its harness session cannot be resumed (no session id was recorded, no
   resume form, no herdr session), the round runs in a fresh session on the same route, and the
   orchestrator is told first: the RECHECK line names it, and a `review.resume_fallback` notice
   ("Reviewer D… cannot be resumed: …; the recheck continues in a fresh session on its route …")
   is recorded before the fresh reviewer starts (#406).

A run pinned to `review.repair_mode: lane` replaces steps 1 to 3 for a lane of two or more tasks
([Lane repair](#lane-repair-reviewrepair_mode-lane-1719), at the end of this section). Step 4 and the round
accounting below are the same in both modes.

A substantive round is a completed review (`COMPLETED`, with a verdict) in the current cycle. Each
RECHECK sequence (plan, each lane or shared scope convergence review, each visual review) is capped at
3 substantive rounds by default. The lane, shared-scope and visual cap is configurable (#423): `review.max_rounds`
(1 to 10) in config, or `office start ... --review-rounds N`. It is pinned in the run's gate policy
(`gates_json.convergence_max_rounds`) when the run starts, so it survives `office resume` and recovery; round
accounting itself lives in the run database. A run started before #423 has no pinned cap and keeps 3. The old
`*_max_rounds` config keys apply only to `v3.1` runs. The plan review's cap has its own user override (section 5,
Plan review).

These never spend a round:

- a reviewer or provider failure: Office walks the whole configured fallback chain automatically;
- a revoked reviewer (`REVOKED`);
- a malformed or missing reply (`INVALID_RESULT`);
- a capture retry or evidence recovery (`EVIDENCE_BLOCKED`);
- `office resume`, which retries unavailable, attention and evidence-blocked reviews on the same
  composed revision.

Reviewer dispatch (what runs between a gate opening and its verdict):
- Automatic fallback. A reviewer attempt that does not settle the review (launch failure, quota, auth or silent wall,
  no reply) queues one `review_fallback` job that re-runs the same review on the next eligible route. Which routes
  failed is read from the gate's recorded dispatches. When every eligible route has failed, a convergence review (and
  an integration review of any run) is re-dispatched on a fresh chain, once by default (`gates.review_redispatch_max`),
  before `UNAVAILABLE` is recorded. A pinned reviewer never substitutes another route within an attempt, but a pinned
  route that already failed the same gate with a route failure (quota or auth wall, `model_not_found`, 402, an empty
  reply) is dropped for the next attempt: the next fallback runs and a route notice names the dropped pin. A
  self-review subagent whose reviewer launched and did not complete is retryable through the same bounded fallback.
- One pin. Every reviewer role (plan, code, visual, integration) reads its pin through the same helper, so
  `--review-as`, `office review --as` and rerun pins behave alike. A pin is `by: user` only when its command carried
  the user's `--quote`; otherwise it is `by: orchestrator`. Storing a task or lane pin records a `route.changed` event
  (kind `repin`) by that actor. A pin dropped by the role gate (its route cannot serve that role), or covering only some
  tasks of a lane, prints a notice naming the uncovered tasks.
- Lane review recovery. `office review <lane>` re-runs a lane gate that returned no verdict, one left `EVIDENCE_BLOCKED`
  by a reviewer or self-review subagent failure, and a visual gate left `EVIDENCE_BLOCKED` unless its evidence is a plan
  `SPEC_DEFECT`. `office review <lane> --report` still covers only gates that returned no verdict. After the
  `visual:` block was amended since the capture that reported a `SPEC_DEFECT`, `next:` no longer says to amend it
  again: only `office resume` (a new capture) can clear the blocker, or a waiver with landing authority.
- Stalled lanes (#1554, #1183). A lane whose members are all accepted, that waits on no operator decision, and that
  nothing composes or reviews (no queued or claimed `converge`, `convergence_review` or `lane_visual` job, and no
  open gate a job or reviewer owns) is stalled. Examples: re-laning accepted tasks with `office amend plan --contract`
  (no acceptance queues the new lane, so the amendment itself now queues it), a lane review job that found its
  composition moved and closed its gate stale with no recomposition queued, a lost or deduplicated compose job, and a
  round's gate whose job was never created. The reclaim path that `office status`, `office resume`, `office wait` and
  every job kick run detects it. It re-queues the composition (or the gate's job) and records one `convergence.stall`
  event, with no round spent and no task reopened. When the current composition's gate already closed stale in
  this cycle, the event names `office review <lane>` to retry that gate on the same composition. A lane holding
  a task stale against a dependency is left for its restack. A compose that already failed for the same accepted
  set marks the lane `blocked` with the error instead
  of looping, and `office resume` retries it. `next:` says lane convergence is running only while such a job or
  reviewer is live. Otherwise it names `office resume`, `office review <lane>` or `office decide <lane> review`. Both
  of the last two recompose a stalled lane and keep its round and cycle.
  Recomposition queues every applicable review, so an explicit `--as` route for that recovery must serve each
  role the lane needs. A stale waiver stays held after a plan amendment until the operator authorizes review.
- The 3.39.0 stall reported in #1183 was an accepted-set mismatch. The run recorded an APPROVED convergence
  verdict and a visual RECHECK with two ownerless findings. Re-acceptance queued both gates on the next composition.
  While those reviews ran, another lane member was re-accepted and a visual-task amendment temporarily reopened
  a member. With an incomplete accepted set, the acceptance hook could not queue composition. When the code
  supervisor re-entered the review job, its accepted-set check closed the code gate stale before ingesting the
  reply. The visual job still returned RECHECK on the old composition. The stored lane key remained on that
  composition even after all tasks showed as accepted. The outbox records show that enqueue succeeded for both
  gates. The lost transition was after the accepted set moved, when the stale path exited without arranging
  recomposition. Reclaim now compares the stored key with the current accepted set after live jobs have drained
  and queues the current composition in the same round and cycle.
- Async launch. The review job launches the reviewer with its packet, lease and session id and does not wait; a
  `review_supervise` job waits for the dispatch to end and settles it. A launched reviewer is released when its gate
  closes, goes stale or is revoked, and a revoked reviewer's late submit is refused.
- One completion transport. `office review submit` is how a reviewer with a shell hands back its review (see the
  reviewer skill); the reply file and log are recorded fallbacks. Reviewers run on a detached snapshot of the
  reviewed commit and the worktree guard covers only their own writes.
- `scripts/review_no_verdict_rate.py --db runs.db [--since D] [--until D]` reports, read-only, the done review gates in
  a window and the share with no verdict, split by revoked, launch failure, invalid, evidence blocked and other.
### Lane repair (`review.repair_mode: lane`, #1719)

`task` reopens the tasks that own the findings. `lane` keeps every task of the lane accepted and gives the
findings to one repair task on the composed lane branch. The repaired lane then lands as one pull request.

**On and off.** `office start ... --set review.repair_mode=lane` turns it on for that run. The same key in a
config file turns it on for runs started from then on. To turn it off, start with
`--set review.repair_mode=task` or remove the key; `task` is the default. The mode is pinned at start
(`gates_json.lane_repair`), on `convergence-v1` runs only. A started run keeps the mode it started with:
editing config, `office config --apply-routing` and `office upgrade` neither add nor remove it. A value other
than `lane` or `task` refuses the start.

**When a lane still repairs task by task.** A lane with one live task repairs in that task. A repository whose
only merge method is rebase cannot merge a lane PR, so each owner repairs its own findings there, and the
RECHECK event and `office status` say why.

**The repair task.** `X1` (`X2`, ... for further lanes) is an ordinary executor task, made at the lane's
first RECHECK (or its first `disposition ... fix`, if it had none) and reused by every later one. A cancelled
repair is not reused: the lane's next one takes a new number, so run what `next:` names.

- It depends on the lane's tasks. Its scope and checks are theirs together, its size is the largest of
  theirs, and its acceptance is the open findings followed by their criteria.
- It starts from the composed commit the reviewer judged, or from a new composition of the lane when the
  finding came from a shared scope or the base or a task moved since. A missing commit refuses the launch; the
  run base is never used in its place.
- Its first launch is `office dispatch X1`; later rounds are `office rerun X1 --resume|--fresh`. Its checks and
  self-review run as for any task.
- The lane then recomposes to the repair's tree and the round counts against the lane's cap. The lane's tasks
  are not restacked, and each finding stays recorded against the task that owns it.
- A shared-scope finding goes to the owning lane's repair, and that lane is not reviewed again.
- A visual RECHECK goes to the same repair task. The tasks' `visual:` blocks are captured again on the new
  composition; the repair has no visual gate of its own.

**Change review.** When the same reviewer session is really resumed after a repair, its brief holds the diff
from the commit it last judged to the new composed commit and the open findings, the whole lane stays readable
in its checkout, and its verdict covers the whole lane. A different or fresh reviewer, an earlier round with no
completed independent verdict, a changed task contract or requirements version, or a change diff that is empty
or cannot be read gets the lane's whole diff. So does a run moved onto a newer default
branch between the two compositions (`office land --rebase`, or Office's own rebase), or an earlier base that
is unknown: the lane review gets the whole brief, never the change brief (the `S-rebase` review of section 13
keeps its moved-base difference brief). Evidence and the land comment name
a change review only when the session was resumed on the change brief.

**Who can review.** No session that produced any of the lane's work may review it: not a task's executor, not
the repair's (a cancelled repair included), and not the orchestrator when it made the repair inline. The fixer
never reviews its own lane.

**Scope gap.** A finding in a file outside every task's scope stays a scope gap: it holds the lane and is not
given to the repair, while the findings that have an owner are. Widen a task's scope
(`office amend T1 --contract --set scope=... -- "<why>"`) and the finding moves into the repair's scope and
acceptance. A repair that edits outside its tasks' scopes is refused at submit.

**Amending, adding and removing tasks.** The repair's contract follows its tasks, so `office amend X1` is
refused (`lane-repair-amend`); amend the tasks. The next step of that refusal, and the ones Office prints for a
scope request, an edit outside scope, a refused submit, a contract conflict, checks at their round cap, an
oversize repair and a question the repair ended on, are contract amendments, and their form depends on who
plans. When a separate planner revises the plan, they name the tasks (`office amend T1,T2,T3 --contract`).
Under inline planning, they say to edit the member entries that change in `PLAN.md` first, then run
`office amend plan --contract`: a contract amendment that names a task `PLAN.md` leaves unchanged is refused
(`contract-not-edited`).

An ordinary amendment of the tasks that is only a delta (`office amend T1,T2,T3 -- "<delta>"`) reopens the
accepted tasks it names and does not reach the repair: nothing is delivered to it, and it cannot be rerun until
they are accepted again.

The no-findings step of a repair is `office revoke X1`, then `office rerun X1 --fresh` once findings are
recorded. Preflight does not itself stop a repair for a round with no findings.

- An ordinary amendment that changes only checks reaches the repair when it changes the repair's own checks. A repair
  that already submitted runs them on that commit, without an executor or another review, and reopens only when one
  fails. A repair still being worked on is told, and is accepted only after `office ack`. The changed task's own checks run on
  its own accepted commit, as for any task. Under `--contract` the same edit redoes that task, as any contract change
  does.
- A task whose contract changed is redone by its own executor. Office then restacks the repair without an
  executor when that is clean, keeping the earlier fix; a conflict reopens the repair (`office rerun X1`).
- A repair that is running is told of the change.
- A task added to the lane joins the repair.
- A removed task leaves the repair, and its work is taken out of the repair: by Office where it can prove that
  safe, else by the repair's executor, whose brief names it. Nothing lands while the repair holds removed
  work. Removing every task cancels the repair.
- A repair with a live session is given the removed task's files so that it can delete them. While another
  task's live lease holds one of them, the repair waits and its scope is not widened. `office status` names that
  task, and Office tells the repair on its own once the lease ends, so a repair whose session is still live goes
  on by itself. If its session ends first, run what `next:` names. `office revoke <task>` ends the other task's
  lease at once.

**Dispositions and waivers.** `disposition ... fix` on an APPROVED finding goes to the repair, and dismissing
that finding afterwards does not recall it, as in task mode. A user's dismissal (`--quote`) of a blocking
finding drops it from the repair's acceptance; dismissing all of them before the repair starts cancels it and
reviews the lane again. A waiver recalls a repair that holds only that scope's findings: with no accepted
revision it is cancelled and the lane is its tasks again, else it returns to that revision. A repair that is
running, or has submitted a revision that is not yet accepted, refuses the waiver. Landing on a waiver keeps
its rules: a lane with no approving code review refuses.

**Landing.** The lane lands as one PR, from the repair's branch into the default branch, merged with the run's
merge method and pinned to its head with `--match-head-commit`. The tasks' PRs are usually marked ready
already, from their acceptance: do not merge them by hand. Once the repair exists Office marks no further one
ready, and their bodies say they land through the lane PR. Before any merge Office requires:

- every task's accepted commit to be an ancestor of the repair's accepted commit;
- an approving lane review of a composition that holds that commit (a waiver alone refuses);
- the lane PR head to be that commit, or a clean merge of the default branch into it;
- any task PR merged by hand to be at a reviewed head, and the landing still to give the reviewed tree.

A refusal merges nothing. The approval comment goes on the lane PR and lists its tasks. After that PR has
merged, Office records the tasks as landed through it and closes their open PRs; a close that fails is a
notice. A task cut from one of the lane's tasks merges after the lane PR. `office land --batch`,
`office close --landed-externally`, conflict recovery and the `ask` listing count the lane PR once. On a moved
default branch the approval carries as in section 13, and a conflict in the repair's work reopens the repair.

**Merge method limit.** The lane branch holds merge commits, which a rebase merge cannot replay. Lane repair
needs merge commits or squash merging. If a repaired run can only rebase when it lands, land refuses before
merging (`lane-pr-rebase`): allow one of the other methods, merge the lane PR, then run `office land`, which
adopts the merge.

**What only a real run shows.** The tests use scripted harnesses and a stand-in for GitHub. They do not show:

- GitHub's branch protection, merge queue or enforcement of the head pin;
- how GitHub marks the tasks' PRs once their commits are on the default branch;
- closing and adopting the tasks' PRs, their draft state and bodies, and the approval comment, as GitHub
  answers them;
- `gh pr update-branch` on a lane PR with `review.rebase_carry` on.

Rebase-only repositories are unsupported by design: they repair task by task, and a repaired lane refuses
before any merge.

**What to compare in a trial.** Against a similar task-mode run: builder time spent only on restacks, repeat
reviews (rounds, and lanes reviewed again), and defects found after landing.

## 9. The round cap and operator decisions

This section is about lanes and shared scopes. Plan review has no operator decision: at its cap the
orchestrator owns the findings (section 5, Plan review).

After the capped `RECHECK` in a cycle (the third by default) nothing runs automatically and review does not
stay blocked. The scope is `escalated` and the `next:` line offers two outcomes.

**Waive (orchestrator, #423).** The orchestrator accepts the residual risk:

```text
office waive <scope> --reason "<why the open findings are acceptable>"
```

The reason must be substantive (at least four words, twenty characters, not a placeholder such as `ok` or
`ship it`) or the command is refused. It works only on a scope whose latest round returned `RECHECK`,
at the cap or before it. Before the cap it recalls the routed repairs, and a repair that is running or has submitted
a revision refuses it. It never works from a dispatched agent, and only on runs that pinned a cap at start. The reviewer verdict stays `RECHECK`; it is never rewritten to
`APPROVED`. Each waived gate gets a receipt bound to the scope, the gate kind and the composed tree that records
the reason, the underlying verdict, the unresolved findings (code, level, location, owners), the round and cap, and
the orchestrator session that exercised it. A recomposition to a different tree voids it; one with the same tree
keeps it (section 9, Tree carry-over). The receipt appears in the archive receipt
(`convergence.waivers`) and in the lines `office land` prints. It is not landing authority and needs none
(section 11): landing still needs the user's authorization, from intake (`end_state: merge|e2e`) or later.

**Escalate to the user.** The orchestrator asks the user right away (native question tool), showing
`office inspect convergence <scope>`: remaining findings, their materiality, the attempts so far, landing risk,
and its own recommendation. It records the answer:

```text
office decide <scope> escalate|continue|waive|stop|review --quote "<user's words>" [--reason "<why>"]
```

| Choice | Effect |
|---|---|
| `escalate` | A new bounded cycle that excludes the earlier reviewer routes. For a stronger producer, also `office rerun <task> --fresh --reroute` (a lane repair: `office rerun X1 --fresh --reroute`, or `office dispatch X1 --as <route>` before it has run). |
| `continue` | A new bounded cycle on the same routes. The open blocking findings are routed to their owners, which reopen as `changes_required`, and the command prints which tasks it reopens. In lane repair mode they go to the lane's repair task. |
| `review` | A new bounded cycle that reviews the composed lane again and reopens no accepted producer. The open findings go to the reviewer, which resolves or restates them. On a stalled lane (section on lane review recovery: queued or reviewing with nothing composing or reviewing it), it recomposes the lane in the same round and cycle, because no verdict was recorded. |
| `waive` | Accept the unmet gate. Needs landing authority (section 11); it records a user waiver of each unmet gate. It does not replace an approving code review at land (section 11). Every kind is checked before any is waived, so a gate that cannot be waived stops the whole command. |
| `stop` | Pause the lane: its tasks are paused and nothing from it lands. |

Round exhaustion is never turned into `INTAKE_GAP`. `office decide` is refused for workers and needs
the user's quote. It is refused (`no-decision-pending`) for a lane that is live or settled. It is accepted for a held
lane (escalated, stopped, `INTAKE_GAP`, stale waiver) and, for `review` only, for a stalled lane.

**Dismissing a blocking finding.** When the user judges a blocking finding a reviewer defect, the
orchestrator records their words instead of sending the finding to a producer with nothing to change:

```text
office disposition <scope>:<code>[,<code>] dismissed --quote "<user's words>"
```

Without `--quote` a blocking finding is refused and the message names `--quote`; `follow-up` and `fix`
never apply to a blocking finding. `fixed` applies only when one of its owners has an accepted revision newer than the
finding, and the finding has several owners or is a visual finding that names no file; the lane recheck still verifies
it. With `--quote`, the quote is recorded as the user's authority (the note defaults to it),
the finding stops holding work (state `nonblocking`, disposition `dismissed` by the user), and any repair the finding had
routed is released. When the scope is already in `recheck`, dismissing its last open finding queues the next
independent review in the remaining authorized round or cycle, even when the composition is unchanged. It does
not mint APPROVED or consume new user consent. `office resume` and `office wait` recover this state for older runs
whose dismissal was recorded without the review job. At a held round cap, an unmet `RECHECK` gate left with no
open finding may still be waived on the user's recorded authority; the verdict stays `RECHECK`. A gate that still
has open findings keeps the scope waiting. The archive receipt lists the dismissal (`convergence.dispositions`,
with `blocking`, `disposition_by` and `authority_quote`) and any waiver.

**Tree carry-over.** A scope that is settled (approved, waived, or not required) or still reviewing, and
recomposes to a tree equal to its previous composed tree, starts no new convergence or visual cycle. A
byte-identical resubmit is the usual cause: the compose merge commit is new, its tree is not. The earlier gates,
verdicts, waivers and finding dispositions stay in force for the new commit (`convergence.carried`). Waivers record
the composed tree and match on it; a waiver recorded before trees were stored still binds its commit only, so it
does not carry. A scope in `RECHECK` is reviewed again after its repairs, and `decide` always starts a new cycle.

The visual spec is part of what the visual review judged (#1183). Each lane task's whole `visual:` block is digested when
the visual gate is queued. An amendment that changes only a `visual:` block, and so leaves the composed tree equal,
therefore does not carry a visual gate that is `UNAVAILABLE`, `EVIDENCE_BLOCKED`, in `RECHECK` or running: its capture
runs again on the current composition (`convergence.carried` names it). The convergence code review judged nothing that
changed, so its gates, verdict, waivers and finding dispositions carry to the new commit and no code review round is
spent. A waiver of the visual gate on that tree still binds. After a visual-spec defect, `next:` says `office resume`
re-runs the capture once the `visual:` block was amended and does not repeat the amend instruction. A scope that recorded
no digest (a gate from before this) is compared with the plan version the defect's capture ran under.

A lane `INTAKE_GAP` uses the same command: ask the user, record the answer (`office amend
requirements|plan ...`), then `office decide <lane> continue --quote "<user's words>"`.

## 10. APPROVED findings and dispositions

Findings that remain on an `APPROVED` review are non-blocking. Landing and close are blocked until
each has a disposition. The same command records the orchestrator's disposition of a blocking plan
finding left when plan review closed at its round cap; that releases the tasks it held:

```text
office disposition <scope>:<code>[,<code>] fix|fixed|dismissed|follow-up -- "<note>"
```

`<scope>` is a lane or shared scope id, or `plan`. A note is required except for `fix`. A blocking lane finding is
dismissed only with the user's `--quote` (section 9, Dismissing a blocking finding).

- `fixed`: already repaired; the note says how.
- `dismissed`: not a problem; the note says why.
- `follow-up`: tracked elsewhere; the note names the issue.
- `fix`: routes an APPROVED cleanup repair. The owning tasks reopen as `changes_required` (in lane repair
  mode, the lane's repair task takes it instead); run
  `office rerun <task> --resume|--fresh` (`office dispatch X1` for a repair that has not run). Their checks and self-review run and the lane recomposes, but
  it is not re-reviewed, unless the repair changes a task's contract or acceptance version (a hard
  seam), which triggers a new convergence review.

## 11. Waivers and landing authority

Required convergence and visual reviews are hard landing gates. Except for `office waive`, waiver authority is
landing authority for the run, never a role. `office waive` (section 9) is the one exception: the
orchestrator exercises it without landing authority, and it never grants any.

A waiver settles the scope, but it is not an approving code review. `office land` refuses a task PR whose lane or
shared scope converged on a waiver when no current code review approved its work (`no-approving-review`). A waived
visual review alone does not cause that refusal.

| Actor | Holds waiver authority | Command |
|---|---|---|
| User | Always | `office approve waive L-T1:convergence\|visual --quote "<user's words>" --reason "<why>"` |
| Orchestrator | Only when landing was delegated: intake end state `merge` or `e2e`, or a recorded `office approve merge` | `office approve waive L-T1:convergence --as orchestrator --reason "<why>"` |
| Orchestrator, at the round cap (#423) or any earlier RECHECK round (#1228; routed repairs that have not started are recalled) | Needs no landing authority; is not landing authority | `office waive L-T1 --reason "<why>"` |
| Planner, executor, reviewer dispatch | Never | refused |

A waiver:

- keeps the underlying verdict or status (`RECHECK`, `UNAVAILABLE`, ...); it never rewrites it;
- is bound to the scope, the gate kind and the scope's composed tree. A recomposition to a different tree voids it
  unless it is renewed; one with the same tree keeps it. The receipt also names the commit it was granted on;
- appears in the archive receipt under `convergence.waivers`, with the underlying verdict, reason, scope, commit,
  acting session and (for a cap waiver) the unresolved findings, and in the `WAIVED ...` lines of `office land`.

Under `convergence-v1`, `office approve waive T2:code_review|visual` and `office approve visual` are
refused: code and visual review are lane gates. Task `checks` waivers are unchanged.

**Takeover advice.** During active lane repair or review, `office status` can suggest
`/auto-takeover` when the lane has two distinct RECHECK rounds in the current cycle,
or its dispatches since the latest RECHECK include at least two restacks for each
other rerun (at least two restacks even when there are no other reruns). It reports
counts for that lane and does not revoke work, start takeover, waive evidence, or
grant landing authority.

## 12. Degraded fallback review

On the first Office-side capture failure, walk the UI yourself at the exact composed commit in
an authorized test environment. Capture the planned states, viewports and comparisons and route
confirmed defects. This is diagnostic evidence, not a substitute for the visual gate's capture
receipt. Do not file a manual walk as an approving report or waive a required gate on its strength.
After repairing Office's capture environment, run `office review <scope>:visual`. It captures
the same composed commit with the planned states and viewports, and starts normal independent
review without spending a round or relaunching an executor. Static image references are copied
to the Office evidence directory and hashed so the reviewer can still open the exact reference
after Office removes its capture checkout.

On Codex, a measured load greater than 0.85 per CPU gives the adaptive first-ack window at least 15% more time,
within the existing cap. If the host is still busy when that window times out and there is no provider quota or
auth evidence, a convergence review records `DEFERRED`. It does not cool that route, choose another model,
or accept an orchestrator report in place of review. Use `office resume` when the host has capacity again.
Fixed first-ack overrides still behave as specified. Pinned v3.1 runs keep their existing route fallback behavior.

When every specialist convergence reviewer route failed (`UNAVAILABLE`), the orchestrator may review
the gate itself:

```text
office review <scope>:convergence --report <file>
office review <scope>:visual --report <file> --inspected <every screenshot>
```

Specialist reviewers come first; the fallback is available only after every route failed or returned no
readable reply. The report uses the reviewer reply format. Independence means a different agent or session from
the producer (#423). It fails closed: the review is recorded as `independent-orchestrator` only when this session's
harness session id (`OFFICE_SESSION`) is known and every producer dispatch of the scope has a recorded, different
session id. The same id is refused (`self-review-prohibited`). An unknown identity or an unrecorded producer
session records `degraded-orchestrator`. The ids come from the environment and are not proof against a hostile
session. Runs started before #423 record the
fallback as `degraded-orchestrator`. Either is shown on receipts. For visual, every screenshot of the capture must be
listed in `--inspected`; otherwise no visual verdict is recorded and the gate stays blocked for a
capable reviewer (`office resume`) or a waiver.

Producers can never self-approve, and a dispatched agent cannot use `office review`. Acting as the
fallback reviewer grants no waiver or landing authority.

## 13. Integration, rebase, landing, and receipts

- Integration composes everything and runs the run-level checks. There is no separate integration
  review under `convergence-v1`: the lane and shared-scope reviews already covered the boundaries.
- `office land --rebase` re-composes onto the new base. Lanes stay converged; the `S-rebase` shared
  scope settles the moved composition, then integration runs again. A run that pinned the carry (below)
  carries the earlier approval, or reviews only the difference; every other run reviews `S-rebase` once
  in full.
- Landing and close are blocked by an unconverged scope or an undispositioned APPROVED finding.
- A lane with a repair task lands as one PR (section 8, Lane repair).
- The archive receipt (`archive-receipt.json`) names `review_contract`. For convergence runs it has a
  `convergence` section: scopes, reviews (verdict, runtime status, evidence status, independence,
  route, commit), waivers (target, actor, quote, reason, underlying verdict, authority basis) and
  finding dispositions.

### Moved default branch (#1719)

`review.rebase_carry` (default `true`) is pinned at `office start` as `gates.rebase_carry`, on
`convergence-v1` runs only. A run started without the pin keeps the behavior it started with: its
`S-rebase` scope gets one full convergence review and no visual review, and a conflicting
`office land --rebase` refuses. `office config --apply-routing` adds no pin.

**Carry.** A pinned run approves `S-rebase` without a new code review when all of these hold:

- every lane has a current, completed, independent approval (or an earlier `S-rebase` approval or carry
  of the same revisions, contracts and requirements exists);
- the patch on the new base equals the approved one, compared per path by mode and blob;
- the run and the default branch's move do not both change one dependency manifest or lockfile, one
  generated tree, or one migrations directory;
- the run-level checks (else the member tasks' checks) pass on the new tree. A failure the new base
  shares still counts, and a run with no check carries nothing.

The record names the approved gates, both bases and the patch identity. A default branch or a task that
moves while the checks run discards the carry, and it is decided again. When a compared change holds a file whose name
is not valid UTF-8, no code approval is carried: it gets the full review.

**Difference review.** A patch that differs gets one `S-rebase` review of only the difference, which
names what it builds on. It covers at most 8 paths and 150 changed lines. A larger difference, a file
git cannot show as text, a difference too large to show whole in one brief, or a changed contract or
requirements version gets the full review. So does a failed or missing check.

**Conflict.** When the accepted work conflicts with the new base, `office land --rebase` moves the run onto
it and reopens the first conflicting task for its executor to merge and resolve. The repair is the
difference under review. It refuses once task PRs are merged, as before.

**Removed work.** When a plan amendment removes a task that had submitted work, Office checks the live tasks
built on it. A task whose commit still holds that work is not accepted and does not carry: a submitted or accepted
one is reopened, and one with a live session is sent a message. Nothing composes the accepted revisions until each
has been checked; a check that keeps failing blocks integration until the cause is fixed and `office resume` runs.

- At the task's rerun Office takes the work out in one new commit, without rewriting history, when it can prove that
  safe: git can separate the work, no commit made beside it changed the same files, the take-out does not conflict
  and none of the work remains. Otherwise the brief tells the executor to take it out.
- The take-out is all or nothing across files. If Office cannot prove it for one file, it takes out none, and the
  executor removes all of it.
- When a later plan brings the task back, its rerun gets the work again: Office puts it back where it applies
  without conflict, else the brief tells the executor to make it again. That rerun is refused while another task's
  take-out of the work is not accepted yet.
- The commit a rerun is told to merge for a conflict repair leaves out removed tasks and tasks that still hold
  their work.
- A run without the pin keeps the behavior it started with.

**Screens.** Every member task of a lane with an approved visual review is captured again on the new tree,
with the same viewports and states, whether the code approval carried or was reviewed.

- A screen matches only when the same task, viewport and state has an approved screenshot with the same
  decoded pixels and size, however each file encodes them. A missing approved file, a screenshot that cannot
  be decoded, a new, missing or failed state, and any pixel difference count as differing. A PNG matches nothing
  when it holds any chunk but IHDR, PLTE, tRNS, IDAT and IEND, a non-empty IEND, or bytes after IEND. Office's own
  captures hold only IHDR, IDAT and IEND.
- A screen whose design reference changed since the approved capture also differs, even when its own pixels are
  identical. The two reference screenshots (a static reference's file, or an HTML reference's render) are unchanged
  when their bytes are equal or their decoded pixels are. A reference on one side only, or a missing file, counts
  as differing. None in both captures does not affect the match.
- When every screen matches, no visual reviewer launches. The `S-rebase` visual gate is recorded APPROVED
  with route `screen-carry`, naming the approved visual gate and the number of matched screens.
- When some differ, that one gate reviews only those screens, each beside its approved one, and says how
  many matched. Verdicts, routing, fallback, round cap and evidence states are the usual visual ones.
- A blocked, invalid or signed-out capture never carries and ends in the usual evidence states.
- A lane whose visual review was waived is not captured, and the land comment still discloses the waiver.
  A run with no visual review captures nothing.
- The run does not integrate or land until the visual gate is settled.

**Land comment.** On a moved run it names the earlier approved commit with its gate, the new base and the patch
identity, then what ran there: nothing new, a review of only the difference, a full second review with its own
`S-rebase` gate, a lane review that judged that exact tree (so no `S-rebase` review ran), or a waiver with no
approval. A degraded orchestrator fallback is named as not independent. It never says it is the PR's independent
review. An unmoved run, and a run without the pin, post the same comment as before.

**Review status.** With that comment Office sets the commit status `independent-review` on the PR head, but only when
an independent review approved that head, or a combined version that contains it. In the second case the head must hold
all of the task's accepted work; only the merges of a restack may be missing. A waiver, a degraded orchestrator review, a `v3.1` task review and a head made after the
approval do not set it. Office then says why the status is not set. When the default branch requires the status and
GitHub refuses the merge, land refuses with `review-status-missing`.

A head that update-branch made gets the same statement about the reviewed base. When the default branch moved past
that base again, the comment also names the newest base and says no new review ran on it. An updated head never
carries a degraded review: that land refuses.

**At land.** A head that GitHub's update-branch makes is merged only after Office proves the same patch,
the production build and the checks on it, and, when the combined tree differs from the reviewed one,
that the captured screens match. Land does not launch a reviewer: a head it cannot prove merges nothing,
and `office land --rebase` decides it.

## 14. CLI quick reference

```text
office start "<goal>" [--from-run <run>]          new run; --from-run carries an old run's requirements + plan draft
office start "<goal>" --plan-review-rounds N      the user's cap for the initial plan review (default 3)
office inspect convergence [scope]                lanes, shared scopes, gates, findings, escalations
office inspect run                                shows the run's review contract
office amend plan --contract -- "<what changed>"  submit a plan revision after RECHECK or INTAKE_GAP
office amend plan --no-review --reason "<why>" -- "<delta>"   while plan review is open: ordinary amendment, not reviewed
office rerun <task> --resume|--fresh [--reroute]  run a routed repair (RECHECK or disposition fix)
office start "<goal>" --review-rounds N          the lane/shared/visual round cap (default 3; config review.max_rounds)
office waive <scope> --reason "<why>"             at any RECHECK round: the orchestrator accepts residual risk (not landing authority)
office decide <scope> escalate|continue|waive|stop --quote "<user's words>" [--reason "<why>"]   (lanes only)
office review plan --quote "<user's words>" [--rounds N]   the user's request for another plan review
office disposition <scope>:<code>[,<code>] fix|fixed|dismissed|follow-up -- "<note>"
office approve waive <scope>:convergence|visual --quote "<user's words>" --reason "<why>"
office approve waive <scope>:convergence|visual --as orchestrator --reason "<why>"   (delegated landing only)
office approve waive plan-review --quote "<user's words>"
office review <scope>:convergence|visual --report <file> [--inspected <screenshots>]   (degraded fallback)
office resume                                     retry unavailable/evidence-blocked reviews; no round spent
```

## 15. The v3.1 contract, for comparison

Runs pinned to `v3.1` keep these semantics; Office never converts them.

| Topic | v3.1 | convergence-v1 |
|---|---|---|
| Verdicts | `PASS`, `CHANGES_REQUIRED`, `PLAN_DEFECT`, `BRIEF_DEFECT`, `UNAVAILABLE` | `APPROVED`, `RECHECK`, `INTAKE_GAP`; `UNAVAILABLE` is a status |
| Independent code review | Per task, on each reviewed revision | Per lane and shared scope, on the composed commit |
| Visual review | Per task | Per lane |
| Integration review | At a real boundary (dependent output, shared file or interface) | None; covered by shared scopes |
| Plan review | Rolling: after `CHANGES_REQUIRED`, dispatch while the amendment is re-reviewed; a defect blocks its scope until cleared | Initial plan only: `RECHECK` holds only named tasks; same reviewer; once closed, no amendment is re-reviewed |
| Requirement problems | `PLAN_DEFECT` + `office amend plan --contract --redirect ...` / `office submit --redirect ...` | `INTAKE_GAP` + `office amend requirements --quote ...` |
| Round budget | Gear `*_max_rounds` | 3 substantive rounds per RECHECK sequence (lane cap configurable), then `office waive` or `office decide` (lanes) or orchestrator-owned findings (plan; cap user-overridable) |
| Waivers | `office approve waive T2:<gate> --quote ...` (user) | Lane gates; landing authority, except `office waive` on a `RECHECK`; bound to the composed tree |

### Out-of-scope defects from executors

If you find a separate defect outside your task's file scope, report actual vs expected
behavior and evidence before submitting:

```sh
office raise --kind out-of-scope-defect --path path/to/file -- "<evidence>"
```

The report does not widen your scope or block you from finishing the task. It survives
the reporter's submit, revocation or replacement, and holds the affected lane and
final integration. Office does not infer durable reports from deliverable prose. The
orchestrator reads the report in `office status` and records a specific disposition:

```sh
office answer defect:<id> -- "follow-up: <tracking issue>"
```

Use `fixed: <evidence>` for a verified repair or `dismissed: <reason>` if it is not a
defect. The disposition does not waive the independent review.

## A task that merged the default branch

When the composed commit holds a newer default-branch commit than the run's base, the lane review and the subagent
audits read the diff from that commit (#1751). Office asks the remote for the branch's tip and uses only a commit that
tip contains, never a local ref or a commit a task names. The diff shows everything that differs from that branch,
conflict resolutions included. The brief lists the files that came with the merge and the files both sides changed.
Work of the run that is already on the default branch stays in the diff. When the remote cannot be read, or no single
commit separates the two histories, the diff starts at the run's base as before.
