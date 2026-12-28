# XS–XL complexity gears and independently sized task dispatch (#809)

This is the normative runtime boundary for **new runs**. It complements—not replaces—the [SDLC contracts](../README.md), runtime safety gates, pinned user requirements, authorization, reproducible tests, lease fencing, independent convergence and release approvals.

## Pinned run gears (complexity is not risk)

For **new work** (a new project, or a new component with nothing it must fit into) that benefits from one continuous strong builder instead of many handoffs, the separately selected `--gear greenfield` provides **2-3 internal phases inside one XL-routed executor task, with one end-of-build convergence review**. It is never auto-fitted, and the risk/authorization/checks floors remain. See [greenfield / lean gear](greenfield-lean-gear.md).

| Run gear | Planner | Producer mode | Producer self-review | Independent plan review | Independent convergence | Verification |
| --- | --- | --- | --- | --- | --- | --- |
| XS | Minimal inline plan | Orchestrator-inline, bounded low-risk by default | Four-lens inline ledger | Only if risk requires | Only if risk requires | Deterministic and applicable acceptance checks |
| S | Compact plan | Dedicated executor; inline only on recorded cost-to-success evidence | Ledger with an in-session subagent per lens (no Office audit, #1233) | Risk floor only | Yes | Deterministic and applicable acceptance checks |
| M | Structured plan | Dedicated executor; documented single-task inline exception possible | Ledger with an in-session subagent per lens (no Office audit, #1233) | Risk floor only | Yes | Deterministic and applicable acceptance checks |
| L | Deeper coordinated plan | Dedicated executor(s) | Ledger with an in-session subagent per lens (no Office audit, #1233) | One independent reviewer | Yes | Deterministic and applicable integration checks |
| XL | Dedicated architecture/decomposition | Multiple coordinated waves, independent task sizing | Ledger plus **up to 4 runtime specialist subagents** per task | Independent **lead + 3 mandatory Goldfish**; up to 2 evidence-triggered hazard audits | Yes | Full applicable integration/visual/recovery verification |

A new run's **complexity** gear is pinned by the orchestrator at intake (or explicit authorized creation) from scope, coupling, uncertainty and multiwave coordination; the **risk** classification and floor remain independent. The planner may recommend size but cannot silently weaken the run's effective gates. Risk amendments need the existing authorization path; any change to accepted user scope needs its existing approval. The plan reviewer is **not** a gear-policy reviewer and has no L-to-XL reviewer-triggered escalation or reviewer-managed swarm.

Historical gear aliases are still accepted only when explicitly selected for compatibility. Such starts retain the original legacy funding contract, emit a compatibility notice, and cannot be mistaken for new XS-XL runs. CLI help advertises XS-XL as the default; removing explicit aliases would break established legacy start integrations. Existing pinned runs resume unchanged.

### Self-review subagents (`self_review_subagents.py`)

#1233 (Rico, 2026-11-17): a run started after #1233 funds Office's per-task audit on **XL only** (`review.self_review_audit_gears`, pinned at start). S, M and L tasks get no separate audit session: the executor's focused self-review fans out one in-session subagent per lens, as before #809. A run started earlier keeps auditing S, M, L and XL.

For convergence-v1 runs each funded gear gets exactly **one** `combined` subagent per task: edge cases and test strength in one read-only pass, with platform/build only when the scope touches it. Security is covered by the convergence reviewer. The paragraph below describes the funding a run pinned to v3.1 keeps.

The lane review answers every blocking audit finding by code (#1789). Its brief lists them as `A101`, `A102`, and so on. The reviewer repeats each as a `FINDING` line under that code (blocking or non-blocking), or writes `RETRACT <code> | <evidence>`. An `APPROVED` that leaves one out is asked again (`gates.review_reprompt_max` times), then ends as `INVALID_RESULT`: no verdict, no round spent, and `office status` names the open codes and the command that runs the review again. A `RECHECK` that leaves one out keeps it as a blocking finding. `office inspect convergence` shows how each was answered.

Only pinned `run-gear-1` runs fund them, and each is an independently launched reviewer session on the task's accepted revision, advisory only and never a convergence verdict or round. XS funds none (the executor's inline four-lens ledger is all of it). S and M fund one `four-lens` subagent per task. L and XL fund **up to four specialists per task**: `edge-cases` and `test-strength` always, `security` when the run risk is elevated or irreversible, the blast radius is production, or the task scope names auth, security, permission, secret, token, crypt or credential paths, and `platform` when the scope touches scripts, CI, packaging or manifests or the descriptor domain is infrastructure. A missing, invalid or wrong-commit report blocks convergence review (fail closed) and spends no round. A report for the same revision, commit and rubric is reused.

### Real XS inline vs S/M exception

New XS tasks with low risk and bounded XS/S-size work acquire their normal fenced lease and isolated worktree, but use an **external/orchestrator worker session**. The CLI explicitly says **no executor model launched**; the orchestrator completes the implementation under Office's worker environment and uses `office preflight` and `office submit`. Neither this nor any S/M exception bypasses the worker's scope, authorization, evidence, deterministic checks, independent review or landing gates. A single task alone is not an exception. A risk classification is never a complexity classification.

Inline rules (`task_sizing.execution_mode`), applied per task, each recording owner, reason and estimated savings:

| Run gear | Inline when | Otherwise |
| --- | --- | --- |
| XS | low risk and the task is XS or S (an M task delegates) | dedicated executor |
| S | low risk, an XS-M task and a measured `inline=<n> dedicated=<n> <unit>: <evidence>` estimate with both costs above zero, at least 12 characters and 3 words of evidence, and inline strictly cheaper | dedicated executor |
| M | low risk, an XS-M task and the run has exactly one task and a measured, strictly cheaper total cost-to-success estimate | dedicated executor |
| L, XL, legacy gears | never | dedicated executor |

Elevated risk always delegates. An inline task keeps its fenced lease, scope, self-review subagents, convergence review and landing.

Runs started after #1297 pin a fastlane policy and decide through it (see [Fastlane](#fastlane-1297)); the table above is what runs pinned before it keep.

## Fastlane (#1297)

Fastlane means the **orchestrator leads a task with its own strategy**, instead of Office routing and dispatching an executor. It may implement inline or use its own in-session subagents, with no model floor on those subagents (Rico, 2026-11-21). **One independent code review is always mandatory**, at every gear including XS, with the usual 3-round cap. The gear still decides planning and plan review. Fastlane removes only Office executor routing.

The policy is pinned at `office start` in `gates.fastlane`:

| Policy | Set by | Who leads a task |
| --- | --- | --- |
| `on` | `--fastlane` | The orchestrator, at any XS-XL gear, any task size and any risk. The invoker's flag always wins. |
| `off` | `--no-fastlane` | An Office executor. |
| `auto` | default | XS gear with an XS or S task on low risk: the orchestrator. Otherwise the orchestrator only when Office is sure: low risk, a known task size, and all three checks below pass. "Not sure" delegates. |

The three `auto` checks compare orchestrator-led with its own strategy against Office-routed executors:

- **Quality:** the task's `inline_quality:` descriptor starts with the orchestrator's own route, `<harness>/<model>@<effort>: <why>`. Office looks the route up in the catalog and applies the executor floor for the task's size (#809). A route that is missing from the catalog or below the floor fails the check, and the plan review judges whether the named route is the real orchestrator.

An orchestrator-led task does not depend on an executor route qualifying. When none qualifies, dispatch records the task on the orchestrator's own route from `inline_quality`, which is also the overflow handoff target. If that route is missing or unusable too, dispatch refuses and says why.
- **Time:** no two live tasks could run in parallel (one task, or a dependency chain).
- **Cost:** `inline_advantage: inline=<n> dedicated=<n> <unit>: <evidence>` is strictly cheaper. "inline" counts the orchestrator plus its subagents.

Each decision is recorded in the task's route record (`execution_mode`, `decision_version: execution-mode-2`, `fastlane`, `fastlane_checks`). Greenfield and runs started before #1297 have no fastlane gate and keep their execution rules.

**Too big:** while an orchestrator-led task is live, two triggers record `gates.fastlane.overflow`:

- the orchestrator's context crosses `orchestrator_context.threshold_tokens` (default 250000; the same measurement and `ctx-high` notice Office already had)
- the task touches files outside its scope, or more than 2x the base-tree files its scope matches

From then on every task decision delegates. That covers remaining tasks, tasks added by amendment, and `office rerun <task>` of the led task. The `ctx-high` line tells the orchestrator to commit a checkpoint and hand the rest to executors. Inside Herdr it then runs `/compactable` and compacts on `COMPACT NOW`; rico-mode's SO81 watcher prompts the same deduped check. Anywhere else the line is a one-line suggestion to compact. It never blocks or fails a gate.

**Cost:** with `economics.collect: true`, `office economics ingest` also reads Claude subagent transcripts (`<session>/subagents/*.jsonl`) as role `root-subagent`, and attributes root turns inside a led task's dispatch window to that task. With collection off, the route record says `cost_measured: false`: the cost is unknown, never zero.

## Per-task sizing, profiles and adaptive routing

At plan acceptance, every implementation task gets `task_size`, `task_size_rationale`, `profile`, `task_size_version`, and `profile_version` in its descriptor. Planner-declared evidence is considered; otherwise runtime uses ownership scopes, interfaces, dependency edges, boundedness, work type and uncertainty. Unknown scope defaults to **M**, not XS. XL tasks with independent ownership/interface boundaries carry a **decomposition recommended** flag. Every task in an XL run, including documentation XS tasks, gets its own route.

The four versioned profiles only change the adaptive router's relative weighting when the effective cost policy is *balanced* (explicit money-saver/quota-saver still wins):

| Task profile | Effectiveness | Expected cost to success | Critical-path speed | Quota | User preference |
| --- | ---: | ---: | ---: | ---: | ---: |
| `lean` | .34 | .34 | .20 | .06 | .06 |
| `balanced` | .40 | .25 | .15 | .10 | .10 |
| `deep` | .56 | .13 | .12 | .10 | .09 |
| `discovery` | .52 | .14 | .14 | .12 | .08 |

Eligibility, trust, verified invocation model/effort, the role capability floor, user denials, reserves, live quota, benchmark context, domain/work matching, historical comparable **subtask** size, critical-path latency, expected rework, same-wave spread and per-task overkill still come from the existing adaptive router. The weights never assign a fixed model to a size. Versioned profiles are audit evidence, not new run gears.

### Pinned Intelligence Index floors and ideal executor slates

Only **new XS–XL run gears** apply the following intelligence safeguards to each
independently sized *implementation subtask*, using **Artificial Analysis Intelligence
Index v4.3.2**. A parent XL run can dispatch an S task against the **S floor 38**; the
parent gear never supplies a stronger/weaker subtask floor. An equal score passes.
Missing, wrong-version, nonnumeric, or below-floor evidence fails ordinary execution.
Legacy pinned run presets retain their historical contracts.

| Subtask size | Minimum intelligence |
| --- | ---: |
| XS | 31 |
| S | 38 |
| M | 40 |
| L | 44 |
| XL | 47 |

The soft ideal executor slates live in [`catalog/executor-policy.yaml`](../catalog/executor-policy.yaml).
Read the effective policy with:

```bash
office route policy --effective --role executor
```

These preferences do not guarantee that a route is eligible or available.

**Required guardrails:** For new gears, when eligible Claude Code and agy Sonnet
routes (either generation) have the same effort, the adaptive ordering places agy
immediately after Claude Code and its superseded predecessor if Claude Code is within the displayed slate and agy does not already precede it.
The displayed slate can truncate agy when Claude Code occupies its last position.
Adaptive selection may still choose another model for task fit; legacy runs retain
their ordering. This applies to M and L as well as other new-gear task sizes.
Reserve Opus automatic executor routing for **genuinely XL subtasks**, even inside
an XL parent run. No active MiMo routes. Haiku 5.5, Sol 6.1, Terra 6.1, Argon and
GLM conditional rows are never promoted merely because they appear here.
L Argon **Medium** cannot inherit Argon High's AA score. A user-approved, auditable
exception (`executor_slates.floor_exception`) lets exactly `gemini-4-argon` at
`medium`, executor role, subtask size `L` pass only the AA intelligence-floor check
while its Medium score is unpublished: no score is fabricated, the 44 floor stays for
every other model, effort and size, a published score is judged on merit, and
registration, conformance, trust, quota and risk gates still apply. Each use is
recorded as `routing.floor_exceptions` in the routing audit. A currently
eligible route may depart from this ideal order for cost-to-success, benchmark fit,
harness capability, quota, latency, prior rework, domain or explicit user preference.
Preview and actual dispatch must explain that departure, the skipped candidate,
and the correct fallbacks.

GPT-6.1 Terra's six version-pinned AA scores (non-reasoning 33, low 36, medium 41,
high 44, xhigh 45, max 48) are registered by merged PR #811 as **conditional catalog entries**
(`dispatchable: false`, discovery-eligible), not active dispatch claims until they pass
conformance. GPT-6.1 Sol Medium is also discovery-only until exact harness
qualification. Bounded **discovery trials** can investigate missing benchmark
provenance only where existing S/M discovery consent and risk rules permit, but
must never trial a **known below-size-floor score** or violate the XL Opus rule.
A discovery probe is not ordinary dispatch eligibility.

### Example: mixed-size XL run (illustrative, not a live dispatch)

A hypothetical cross-service reconciliation run: effective **XL** gear because 3 coupled services, shared interfaces, multiwave integration and recovery; risk **repo** (not production). Lead independent plan reviewer + requirements/architecture/readiness Goldfish, one authoritative verdict; convergence, verification and authorization still apply.

- Wave 1 `T1 M` shared schema discovery: open bounds and API review → `discovery`, delegated; choose from the live candidate slate.
- Wave 2 `T2 XS` bounded docs/config cleanup, 1 scope, no API change → `lean`, delegated **because run gear XL**, never XL-sized task or XL reviewer just because of the run.
- Wave 2 `T3 L` multi-service failure recovery, interfaces+dependency edges → `deep`, delegated; candidate can be much stronger than T2.
- Wave 3 `T4 S` test fixture updates, reversible single scope → `balanced`, delegated with task-sized historical analogues.

`office inspect plan` / `PLAN.md` show the pinned gear reason and funded gates, each task's size rationale, versioned profile, **preview-only** preferred route and qualified fallbacks, and actual dispatched route after launch. `office dispatch` shows the selected route or explicitly identifies orchestrator-inline preparation (never a fake model launch). Replans and retries write versioned route-audit deltas and keep previous evidence.

## XL Elephant/Goldfish review boundary

The Elephant owns discovery, decomposition and the effective plan. The runtime—not the plan reviewer—funds XL. Exactly **three mandatory, independently launched** Goldfish review (1) frozen requirements and comprehension, (2) actual repository architecture, reuse and failure modes, and (3) implementation readiness and integration. The runtime selects **at most two** safety/interaction/security hazard auditors from evidence and logs each reason. The lead receives the independent structured findings, deduplicates and emits **the one normal plan verdict**. Missing or invalid Goldfish output blocks the lead; it is never synthesized as an approval. Reviewers see frozen requirements, the plan and repository evidence, never the planner's private conversation. L runs, including L runs with XL-sized tasks, never invoke the XL fanout.

## Read-only rollout observations (not release authorization)

To inspect the settled results of an XS–XL pilot on a **copy** of `runs.db`:

```bash
python scripts/issue809_rollout_report.py --runs-db /path/to/COPY/runs.db
```

The report covers only newly pinned XS–XL runs and reads recorded `runs.db` data:

| Metric | Source |
| --- | --- |
| Cost per accepted task | summed `money_actual` over every attempt, only when **every** attempt has a recorded value (missing money is never $0) |
| End-to-end latency | per accepted task, task row creation (plan acceptance, so queue and wait count) to the last `task.accepted` event; mean, median, max, sample count and the number of accepted tasks without usable timestamps |
| First-pass acceptance | share of tasks whose first executor attempt succeeded |
| Rework | executor dispatches after the first, total and by first size |
| Undersizing | tasks whose later attempt carries a larger size than the first (`undersized_tasks`) |
| Review gate violations | `review.degraded_fallback` events, where a non-independent reviewer stood in |
| Permission gate violations | `submit.refused` events with code `outside-scope` |
| Landing gate violations | `pr.merged` events with no unrevoked `merge` authorization at or before the merge |

`gate_violation_count` is the sum of those recorded signals. A zero is the absence of a recorded signal, so `gate_violations_certified_zero` stays `false`. Worker-active seconds are reported separately and are not latency.

**Unexecuted counterfactual routes are not measured.** The report observes the routes that ran; it cannot say how another model would have done, and `counterfactual_routes_measured` is `false`.

**Still required before production/default rollout:** representative local history and first-pass/rework calibration; exact Codex/Claude/agy/Opencode harness conformance; a staged rollout owner with rollback and monitoring. A report against an empty or synthetic database authorizes no model promotion, reviewer bypass or release.

## Herdr pane labels

Every Office-launched Herdr pane for a task, executor or reviewer, shows the task's size class as a bracketed tag before the model tag, for example `auto-office T1 #809 PR-A gears [L] [sonnet high]` or `... review [L] [sonnet high]`. The size is the task descriptor's `task_size`. A task with no size, and plan and integration panes that have no task, show no tag.

## Legacy migration and pin safety

The historical six presets (`direct`, `direct+review`, `light`, `quick`, `express`, `full`) were removed with the 3.0 runtime without a compatibility path: `office start --gear direct` is an invalid choice, and a run still pinned to one fails on resume, status and dispatch with the `gear-removed` error (pick XS/S/M/L/XL and start a new run). `run-gear-1` is the only gear model. Older descriptors without a task size retain their original run-size fallback during routing. Historical event, revision, review, learner and catalog data are never rewritten. In every version, explicit user authorization, scope/lease fencing, immutable revision-bound review, checks, integration and real merge/deployment approvals stay authoritative.


## M executor Haiku High transition (#861, October 28, 2026)

For new M subtasks, Sonnet Medium remains a disclosed operational fallback.
The effective policy shows the current preferred slate; never claim a route
was selected or dispatched when it is absent or unqualified. Other sizes,
planner/reviewer funding and historical pinned runs are unchanged by #861.

The exact `claude/claude-haiku-5-5@high` M executor/worker route has a
narrow owner-authorized AA v4.3.2 38-vs-40 size-floor exception. The real
numeric score must be present, not invented or inferred from AA v5. The
exception does not bypass registration, exact CLI/model/effort conformance,
quota, discovery trial limits, permissions or safety. Keep the catalog
`dispatchable: false`, `discovery: eligible` until proven; fall back to
known-working routes in the meantime.

**Separate explicit user-authority path (#837/#845/#850):** An authenticated
user-owned exact role allow, user-configured preferred route, or validated
override receipt may intentionally authorize a catalog-disabled route. This
does **not** prove that the CLI can launch the requested model and effort, does
not change the shipped catalog status, and is never inferred from the default
size slate. The user's rules take precedence over shipped preferences. Such
explicit authority follows its own scope, receipt and remaining runtime
safeguards; it must not be portrayed as automatic Haiku qualification.
