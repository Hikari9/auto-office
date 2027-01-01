"""The `office` command line.

Flat semantic verbs. Default output is a few lines ending in `next:`; hashes,
paths, event ids and routing detail are behind `office inspect`, --verbose and
--json. Exit codes: 0 ok, 1 failure, 2 usage, 3 no/ambiguous run,
4 refused by a gate or rule, 5 pinned runtime unavailable.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from office import version
from office.result import Result

PRIMARY = """\
Auto Office {ver}

  office start "<goal>"             create a run; queues the planner when policy requires one
  office resume [run]               bind this session to a run and show where it stands
  office resume --wake-off          turn off root wake-up; wake is on by default when bound in a Claude Herdr pane
  office status                     what matters now, ending with the next legal action
  office wait [--timeout S]         block until something needs you (exit 0), a stall (3), an agent's
                                    question (5), or timeout (124); orchestrators: always run in the background
  office dispatch <task>... [--parallel]
                                    launch tasks (routing, worktrees, leases are automatic)
  office preflight                  executor: read-only checks before submit (ready|fix|wait|stop)
  office submit                     planner/executor: submit your plan or your work
  office raise [--kind question|blocker|scope-request|out-of-scope-defect] [--path P ...] -- "<text>"
                                    executor: stop for a decision or a blocker without submitting (office raise --help)
  office amend <scope> -- "<delta>" change the plan (scope: plan, T2, or T2,T3)
  office amend options --prs|--no-prs --quote "<user approval>" --confirm
                                    amend live task PR publishing with user confirmation
  office amend <task> --add-check "<cmd>" | --add-accept "<text>" | --set depends=T1  change the task's enforced contract
  office amend <scope> --no-review --reason "<why>" -- "<delta>"   ordinary amendment, no plan review
                                    (only matters while plan review is open; a closed review never reopens)
  office amend requirements --quote "<words>" --deploy-preview|--deploy-prod|--deploy-verify "<cmd>"|none
                                    change a run's structured deploy command, or clear it with none
  office amend route <task> --as <harness>/<model>[@effort] --quote "<words>" [--restart]
                                    declare a pending task's route, or re-record a live dispatch's model
                                    (same harness); --restart relaunches it
  office amend route <task> --auto --quote "<words>"
                                    clear a pending task's declared route: it routes automatically again
  office ack <amendment-id>         worker: record that you applied a delivered amendment
  office rerun <task> --resume|--fresh [--stash-wip] [--ignore-deps] [--reroute | --as <harness>/<model>[@effort] [--cli ARGV | --external]]
                                    [--review-as <harness>/<model>[@effort] [--review-cli ARGV | --review-external]]
                                    after a worker ends: continue its session, or start a new one with the findings
  office executor-context <task> rotate|continue|threshold <tokens>
                                    answer an executor's context signal: rotate to a fresh session on the same
                                    worktree, keep going (not repeated until the next episode), or set this task's cap (0 disables)
  office prompt <task|dispatch> -- "<message>"
                                    message a live pane agent and confirm it was submitted (never herdr pane run)
  office answer <task|dispatch> <n> | -- "<text>" | --choice <n>|--keys <keys> [--expect <fp>]
                                    answer the question a pane agent is waiting on (a number presses that option)
                                    or a worker's `office raise`; a headless worker is queued the answer
  office dismiss <task|dispatch|--all>
                                    close the kept panes of ended dispatches (final text is saved first)
  office self-improve               print the manual bug-filing workflow and the run's bug? signals
  office land --batch batch.json [--dry-run|--retry-full]
                                    land ordered run/PR lanes; full suite on the composed lanes before any merge
  office close                      finish the run after acceptance and landing
                                    (--landed-externally <pr>: its work merged through another PR)
  office benchmarks brief|submit <f> opted-in runs: one background refresh of missing benchmark scores
  office harness scaffold|validate|smoke|list|sync|manifest
                                    register a harness: draft a user adapter, check it, one throwaway-repo launch
  office route policy --effective --role <role> [--size XL] | allow|neutral|deny|clear <route> --role <role> [--size XS,S]
                                    role-scoped user allow/neutral/deny (no active run required)
  office route override <route> --role <role> --run <id> --reason "<why>"
                                    user-issued one-off deny override (terminal, or --rico-quote/--quoted-at); a route
                                    without @effort (harness/model, harness, model family) takes the task size's effort
  office route migrate [--apply|--rollback]
                                    dry-run, apply or roll back the legacy trust/deny -> role policy migration
  office model add|list|disable|enable|verify|registry|policy|ceiling|unceil
                                    catalog, global user policy and lineage retention

  office list                       runs in this repository (--all for every run)
  office inspect [run|task|gate|evidence|events|route|learner|trust|convergence|economics|efficiency] [id]
  office context [--since SEQ]       bounded root snapshot from runs.db (goal, plan, tasks, gates, next, stale refs)
  office card status|sync | link <card>|--create
                                    the run's display-only herdr-projects board card (docs/board-card.md)
  office economics ingest [--file F [--from-harness H] [--from-session S] [--role R]]
                                    opt-in (economics.collect): record measured token/cache usage
  office decide <lane> escalate|continue|waive|stop --quote "<user's words>"
                                    the user's choice once a lane review spent its 3 RECHECK rounds
  office waive <lane> --reason "<why the open findings are acceptable>"
                                    the orchestrator's choice once a lane review spent its RECHECK rounds: accept the
                                    residual risk (the verdict stays RECHECK; not landing authority)
  office disposition <scope>:<F-id> fix|fixed|dismissed|follow-up -- "<note>"
                                    close a non-blocking (APPROVED) finding, or a plan finding the orchestrator
                                    owns after plan review's round cap; fix routes it, no re-review
  office review <T1|L-T1[:convergence|visual]> [--as <harness>/<model>[@effort] [--cli ARGV | --external]]
                                    re-run only the review of the same revision when no reviewer answered it
                                    (UNAVAILABLE, ATTENTION, INVALID_RESULT): on --as, else the next fallback route;
                                    never an executor, no round spent, a pinned reviewer kept unless --as re-pins it
  office review <T1|L-T1:convergence|visual> --report <file>
                                    the orchestrator reviews it itself: recorded degraded, non-independent, never a
                                    waiver; refused for the session that produced the work
  office review plan --quote "<user's words>" [--rounds N]
                                    the user's explicit request for another plan review (a new bounded cycle)
  office review plan --as <harness>/<model>[@effort]
                                    while plan review is open: re-pin the plan reviewer and re-run only that review
  office config [<key> [<value>]]   read or set preferences like git config (--list, --unset, --edit, --repo)
  office config --run <id> --apply-routing --quote "<user's words>"
                                    re-pin one run's roles and routing (not quota) from the current config files
  office config --run <id> --apply-quota --quote "<user's words>"
                                    re-pin one run's quota reserves and budgets from the current config files
  office config --run <id> --apply-verification --quote "<user's words>"
                                    re-pin one run's check timeouts and check concurrency
  office config --run <id> <key>    the value that run pinned at start (what its gates use)
  office queue list|add|pause|resume|priority|demote|auto
                                    the machine-level scheduler queue (--run <id> [--task T] for a run);
                                    pausing a whole run also holds its queued integration checks until resume
  office web start|stop|status|serve [--port N] [--fixture small|large]
                                    the local Office web UI (loopback only)
  office setup                      interactive: choose preferred agents, models, and cost policy
  office onboard [--harness H]      first-run onboarding: status, eligible routes, current-harness integration
  office onboard --planner|--executor|--reviewer <office|keep|harness/model@effort> | --skip
                                    record onboarding answers as user-level preferences (or keep them all)
  office onboard [--enable-free-models | --disable-free-models]
                                    opt in to catalog models marked free (default off)
  office onboard --harness-preference office|keep|recommended [--harness-budget PROVIDER:HARNESS=USD ...]
                                    answer which harness to prefer where harnesses share a model (budgets derive weights)
  office doctor                     check the installation, hooks, and runtimes
  office update [--check]           update Auto Office itself; --check looks for release/source updates
  office upgrade [run] [--to X.Y]   move a run to a newer release line (dry run; --apply)
  office prune [--run <id>]         show finished runs that office prune -f would remove
  office cleanup --older            preview leftover worktrees from older finished runs
  office cleanup --run <id> --apply  opt in to one verified run's safe worktree cleanup
  office cleanup --run <id> --decline  preserve this older run; suppress future prompts
  office worktree check <path>...   say whether any linked worktree may be removed, with every reason (changes nothing)
  office worktree remove <path> [--apply]  save, check again, remove it; never --force
  office gc [--dry-run] [--older-than DAYS] [--max-gb GB] [--schedule install|remove|status]  remove finished runs' worktrees (unmerged work saved as .patch first; keeps live)

Global flags: --run <id>, --json, --verbose. Every command ends with `next:`.
Principles: MANIFESTO.md. Operating contract: SKILL.md and docs/review-convergence.md.
"""

RAISE_HELP = """\
office raise [--kind question|blocker|scope-request|out-of-scope-defect] [--path P ...] -- "<text>"

Executor (inside your task worktree): stop on something only the orchestrator resolves, without submitting.
It needs no commit and records a durable event for this run, task, dispatch and session. Your task is
blocked (not live) until the orchestrator answers; `office wait` wakes it once and `office status` keeps it
listed. Use it instead of `office submit` when you cannot finish: submit takes finished work only.

  question       you need a decision (ambiguous spec, a choice between approaches)
  blocker        something outside your control stops you (a missing prerequisite, a broken environment)
  scope-request  finishing needs a file outside your SCOPE: add --path <repo-relative path> for each
  out-of-scope-defect  you found a separate defect outside SCOPE: add --path <repo-relative path> for each.
                      Keep working in your own scope; the report holds convergence until dispositioned.

The same text from this session again records nothing new. The answer arrives as a message in this session
(a prompt in a pane, your next office command if headless); if the session had ended it is in the next
session's brief. An answer never changes your contract: a scope-request is granted only by a contract
amendment, which also unblocks you. Then continue and run `office submit` when the work is done.
Only the orchestrator dispositions an out-of-scope defect, with `office answer defect:<id> -- "fixed: <evidence>"`,
`follow-up: <issue>` or `dismissed: <reason>`. A report does not widen task scope or waive reviewer gates.
"""

SUBMIT_HELP = """\
office submit

Executor (inside your task worktree): captures the worktree exactly as it is,
committed and uncommitted, and starts every applicable check and review.
Submitting the same tree again is safe; it reports the existing submission.

A submit refused for a file outside your scope blocks the task and the orchestrator sees it. To
ask for more scope instead of reverting:
  office submit --request-scope <path> [--request-scope <path> ...] -- "<reason>"
It records a contract-amendment request with the diff and waits; you are told to resubmit once amended.

Substantive in-scope work needs a current self-review ledger (OFFICE_SELF_REVIEW.md, format in your brief) whose
COMMIT is the HEAD you submit; submit records it against the revision. A stale ledger or uncommitted work it does
not cover is refused. Empty and read-only work is exempt on its own. On a low-risk task (inline self-review tier)
a trivial or mechanical change may submit without a ledger:
  office submit --self-review-exempt trivial|mechanical -- "<reason>"
The exemption is recorded on the revision. Independent review applies either way.

A task with accept criteria is refused when the tree equals its base (make the change, or `office raise` if the
criteria already hold). To acknowledge that they already hold: office submit --no-change -- "<why>"

Planner / orchestrator planning inline: submits .office/plans/<run>/PLAN.md (one draft per run). Format:

{fmt}
Every task declares `task_size: XS | S | M | L | XL` and `task_size_rationale:`: task_size is required, and a plan or
amendment with an unsized task is refused as plan-invalid (greenfield runs pin one XL task and omit it).
Checks (task `checks:` and the run-level `checks:` under Requirements):
- Every check must be non-mutating. A check that edits the tree (a formatter
  or `lint --fix`) makes the task's checks STALE; use the check-only form.
- Run-level checks run on a freshly composed integration worktree that holds
  only what is in git, recreated on every compose. Installed dependencies
  (node_modules, a virtualenv) are absent, so a check needing them must install
  them itself, e.g. `pnpm install --frozen-lockfile && pnpm lint`. Otherwise
  it reports "command not found" and integration stops UNAVAILABLE.
- A root Next.js package with a `build` script needs its build as its own check
  item in the run-level checks. A build chained with `&&` does not count, and
  the lane review does not start without it:
    checks:
    - pnpm install --frozen-lockfile && pnpm lint
    - pnpm run build
  That review checkout is installed only by `worktree.setup` in
  .auto-office/config.yaml; office resume takes a value set after the start.
- Inline planning: to change a task's contract, edit its entry in
  the run's PLAN.md first, then office amend <T> --contract; an amendment whose
  PLAN.md does not change the named task is refused.

Plan review (convergence-v1 runs) reviews the initial plan only. RECHECK holds only
the tasks its blocking findings name: revise the plan and submit again for the same
reviewer. APPROVED dispatches at once and closes plan review; its findings are fixed
or dispositioned (office disposition plan:P<n> ...) with no re-review. At the round
cap (3, or the user's office start --plan-review-rounds N) a RECHECK closes plan
review unapproved: the orchestrator owns the remaining findings, fixes each in the
plan or accepts it, and records office disposition plan:P<n> fixed|dismissed|follow-up
-- "<rationale>". Once closed, no amendment is reviewed again; only the user reopens
it (office review plan --quote ...). INTAKE_GAP names a user decision: ask the user,
record it with office amend requirements --quote ..., then revise the plan.

Runs pinned to the v3.1 review contract only:
Plan defects (PLAN_DEFECT): trace each to the requirement or assumption behind it.
A plan-only cause is fixed in the plan. A requirement or assumption cause goes to
the user, and the revision that follows their answer is submitted with it:
  office submit --redirect P3 --root-cause "<requirement or assumption>" \
      --quote "<user's words>" [--requirement "<new requirement>"] [--reviewer same|fresh]
A redirect resets the plan-review round budget. --requirement records requirements
r(n+1), authorized by the same quote. --reviewer same resumes the reviewer that raised
the defect; fresh (the default) routes a new reviewer on another route. The defect
still clears only when a reviewer says CLEARED. If the user judges the defect wrong:
  office approve waive P3 --quote "<user's words>" [--root-cause "<why>"]"""


def _redirect_args(s: argparse.ArgumentParser) -> None:
    s.add_argument("--redirect", metavar="P<n>", help="the plan defect the user redirected (with --quote)")
    s.add_argument("--root-cause", help="with --redirect: the requirement or assumption that causes the defect")
    s.add_argument("--requirement", help="with --redirect: the redirected requirement; records r(n+1)")
    s.add_argument("--reviewer", choices=("same", "fresh"), help="with --redirect: who re-reviews (default fresh)")


def _redirect(args) -> dict | None:
    if not getattr(args, "redirect", None):
        return None
    return {"defect": args.redirect, "quote": args.quote, "root_cause": args.root_cause,
            "requirement": args.requirement, "reviewer": args.reviewer}


# `amend route` takes only --as, --quote, --restart, and --auto. These amend the plan, so `amend route` refuses them
# instead of dropping them (#896).
_ROUTE_AMEND_ONLY_FLAGS = {
    "contract": "--contract", "requirements": "--requirements", "no_review": "--no-review", "reason": "--reason",
    "drop_criterion": "--drop-criterion", "add_criterion": "--add-criterion", "drop_non_goal": "--drop-non-goal",
    "add_non_goal": "--add-non-goal", "add_accept": "--add-accept", "drop_accept": "--drop-accept",
    "add_check": "--add-check", "drop_check": "--drop-check", "set_fields": "--set", "redirect": "--redirect",
    "root_cause": "--root-cause", "requirement": "--requirement", "reviewer": "--reviewer",
    "deploy_preview": "--deploy-preview", "deploy_prod": "--deploy-prod", "deploy_verify": "--deploy-verify",
    "prs": "--prs", "no_prs": "--no-prs", "confirm": "--confirm", "orchestrator": "--orchestrator", "fresh": "--fresh",
}


def _parser() -> argparse.ArgumentParser:
    def flags(**default):
        f = argparse.ArgumentParser(add_help=False)
        f.add_argument("--run", dest="run_arg", **default)
        f.add_argument("--state-dir", dest="state_dir", help=argparse.SUPPRESS, **default)
        f.add_argument("--harness", help=argparse.SUPPRESS, **default)
        f.add_argument("--session", help=argparse.SUPPRESS, **default)
        f.add_argument("--json", action="store_true", **default)
        f.add_argument("--verbose", "-v", action="store_true", **default)
        return f

    # Subcommands repeat the global flags without defaults, so a flag given
    # before the subcommand (office --run X status) is not reset by it.
    common = flags(default=argparse.SUPPRESS)
    p = argparse.ArgumentParser(prog="office", add_help=False, parents=[flags()])
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--version", action="store_true")
    sp = p.add_subparsers(dest="cmd")

    s = sp.add_parser("start", parents=[common], add_help=True)
    s.add_argument("goal", nargs="?")
    s.add_argument("--gear", choices=["XS", "S", "M", "L", "XL", "greenfield"], metavar="{XS,S,M,L,XL}",
                   help="New run gear (XS-XL); greenfield is explicit opt-in for one cohesive build")
    s.add_argument("--new-work", nargs=2, metavar=("yes|no", "WHY"),
                   help="the orchestrator's intake judgement: is this new work (a new project, or a new component "
                        "with nothing it must fit into), and why; new work with no --gear is refused until the "
                        "invoker picks greenfield or XS-XL")
    s.add_argument("--playbook", default="Change", choices=["Change", "Restructure", "Investigate", "Prototype", "Visual"])
    s.add_argument("--blast-radius", choices=["local", "repo", "production", "production-data"])
    s.add_argument("--size-class", choices=["XS", "S", "M", "L", "XL"])
    s.add_argument("--irreversible", action="store_true")
    s.add_argument("--volume", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--interview", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--adversarial", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--set", action="append", help="config override key.path=value")
    s.add_argument("--base", help="Git ref to start from (use with --no-prs for an existing PR branch)")
    s.add_argument("--planner", choices=["dedicated", "inline"], help="override who writes the plan")
    s.add_argument("--orchestrator", metavar="HARNESS/MODEL@EFFORT",
                   help="the orchestrator's own route; Office plans nothing separately when its model+effort is an "
                        "accepted planner (the harness never counts)")
    s.add_argument("--quote", help="the user's verbatim answer to the planner question, with --planner")
    s.add_argument("--issue", help="the tracking GitHub issue (number or URL)")
    s.add_argument("--no-prs", action="store_true", help="keep task work local: no pushes or per-task PRs")
    card_opt = s.add_mutually_exclusive_group()
    card_opt.add_argument("--card", metavar="ID", help="show this run on that herdr-projects board card "
                          "(default: $OFFICE_BOARD_CARD; with the board installed, Office adds its own)")
    card_opt.add_argument("--no-card", action="store_true", help="no board card for this run")
    s.add_argument("--benchmark-refresh", action="store_true",
                   help="the user's intake opt-in: refresh missing benchmark scores in the background")
    s.add_argument("--end-state", choices=["ask", "preview", "merge", "e2e"],
                   help="the user's intake answer: how far to go after the task PRs")
    for step in ("preview", "prod", "verify"):
        s.add_argument(f"--deploy-{step}", metavar="CMD", help=f"the user-confirmed {step} command")
    s.add_argument("--plan-review-rounds", type=int, metavar="N",
                   help="the user's intake choice: at most N substantive rounds for the initial plan review "
                        "(default 3)")
    s.add_argument("--review-rounds", type=int, metavar="N",
                   help="at most N substantive rounds per lane or shared-scope convergence review (default 3; "
                        "config review.max_rounds)")
    fast = s.add_mutually_exclusive_group()
    fast.add_argument("--fastlane", dest="fastlane", action="store_const", const=True, default=None,
                      help="the orchestrator leads every task with its own strategy (inline or its own subagents) "
                           "instead of Office executor routing, at any size; that size's reviews still apply")
    fast.add_argument("--no-fastlane", dest="fastlane", action="store_const", const=False,
                      help="never fastlane: Office routes executors (XS otherwise defaults to fastlane)")
    s.add_argument("--from-run", metavar="RUN",
                   help="start a new run carrying an earlier run's requirements and plan draft (e.g. to move "
                        "v3.1 work onto the current review contract); the earlier run is not changed")

    s = sp.add_parser("resume", parents=[common])
    s.add_argument("target", nargs="?")
    wake = s.add_mutually_exclusive_group()
    wake.add_argument("--auto-wake", action="store_true",
                      help="accepted for compatibility; root wake is armed by default (see --wake-off)")
    wake.add_argument("--wake-off", action="store_true", help="turn off autonomous root wake-up for this run")
    sp.add_parser("status", parents=[common])
    s = sp.add_parser("wait", parents=[common],
                      description="Block until something needs the orchestrator. Orchestrators always run it as a detached background "
                                  "command (in Claude Code, Bash run_in_background: true) so they stay free for incoming messages "
                                  "and are pinged when it ends; only a harness with no background command that wakes the turn "
                                  "(Codex, agy, pi, Hermes, OpenCode) runs it in the foreground.")
    s.add_argument("--timeout", type=float, default=1500.0, help="seconds before exit 124 (default 1500)")
    s.add_argument("--poll", type=float, default=10.0, help=argparse.SUPPRESS)
    s = sp.add_parser("dispatch", parents=[common])
    s.add_argument("tasks", nargs="*")
    s.add_argument("--parallel", action="store_true")
    s.add_argument("--route", help="advanced: select the executor route ([harness/]model[@effort])")
    s.add_argument("--reroute", action="store_true",
                   help="ignore the plan's route slate and route from current evidence")
    s.add_argument("--as", dest="as_model", metavar="HARNESS/MODEL[@EFFORT]",
                   help="select this executor route as the orchestrator; ordinary routing safety gates apply")
    s.add_argument("--quote", help="with --as/--route: record the user's verbatim authority for a user override")
    s.add_argument("--cli", metavar="ARGV", help="with --as: start exactly this agent argv in a herdr pane")
    s.add_argument("--external", action="store_true",
                   help="prepare the dispatch and print how to start it; launch nothing")
    s.add_argument("--review-as", metavar="HARNESS/MODEL[@EFFORT]",
                   help="pin the code reviewer; it always runs as a fresh session, never the executor's")
    s.add_argument("--review-cli", metavar="ARGV", help="with --review-as: start exactly this reviewer argv in herdr")
    s.add_argument("--review-external", action="store_true",
                   help="with --review-as: you start the reviewer; Office reads its review file")
    s = sp.add_parser("executor-context", parents=[common])
    s.add_argument("task")
    s.add_argument("action", choices=["rotate", "continue", "threshold"])
    s.add_argument("tokens", nargs="?", help="with threshold: whole tokens; 0 disables this task's rotation")
    sp.add_parser("preflight", parents=[common])
    s = sp.add_parser("submit", parents=[common], add_help=False,
                      description="Visual selectors: must be plain CSS (document.querySelector), not Playwright-only selectors; state steps may use Playwright selectors.")
    s.add_argument("-h", "--help", action="store_true")
    s.add_argument("--plan", help=argparse.SUPPRESS)
    s.add_argument("--quote", help="the user's words (a defect redirect)")
    s.add_argument("--request-scope", action="append", default=[], metavar="PATH",
                   help="executor: ask the orchestrator to add PATH to this task's scope (reason after --)")
    s.add_argument("--self-review-exempt", choices=["trivial", "mechanical"], metavar="TYPE",
                   help="executor: submit with no self-review ledger because the change is trivial or mechanical "
                        "(low-risk tasks only; reason after --)")
    s.add_argument("--no-change", action="store_true", dest="no_change",
                   help="executor: acknowledge that the accept criteria already hold with no change (reason after --); "
                        "goes to independent review")
    s.add_argument("reason", nargs="*", help=argparse.SUPPRESS)
    _redirect_args(s)
    s = sp.add_parser("raise", parents=[common], add_help=False)
    s.add_argument("-h", "--help", action="store_true")
    s.add_argument("--kind", default="question", metavar="KIND",
                   help="question (default), blocker, scope-request or out-of-scope-defect")
    s.add_argument("--path", action="append", default=[], metavar="P",
                   help="a repo-relative path the raise is about (required for scope-request and out-of-scope-defect)")
    s.add_argument("text", nargs="*", help=argparse.SUPPRESS)
    s = sp.add_parser("amend", parents=[common])
    s.add_argument("scope")
    s.add_argument("delta", nargs="*")
    s.add_argument("--contract", action="store_true", help="a contract amendment (planner-owned)")
    s.add_argument("--orchestrator", metavar="HARNESS/MODEL@EFFORT",
                   help="with --contract: declare the orchestrator's own route for a run started without one; "
                        "an eligible model+effort plans the revision inline and dispatches no planner")
    s.add_argument("--fresh", action="store_true",
                   help="contract amendment on a dedicated-planner run: start a new planner session instead of "
                        "resuming the last one")
    s.add_argument("--no-review", action="store_true",
                   help="orchestrator veto while plan review is open: an ordinary amendment queues no plan review "
                        "(needs --reason); once plan review closes no amendment is reviewed")
    s.add_argument("--reason", help="why plan review is vetoed (with --no-review)")
    s.add_argument("--requirements", action="store_true", help="a user-originated requirements change")
    s.add_argument("--quote", help="the user's words (requirements changes, defect redirects, route changes)")
    s.add_argument("--as", dest="route_as", metavar="HARNESS/MODEL[@EFFORT]",
                   help="amend route: the live dispatch's new model/effort (same harness); refused on any other amendment")
    s.add_argument("--restart", action="store_true",
                   help="amend route: interrupt the agent and relaunch it on the new route; refused on any other amendment")
    s.add_argument("--auto", dest="route_auto", action="store_true",
                   help="amend route: clear the task's declared route so it routes automatically again; refused on any other amendment")
    prs_mode = s.add_mutually_exclusive_group()
    prs_mode.add_argument("--prs", action="store_true", help="amend options: enable task PR publishing")
    prs_mode.add_argument("--no-prs", action="store_true", help="amend options: disable task PR publishing")
    s.add_argument("--confirm", action="store_true",
                   help="amend options: confirm the quoted user authorization (required without a TTY)")
    s.add_argument("--drop-criterion", action="append", default=[], metavar="TEXT",
                   help="requirements: remove the frozen done criterion this names")
    s.add_argument("--add-criterion", action="append", default=[], metavar="TEXT",
                   help="requirements: add a done criterion")
    s.add_argument("--drop-non-goal", action="append", default=[], metavar="TEXT",
                   help="requirements: remove the frozen non-goal this names (needs --quote)")
    s.add_argument("--add-non-goal", action="append", default=[], metavar="TEXT",
                   help="requirements: add a non-goal (needs --quote)")
    for step in ("preview", "prod", "verify"):
        s.add_argument(f"--deploy-{step}", metavar="CMD",
                       help=f"requirements: change the run's {step} command, or clear it with none (needs --quote)")
    s.add_argument("--add-accept", action="append", default=[], metavar="TEXT",
                   help="add an acceptance criterion to the named task's contract")
    s.add_argument("--drop-accept", action="append", default=[], metavar="TEXT", help="drop a task acceptance criterion")
    s.add_argument("--add-check", action="append", default=[], metavar="CMD",
                   help="add a required check (run at the gate) to the named task's contract")
    s.add_argument("--drop-check", action="append", default=[], metavar="CMD", help="drop a required check")
    s.add_argument("--set", action="append", default=[], dest="set_fields", metavar="KEY=VALUE",
                   help="set the named task's depends, scope, or interfaces (scope/interfaces need --contract)")
    _redirect_args(s)
    s = sp.add_parser("ack", parents=[common])
    s.add_argument("amendment")
    s = sp.add_parser("land", parents=[common])
    mode = s.add_mutually_exclusive_group()
    for m in ("merge", "preview", "e2e"):
        mode.add_argument(f"--{m}", dest="land_mode", action="store_const", const=m)
    s.add_argument("--quote", help="the user's words choosing this end state (ask mode)")
    s.add_argument("--detect", action="store_true", help="propose deploy commands for intake")
    s.add_argument("--rebase", action="store_true", help="move the run onto the newer default branch first")
    s.add_argument("--batch", metavar="MANIFEST.json",
                   help="merge ordered run/PR lanes with one version owner and one full suite before any merge")
    s.add_argument("--dry-run", action="store_true", help="with --batch: validate and show order without merging")
    s.add_argument("--retry-full", action="store_true",
                   help="with --batch: rerun a red full suite without new fix lanes")
    s.add_argument("--redeploy", action="store_true", help="with --e2e: deploy prod again from the merged tree")
    s.add_argument("--mark-deployed", action="store_true",
                   help="with --e2e: the operator confirms the merged tree is already live in prod")
    sp.add_parser("self-improve", parents=[common])
    s = sp.add_parser("close", parents=[common])
    s.add_argument("--handoff", help="PR URL or branch handed to the user for merge")
    s.add_argument("--abandon", metavar="REASON", help="end the run without landing")
    s.add_argument("--landed-externally", metavar="PR", help="the run's work landed through this merged PR")
    s.add_argument("--quote", help="the user's words, when the merged PR does not contain every accepted revision")
    s = sp.add_parser("list", parents=[common])
    s.add_argument("--all", action="store_true")
    s = sp.add_parser("benchmarks", parents=[common])
    s.add_argument("action", choices=["brief", "submit"])
    s.add_argument("file", nargs="?")
    s = sp.add_parser("card", parents=[common], help="the run's display-only herdr-projects board card")
    s.add_argument("action", choices=["status", "link", "sync"])
    s.add_argument("target", nargs="?", metavar="CARD", help="link: the board card id (as rico-mode created it)")
    s.add_argument("--create", action="store_true", help="link: add the run's own card, or adopt the one it has")
    s = sp.add_parser("db", parents=[common], help="the database behind Office (storage layer commands)")
    s.add_argument("db_args", nargs=argparse.REMAINDER)
    s = sp.add_parser("context", parents=[common])
    s.add_argument("--since", type=int, metavar="SEQ", help="also list run events after this event cursor (bounded)")
    s = sp.add_parser("economics", parents=[common])
    s.add_argument("action", choices=["ingest"])
    s.add_argument("--file", help="a transcript or normalized usage JSONL to ingest instead of the run's sessions")
    s.add_argument("--from-harness", dest="usage_harness", choices=["claude", "codex"],
                   help="parse --file as this harness's transcript (default: normalized usage JSONL)")
    s.add_argument("--from-session", dest="usage_session", help="session id for --file")
    s.add_argument("--role", dest="usage_role", help="role for --file rows (root, executor, reviewer, planner)")
    s = sp.add_parser("harness", parents=[common])
    s.add_argument("action", choices=["scaffold", "validate", "smoke", "list", "sync", "manifest"])
    s.add_argument("ident", nargs="?", help="harness (adapter) id")
    s.add_argument("--binary", help="scaffold: the harness executable to probe")
    s.add_argument("--force", action="store_true", help="scaffold: redraft an existing user adapter")
    s.add_argument("--override-seed", action="store_true", help="scaffold: a user adapter replacing a seed id")
    s.add_argument("--file", help="validate: an adapter file instead of an installed id")
    s.add_argument("--model", help="smoke: the model (catalog id or harness slug) to launch")
    s.add_argument("--effort", help="smoke: the effort (default: the catalog row's, else medium)")
    s.add_argument("--timeout", type=int, help="smoke: seconds before the launch is stopped (default 300)")
    s.add_argument("--allow-unsafe-flags", action="store_true",
                   help="smoke: launch a form carrying a permission/trust flag when no safer form exists")
    s = sp.add_parser("route", parents=[common])
    s.add_argument("action", choices=["policy", "allow", "neutral", "deny", "clear", "override", "migrate", "cooldown"])
    s.add_argument("ident", nargs="?", help="harness/model@effort or harness@major/model@effort; override also takes "
                   "harness/model, a bare harness (agy) or a model family (gemini), effort inferred from the task size")
    s.add_argument("--reason", help="override: why this denied route should run")
    s.add_argument("--ttl", help="override: lifetime of the receipt, 1m to 24h (default 30m)")
    s.add_argument("--revoke", metavar="ID", help="override: revoke a receipt")
    s.add_argument("--rico-quote", help="override: the user's verbatim words authorizing it (non-worker callers, no terminal)")
    s.add_argument("--quoted-at", help="override: when the user said it, 'YYYY-MM-DD HH:MM' Manila time (within 24h)")
    s.add_argument("--list", dest="list_receipts", action="store_true", help="override: list receipts")
    s.add_argument("--apply", action="store_true", help="migrate: write the migration (default is a dry run)")
    s.add_argument("--rollback", action="store_true", help="migrate: restore the pre-migration user config")
    s.add_argument("--role", help="one role, e.g. code_reviewer")
    s.add_argument("--effective", action="store_true", help="inspect effective allow/neutral/deny with origin")
    s.add_argument("--wildcard", action="store_true", help="deliberately apply broad route/role rule")
    s.add_argument("--size", help="task size scope: XS|S|M|L|XL (policy: show that size; allow/neutral/deny/clear: comma list)")
    s.add_argument("target", nargs="?", help="cooldown clear: the route (harness/model[@effort]) whose cooldown ends now")
    s.add_argument("--all", dest="cooldown_all", action="store_true", help="cooldown clear: every active cooldown")
    s.add_argument("--quote", help="cooldown clear: the user's words asking for it (recorded in route_audit)")
    s = sp.add_parser("model", parents=[common])
    s.add_argument("action", choices=["add", "list", "disable", "enable", "verify", "registry", "policy", "ceiling", "unceil"])
    s.add_argument("ident", nargs="?", help="add: harness/slug; disable/enable: harness/model[@effort]; ceiling: provider/lineage")
    s.add_argument("--effort", action="append", help="add: an effort (repeat or comma-separate)")
    s.add_argument("--model-id", help="add: the catalog model id (default: the slug's last segment)")
    s.add_argument("--role", action="append", help="add: also allow the new rows for executor or reviewer (code and plan review); repeat or comma-separate")
    s.add_argument("--reason", help="disable: why the row is off")
    s.add_argument("--through", help="ceiling: inclusive generation (e.g. 5.6)")
    s.add_argument("--evidence", action="append",
                   help="verify: <run>/<task> an accepted, independently reviewed task this route produced (repeat or comma-separate)")
    s = sp.add_parser("inspect", parents=[common])
    s.add_argument("what", nargs="?")
    s.add_argument("ident", nargs="?")
    s = sp.add_parser("config", parents=[common])
    s.add_argument("key", nargs="?", help="dotted key, e.g. roles.code_reviewer.preferred_seed")
    s.add_argument("value", nargs="?", help="new value (YAML); a preferred_seed also takes claude/sonnet@high,codex/luna@xhigh")
    s.add_argument("--user", dest="tier", action="store_const", const="user", help="the user file (default for writes)")
    s.add_argument("--repo", dest="tier", action="store_const", const="repo", help="this repository's .auto-office/config.yaml")
    s.add_argument("--unset", action="store_true")
    s.add_argument("-l", "--list", dest="list_", action="store_true", help="what the files set (--all: every effective value)")
    s.add_argument("--all", dest="all_", action="store_true")
    s.add_argument("-e", "--edit", action="store_true", help="open the file in $EDITOR, then validate it")
    s.add_argument("--path", action="store_true", help="print the config file path(s)")
    s.add_argument("--show-origin", dest="origin", action="store_true")
    s.add_argument("--force", action="store_true", help="set a key the shipped config does not define")
    s.add_argument("--apply-routing", action="store_true",
                   help="with --run: re-pin roles and routing (not quota) from the current config files into that run")
    s.add_argument("--apply-quota", action="store_true",
                   help="with --run: re-pin the quota reserves and budgets from the current config files into that run")
    s.add_argument("--apply-verification", action="store_true",
                   help="with --run: re-pin the check timeouts and check concurrency from the current config files")
    s.add_argument("--quote", help="with --apply-routing, --apply-quota, --apply-verification or a --run <key> <value> set: "
                                   "the user's words authorizing it")
    s = sp.add_parser("queue", parents=[common])
    s.add_argument("action", choices=["list", "add", "pause", "resume", "priority", "demote", "auto"])
    s.add_argument("target", nargs="?", help="queue item id, issue ref (add), priority (priority) or on|off|status (auto)")
    s.add_argument("value", nargs="?", help="the new priority (priority)")
    s.add_argument("--task", help="with --run: one task of the run (pausing the whole run also holds its integration checks)")
    s.add_argument("--title")
    s.add_argument("--priority", choices=["urgent", "high", "normal", "low"])
    s.add_argument("--reason")
    s.add_argument("--command-id", dest="command_id", help="idempotency id; a repeat returns the first receipt")
    s = sp.add_parser("web", parents=[common])
    s.add_argument("action", choices=["start", "stop", "status", "serve"])
    s.add_argument("--host", default="127.0.0.1", help="loopback address to bind (127.0.0.1, localhost or ::1)")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--fixture", choices=["small", "large"],
                   help="serve a synthetic workspace with fake GitHub and launcher (never the real runs.db)")
    s = sp.add_parser("setup", parents=[common])
    s.add_argument("--user", dest="tier", action="store_const", const="user")
    s.add_argument("--repo", dest="tier", action="store_const", const="repo")
    s.add_argument("-y", "--yes", action="store_true", help="write without the final confirmation")
    s = sp.add_parser("onboard", parents=[common])
    s.add_argument("--planner", help="office | keep | harness/model@effort")
    s.add_argument("--executor", help="office | keep | harness/model@effort")
    s.add_argument("--reviewer", help="office | keep | harness/model@effort (plan and code review)")
    s.add_argument("--skip", action="store_true", help="keep every preference and mark onboarding complete")
    s.add_argument("--harness-preference", dest="harness_preference", metavar="office|keep|recommended",
                   help="answer the harness overlap question: office clears its weights, keep leaves them, "
                        "recommended derives them from --harness-budget")
    s.add_argument("--harness-budget", dest="harness_budget", action="append", metavar="PROVIDER:HARNESS=USD",
                   help="monthly USD a harness may spend on a provider in an overlap (repeat per pair; with recommended)")
    free_models = s.add_mutually_exclusive_group()
    free_models.add_argument("--enable-free-models", dest="enable_free_models", action="store_const", const=True,
                             help="explicitly allow catalog models marked free; default is off")
    free_models.add_argument("--disable-free-models", dest="enable_free_models", action="store_const", const=False,
                             help="disable free-model routes")
    s.set_defaults(enable_free_models=None)
    s = sp.add_parser("doctor", parents=[common])
    s.add_argument("--fix", action="store_true")
    s.add_argument("--probe-vision", action="store_true", help="run image-capability probes on visual routes (uses quota)")
    s.add_argument("--probe-route", metavar="HARNESS[@MAJOR]/MODEL@EFFORT",
                   help="run one exact-route conformance probe (uses quota; counts against --run's probe cap)")
    s.add_argument("--lock", action="store_true", help="report who holds the runs.db write lock and for how long (read-only)")
    s.add_argument("--threshold", type=float, default=60.0, metavar="SECONDS",
                   help="with --lock: exit 1 when a recorded holder has held the lock longer than this (default 60)")
    s = sp.add_parser("update", parents=[common])
    s.add_argument("--check", action="store_true", help="check the release on GitHub main and a source checkout's upstream without installing updates")
    s.add_argument("--no-pull", dest="pull", action="store_false",
                   help="source checkout: reinstall it as it is, without the clean-tree check and git pull")
    s = sp.add_parser("upgrade", parents=[common])
    s.add_argument("target", nargs="?", help="the run (default: this session's run)")
    s.add_argument("--to", metavar="X.Y", help="the release line (default: this runtime's)")
    s.add_argument("--apply", action="store_true", help="commit the upgrade (default is a dry run)")
    s = sp.add_parser("prune", parents=[common])
    s.add_argument("-f", "--force", action="store_true")
    s = sp.add_parser("cleanup", parents=[common])
    s.add_argument("--older", action="store_true", help="preview recorded leftover worktrees from older runs")
    choice = s.add_mutually_exclusive_group()
    choice.add_argument("--apply", action="store_true", help="opt in to cleanup of exactly one --run ID")
    choice.add_argument("--decline", action="store_true", help="retain worktrees and suppress future offers")
    s = sp.add_parser("worktree", parents=[common],
                      description="Check or remove any linked Git worktree, also one Office did not make.")
    actions = s.add_subparsers(dest="action", required=True)
    for action, what in (("check", "say what a removal would do; changes nothing"),
                         ("remove", "remove one worktree; without --apply the same answer as check")):
        w = actions.add_parser(action, parents=[common], help=what, description=what)
        w.add_argument("paths", nargs="+" if action == "check" else 1, metavar="path")
        w.add_argument("--idle-days", type=float, default=None, metavar="DAYS",
                       help="days without a change that unpushed work or an unfinished owner needs (default 7)")
        w.add_argument("--owner-finished", action="store_true", help="the worktree's owner is finished")
        w.add_argument("--stamped", action="append", metavar="GLOB",
                       help="files that tools rewrite (repeatable); named as such, and edits still keep the worktree")
        if action == "remove":
            w.add_argument("--apply", action="store_true", help="save what needs saving, check again, then remove")
    s = sp.add_parser("gc", parents=[common])
    s.add_argument("--dry-run", action="store_true", help="list what would be removed; change nothing")
    s.add_argument("--older-than", type=float, metavar="DAYS", help="only runs that ended at least DAYS ago")
    s.add_argument("--max-gb", type=float, metavar="GB",
                   help="size cap: past it, also remove the oldest finished runs' worktrees first")
    s.add_argument("--schedule", choices=("install", "remove", "status"),
                   help="manage the daily launchd sweep (office gc --older-than 2 --max-gb 50)")
    s = sp.add_parser("install", parents=[common])
    s.add_argument("--only", dest="only", action="append", help="limit to one harness")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--migrate-legacy-hooks", action="store_true")
    s.add_argument("--shell-guard", dest="shell_guard", action="store_true", default=None,
                   help="Claude: add a Bash hook that rewrites `sed -i` to `sed -i ''` on macOS")
    s.add_argument("--no-shell-guard", dest="shell_guard", action="store_false", help="remove that hook")
    s.add_argument("--item", dest="items", action="append",
                   help="apply only this integration item (session.start, prompt.submit, tool.pre, read-rules); repeatable")
    s.add_argument("--no-hooks", dest="hooks", action="store_false",
                   help="register the runtime only; write no harness config")
    s = sp.add_parser("uninstall", parents=[common])
    s.add_argument("--purge", action="store_true")
    # Authority and compatibility: discoverable, never in role briefs.
    s = sp.add_parser("approve", parents=[common])
    s.add_argument("target")
    s.add_argument("extra", nargs="*")
    s.add_argument("--quote")
    s.add_argument("--root-cause", help="with waive P<n>: why the user judged the defect wrong")
    s.add_argument("--by", help="approve visual: the reviewer route that wrote --report (harness/model[@effort])")
    s.add_argument("--report", help="approve visual: the review file to record as the visual gate result")
    s.add_argument("--as", dest="actor", choices=("user", "orchestrator"), default="user",
                   help="waive: who waives (orchestrator only with delegated landing authority; needs --reason)")
    s.add_argument("--reason", dest="waive_reason", help="waive: why the unmet gate is accepted (required)")
    # Convergence contract (#337): the operator's round-cap decision, finding
    # dispositions, and the orchestrator's degraded fallback review.
    s = sp.add_parser("decide", parents=[common])
    s.add_argument("scope", help="a lane (L-T1) or shared scope (S-T1+T3)")
    s.add_argument("choice", choices=("escalate", "continue", "waive", "stop", "review"))
    s.add_argument("--quote", help="the user's own words")
    s.add_argument("--reason", help="waive: why the unmet gate is accepted")
    s = sp.add_parser("waive", parents=[common])
    s.add_argument("scope", help="a lane (L-T1) or shared scope (S-T1+T3) that spent its round cap")
    s.add_argument("--reason", help="why the open findings are acceptable (substantive, durable)")
    s = sp.add_parser("disposition", parents=[common])
    s.add_argument("finding", help="<scope>:<code>[,<code>] (e.g. L-T1:F2 or plan:P1)")
    s.add_argument("how", choices=("fix", "fixed", "dismissed", "follow-up"))
    s.add_argument("note", nargs="*")
    s.add_argument("--quote", help="dismissed: the user's own words, which dismiss an open blocking lane finding")
    s = sp.add_parser("review", parents=[common])
    s.add_argument("target", help="a task (T1) or lane (L-T1[:convergence|visual]) to re-review, plan (the user's request "
                                  "for another plan review), or submit (a reviewer hands back its review: stdin or --file)")
    s.add_argument("--file", dest="review_file", help="submit: the review file (default: stdin)")
    s.add_argument("--report", help="<scope>:<kind>: your review, in the reviewer reply format")
    s.add_argument("--quote", help="plan: the user's own words asking for another plan review; with --as: the user's words for the reviewer pin (without them the pin is the orchestrator's)")
    s.add_argument("--rounds", type=int, help="plan: at most this many substantive rounds (default 3)")
    s.add_argument("--inspected", nargs="*", default=[], help="visual: every screenshot you inspected")
    s.add_argument("--as", dest="review_as", metavar="HARNESS/MODEL[@EFFORT]",
                   help="<task|lane|plan>: re-run only its review on this reviewer route (re-pins the reviewer)")
    s.add_argument("--cli", dest="review_cli", metavar="ARGV", help="with --as: start exactly this reviewer argv in herdr")
    s.add_argument("--external", dest="review_external", action="store_true",
                   help="with --as: you start the reviewer; Office reads its review file")
    s = sp.add_parser("revoke", parents=[common])
    s.add_argument("task", help="a task id, a dispatch id, `integration` (its reviews), or <scope>:convergence|visual (a lane review)")
    s.add_argument("--reason", default="orchestrator revoke")
    s = sp.add_parser("rerun", parents=[common])
    s.add_argument("task")
    s.add_argument("--resume", action="store_true", help="continue the ended session (native harness resume)")
    s.add_argument("--fresh", action="store_true", help="start a new session with the open findings in its brief")
    s.add_argument("--stash-wip", action="store_true", help="with --fresh: let Office stash and restore uncommitted WIP around dependency restack")
    s.add_argument("--ignore-deps", action="store_true", help="rerun a restack-only task although a direct dependency is not accepted yet")
    s.add_argument("--reroute", action="store_true",
                   help="with --fresh: route from current evidence instead of keeping the original route")
    s.add_argument("--as", dest="as_model", metavar="HARNESS/MODEL[@EFFORT]",
                   help="select this route as the orchestrator; --resume needs the same harness, model and effort")
    s.add_argument("--quote", help="with --as: record the user's verbatim authority for a user override")
    s.add_argument("--cli", metavar="ARGV", help="with --as: start exactly this agent argv in a herdr pane")
    s.add_argument("--external", action="store_true",
                   help="prepare the rerun and print how to start it; launch nothing")
    s.add_argument("--review-as", metavar="HARNESS/MODEL[@EFFORT]",
                   help="pin the code reviewer for this task (as dispatch --review-as)")
    s.add_argument("--review-cli", metavar="ARGV", help="with --review-as: start exactly this reviewer argv in herdr")
    s.add_argument("--review-external", action="store_true",
                   help="with --review-as: you start the reviewer; Office reads its review file")
    s = sp.add_parser("prompt", parents=[common])
    s.add_argument("target", nargs="?")
    s.add_argument("message", nargs="*")
    s = sp.add_parser("answer", parents=[common])
    s.add_argument("target", nargs="?")
    s.add_argument("message", nargs="*")
    s.add_argument("--keys", help="startup prompt: keys to press, e.g. esc or 'down enter' (#510)")
    s.add_argument("--choice", type=int, help="startup prompt: the option number to press (#510)")
    s.add_argument("--expect", help="startup prompt: the fingerprint `office status` printed; a stale one is refused")
    s = sp.add_parser("dismiss", parents=[common])
    s.add_argument("target", nargs="?")
    s.add_argument("--all", dest="dismiss_all", action="store_true")
    s = sp.add_parser("hook", add_help=False)
    s.add_argument("event")
    s.add_argument("--harness", dest="hook_harness", default="claude")
    s.add_argument("--office-managed", action="store_true")
    s = sp.add_parser("_job", add_help=False)
    s.add_argument("job_id")
    s.add_argument("--attempt", dest="job_attempt", default=None)
    s = sp.add_parser("_supervise", add_help=False)
    s.add_argument("dispatch_id")
    s = sp.add_parser("_wake_supervise", add_help=False)
    s.add_argument("run_id")
    sp.add_parser("_supervisor", add_help=False)
    return p


# ------------------------------------------------------------------ output

SELF_IMPROVE_STEPS = """\
Bug filing is issue-only and orchestrator-driven. Nothing runs in the background and Office records nothing.
1. Trigger: a `bug?:` line, or any Auto Office defect you notice (runtime, CLI, skills, routing, adapters, hooks).
2. Decide it is an Office defect. Skip target-application bugs, normal gate refusals and third-party outages.
3. Gather the evidence yourself, or hand it to a cheap read-only subagent (model: haiku). Keep raw evidence private.
4. Dedupe: gh issue list --repo Hikari9/auto-office --state all --search "<keywords>"; reuse a match.
5. Sanitize: expected vs actual behavior, impact, safe reproduction steps.
   Leave out person, repository, path, account, credential and customer identifiers.
6. File: gh issue create --repo Hikari9/auto-office. Issues only: never fix the bug, edit source, commit, open a PR or close an issue.
Landing and closeout never wait on this."""


def emit(res: Result, args, ok: bool = True) -> int:
    # `bug?:` hints ride in res.data["bug_hints"]: printed after the notices, a top-level `bug_hints` list in --json.
    hints = res.data.get("bug_hints")
    if getattr(args, "json", False):
        data = {k: v for k, v in res.data.items() if k != "bug_hints"}
        print(json.dumps({"ok": ok, "lines": res.lines, "notices": res.notices, "next": res.next, "data": data,
                          **({"bug_hints": hints} if hints is not None else {}),
                          **({"final": res.final} if res.final else {})},
                         indent=2, sort_keys=True, default=str))
        return res.exit_code
    out = list(res.lines)
    if getattr(args, "verbose", False):
        out += res.verbose
    out += res.notices
    out += hints or []
    if res.next:
        out.append(f"next: {res.next}")
    if res.final:
        out.append(res.final)
    if out:
        print("\n".join(out))
    return res.exit_code


def _prune_interactive(args) -> bool:
    return not getattr(args, "json", False) and sys.stdin.isatty() and sys.stdout.isatty()


def _with_prune_offer(res: Result, args) -> int:
    """After office update / office upgrade --apply: recommend pruning leftover
    worktrees (#1393). A TTY is asked after the result prints (default Yes);
    anything else gets the recommendation and the command, nothing removed."""
    from office import cleanup
    interactive = _prune_interactive(args)
    con = _con()
    try:
        if not interactive:
            lines = cleanup.prune_offer(con, interactive=False)
            res.lines.extend(lines)
            res.data["worktree_prune"] = lines
            return emit(res, args)
        code = emit(res, args)
        for line in cleanup.prune_offer(con, interactive=True):
            print(line)
        return code
    finally:
        con.close()


def emit_error(err: OfficeError, args, bug_hints: list[str] | None = None) -> int:
    """`bug_hints` is None when no hint was looked for (no run resolved), else the `bug?:` lines to show."""
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "error": {"category": err.category, "message": err.message, "scope": err.scope,
                                                 "preserved": err.preserved, "next": err.next_step, **err.data},
                          **({"bug_hints": bug_hints} if bug_hints is not None else {})},
                         indent=2, sort_keys=True, default=str))
        return err.exit_code
    lines = [f"blocked: {err.category}: {err.message}"]
    for cand in err.data.get("candidates") or []:
        lines.append(f"  {cand}")
    if err.scope:
        lines.append(f"scope: {err.scope}")
    if err.preserved:
        lines.append(f"preserved: {err.preserved}")
    lines += bug_hints or []
    if err.next_step:
        lines.append(f"next: {err.next_step}")
    if err.data.get("final"):
        lines.append(err.data["final"])
    print("\n".join(lines))
    return err.exit_code


# ------------------------------------------------------------------ dispatch

def _rebuilding_reason(argv: list[str]) -> str | None:
    """A bad OFFICE_VERSION_OVERRIDE is configuration: `hook` keeps its fast path instead of raising (#920)."""
    try:
        return version.rebuilding_reason()
    except RuntimeError:
        if argv[:1] == ["hook"]:
            return None
        raise


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Before the fast paths, so `hook` fails fast during a rebuild too (#920). The root-wake supervisor skips
    # the probe: it is a background process whose ticks already classify a failed import, and the probe would delay
    # its first wake.
    if argv[:1] not in (["_wake_supervise"], ["_supervisor"]) and (reason := _rebuilding_reason(argv)):
        print(version.rebuild_line(reason), file=sys.stderr)
        return version.REBUILD_EXIT_CODE
    if argv and argv[0] == "hook":
        from office import hooks
        return hooks.main(argv[1:])
    if os.environ.get("HC_TERMINAL_ID") and (os.environ.get("HERDR_PANE_ID") or os.environ.get("HERDR_ENV")):
        # An hc core started from a herdr pane passes that pane's identity to every terminal; without this an hc
        # orchestrator would launch, wake and prompt as if it sat in a herdr pane that no longer exists.
        from office import hc
        hc.drop_stale_herdr_env()
    from office.state import OfficeError, Refused
    parser = _parser()
    args, unknown = parser.parse_known_args(argv)
    # Before Python 3.13, argparse leaves the words after `--` unparsed instead of giving them to the trailing
    # `nargs="*"` text; these commands read that text from `unknown`, so only what precedes `--` is stray.
    stray = (unknown[:unknown.index("--")] if "--" in unknown and args.cmd in ("disposition", "prompt", "answer")
             else unknown)
    if stray and args.cmd not in ("amend",):
        run_like = [u for u in stray if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]+)*", u)]
        if args.cmd and len(run_like) == 1 and len(stray) == 1:
            # `office close <run>`: the run is a flag on every command, not a positional.
            parser.error(f"unrecognized arguments: {run_like[0]} (name the run with --run: "
                         f"office --run {run_like[0]} {args.cmd} ...)")
        parser.parse_args(argv)  # raises the usage error
    if args.cmd == "submit" and args.reason and not (args.request_scope or args.self_review_exempt or args.no_change):
        # The reason text belongs to --request-scope or --self-review-exempt; a stray argument is still a usage error.
        parser.error(f"unrecognized arguments: {' '.join(args.reason)}")
    if args.version:
        print(version.current())
        return 0
    if args.cmd is None or (args.help and args.cmd is None):
        from office import planfile
        print(PRIMARY.format(ver=version.current()).rstrip())
        return 0 if args.cmd is None and (args.help or not argv) else 2
    from office.storage import LockBusy, StorageError
    try:
        try:
            return _run(args, unknown)
        except StorageError as exc:
            raise Refused(exc.category, exc.message, preserved=exc.preserved, next_step=exc.next_step) from exc
    except OfficeError as err:
        if args.cmd == "close":  # every office close path ends with its report line
            from office import closeout
            err.data.setdefault("final", closeout.done(f"stopped early ({err.category}); nothing closed or cleaned up"))
        return emit_error(err, args, _refusal_hints(err, args, argv))
    except LockBusy as err:
        if args.cmd.startswith("_"):  # a background process: its log keeps the traceback
            raise
        # An earlier step of the command may be committed, so the repeat waits for a look at what is recorded.
        look = ("office list; if the run is not there, start it again" if args.cmd == "start" else
                "office inspect events (the last lines show what this command recorded); repeat the command only if "
                "its change is not among them")
        return emit_error(Refused("lock-busy", str(err), preserved="everything recorded before this step",
                                  next_step=look), args, [])
    except Exception as err:
        try:
            from office import bughint  # the traceback and exit code stay as they were; the hint precedes them on stderr
            print(bughint.line(bughint.internal_error_signal(err).text), file=sys.stderr)
        except ImportError:
            pass  # the install is being replaced under this process: show the original error, not this one (#830)
        raise
    except KeyboardInterrupt:
        return 130


def _refusal_hints(err, args, argv: list[str]) -> list[str] | None:
    """The `bug?:` line for a refusal of the command the run's `next:` names; None when no run was resolved."""
    run_id = getattr(args, "_run_id", None)
    if not run_id:
        return None
    from office import bughint, guide, state
    if err.category in bughint.ROUTINE_REFUSALS:
        return []
    try:
        con = _con()
        try:
            next_line = guide.next_action(con, state.get_run(con, run_id))
        finally:
            con.close()
    except Exception:  # a hint must never replace the refusal it rides on
        return None
    signal = bughint.refusal_signal(err.category, args.cmd, argv, next_line)
    return [bughint.line(signal.text)] if signal else []


def _quiet_run_id(args) -> str | None:
    """The run `office self-improve` reads, found without starting a process: --run, OFFICE_RUN_ID, else the one
    run in this checkout's `.office/active` index (the stat-only projection the hooks read)."""
    run_id = getattr(args, "run_arg", None) or os.environ.get("OFFICE_RUN_ID")
    if run_id:
        return run_id
    from office import hooks
    primary = hooks._primary_checkout(Path.cwd())
    active = hooks._active_runs(primary) if primary else []
    return active[0][0] if len(active) == 1 else None


def _self_improve(args) -> Result:
    """The workflow plus the run's current `bug?:` signals. Opens runs.db only when it exists and writes nothing."""
    from office import bughint, paths, state
    res = Result(lines=SELF_IMPROVE_STEPS.splitlines(),
                 next="file each qualifying defect by hand as a sanitized GitHub issue")
    run_id = _quiet_run_id(args)
    if not run_id or not paths.runs_db().exists():
        return res
    try:
        con = _con()
        try:
            run = state.find_run(con, run_id)
            if run is not None:
                res.data["bug_hints"] = bughint.lines(bughint.collect(con, run["id"]))
        finally:
            con.close()
    except Exception:  # a hint never fails the command it rides on
        pass
    return res


def _con():
    from office import db
    return db.connect()


def _target(con, args, require_run=True):
    from office import discovery, frontdoor
    run_arg = getattr(args, "run_arg", None) or (args.target if args.cmd == "resume" else None)
    target = discovery.resolve(con, run_arg=run_arg,
                               state_dir=args.state_dir, harness=args.harness, session=args.session)
    if target.run is not None:
        frontdoor.ensure_runtime(target.run)
        from office import state, upgrade
        if upgrade.auto_adopt(con, target.run):
            target.run = state.get_run(con, target.run["id"])
    if target.dispatch is not None:
        # An executor that lost its env: act as that dispatch (the lease still fences it).
        for key, value in (("OFFICE_RUN_ID", target.run["id"]), ("OFFICE_TASK_ID", target.dispatch["task_id"] or ""),
                           ("OFFICE_DISPATCH_ID", target.dispatch["id"]), ("OFFICE_ROLE", target.dispatch["role"])):
            os.environ.setdefault(key, value)
    return target


# Commands that never read runs.db, so they never sweep it either.
_NO_SWEEP = ("route", "config", "setup", "onboard", "update", "install", "uninstall", "web", "db")


def _run(args, unknown) -> int:
    cmd = args.cmd
    cwd = Path.cwd()
    if cmd == "self-improve":
        return emit(_self_improve(args), args)
    if cmd == "_job":
        from office import jobs
        return jobs.main_job(args.job_id, args.job_attempt)
    if cmd == "_supervise":
        from office import dispatch
        return dispatch.supervise(args.dispatch_id)
    if cmd == "_wake_supervise":
        from office import root_wake
        return root_wake.supervise(args.run_id)
    if cmd == "_supervisor":
        from office import supervisor
        return supervisor.serve()
    from office.state import OfficeError
    if cmd == "doctor" and getattr(args, "lock", False):
        # Read-only lock report: it must not reach the sweep below, which can write runs.db.
        if args.fix or args.probe_vision or args.probe_route:
            raise OfficeError("usage", "office doctor --lock only reports; it does not combine with --fix, --probe-vision or --probe-route", exit_code=2)
        from office import doctor
        res = doctor.lock(threshold=args.threshold)
        return emit(res, args, ok=res.exit_code == 0)
    if cmd == "worktree":
        # Before the sweep below: `check` writes nothing, not even to runs.db.
        import math
        from office import worktree_path
        days = worktree_path.IDLE_DAYS if args.idle_days is None else args.idle_days
        if not (math.isfinite(days) and days >= 0):
            raise OfficeError("usage", "--idle-days must be zero or more days", exit_code=2)
        res = worktree_path.command(args.action, args.paths, apply=getattr(args, "apply", False), idle_days=days,
                                    owner_finished=args.owner_finished, stamped=args.stamped)
        return emit(res, args, ok=res.exit_code == 0)
    if cmd == "db":
        from office.storage import hooks as storage_hooks
        return storage_hooks.db_command(args.db_args, as_json=args.json)
    if cmd not in _NO_SWEEP:
        # Expire probe reservations whose owner died (the outbox dead-claim pattern). Never fails a command.
        from office import route_probe
        route_probe.sweep()
    if cmd == "start":
        from office import lifecycle, planfile, runtime_default
        from office.state import Refused
        if not args.goal and not args.from_run:
            raise OfficeError("usage", "office start needs a goal", next_step='office start "<goal>"', exit_code=2)
        runtime_default.require_new_run_runtime()
        deploy = {k: v for k in ("preview", "prod", "verify") if (v := getattr(args, f"deploy_{k}"))}
        for label, command in deploy.items():
            if problem := planfile.deploy_command_problem(label, command):
                raise Refused("unsafe-deploy-command", problem, preserved="no run was started",
                              next_step="start with a read-only or Office-owned deploy command")
        res = lifecycle.start(args.goal, cwd=cwd, gear=args.gear, playbook=args.playbook, blast_radius=args.blast_radius,
                              size_class=args.size_class, irreversible=args.irreversible, volume=args.volume,
                              interview=args.interview, adversarial=args.adversarial, sets=args.set,
                              harness=args.harness, session=args.session, base=args.base, planner=args.planner,
                              issue=args.issue, no_prs=args.no_prs, end_state=args.end_state,
                              benchmark_refresh=args.benchmark_refresh, from_run=args.from_run,
                              plan_review_rounds=args.plan_review_rounds, review_rounds=args.review_rounds,
                              card=args.card, no_card=args.no_card, fastlane=args.fastlane,
                              new_work=args.new_work, orchestrator=args.orchestrator, quote=args.quote,
                              deploy=deploy)
        return emit(res, args)
    if cmd == "list":
        from office import lifecycle
        con = _con()
        try:
            return emit(lifecycle.list_runs(con, all_runs=args.all, cwd=cwd), args)
        finally:
            con.close()
    if cmd == "upgrade":
        # Resolved without the front door: the run is on another line by design.
        from office import discovery, upgrade
        con = _con()
        try:
            target = discovery.resolve(con, run_arg=args.target or args.run_arg, state_dir=args.state_dir,
                                       harness=args.harness, session=args.session)
            from office import config as cfg
            cfg.require_supported_gear(target.run.get("gear"))
            result = upgrade.upgrade(con, target.run, to=args.to, apply=args.apply)
            return _with_prune_offer(result, args) if args.apply else emit(result, args)
        finally:
            con.close()
    if cmd == "prune":
        from office import prune
        con = _con()
        try:
            only = prune.select_run(con, args.run_arg) if args.run_arg else None
            return emit(prune.force(con, only) if args.force else prune.dry_run(con, only), args)
        finally:
            con.close()
    if cmd == "cleanup":
        from office import cleanup
        if (args.apply or args.decline) and not args.run_arg:
            raise OfficeError("cleanup-run-required", "--apply and --decline require a specific --run ID", exit_code=2)
        con = _con()
        try:
            return emit(cleanup.command(con, run_id=args.run_arg, apply=args.apply, decline=args.decline), args)
        finally:
            con.close()
    if cmd == "gc":
        from office import cleanup
        import math
        if args.schedule:
            if args.dry_run or args.older_than is not None or args.max_gb is not None:
                raise OfficeError("usage", "--schedule takes no other gc flags", exit_code=2)
            from office import gc_schedule
            return emit(gc_schedule.command(args.schedule), args)
        if args.max_gb is not None and not (math.isfinite(args.max_gb) and args.max_gb > 0):
            raise OfficeError("usage", "--max-gb must be a positive number", exit_code=2)
        if args.older_than is not None and not (math.isfinite(args.older_than) and args.older_than >= 0):
            raise OfficeError("usage", "--older-than must be zero or more days", exit_code=2)
        con = _con()
        try:
            return emit(cleanup.gc_command(con, dry_run=args.dry_run, older_than=args.older_than,
                                           max_gb=args.max_gb), args)
        finally:
            con.close()
    if cmd == "route":
        from office import routecmd
        if args.action == "policy":
            if args.ident or args.wildcard:
                raise OfficeError("usage", "route policy accepts --role, --effective and --size only", exit_code=2)
            return emit(routecmd.policy(role=args.role, effective=args.effective, size=args.size), args)
        if args.action == "override":
            return emit(routecmd.override(route=args.ident, role=args.role, run=getattr(args, "run_arg", None),
                                          reason=args.reason, ttl=args.ttl, revoke=args.revoke,
                                          list_receipts=args.list_receipts, rico_quote=args.rico_quote,
                                          quoted_at=args.quoted_at), args)
        if args.action == "migrate":
            return emit(routecmd.migrate(apply=args.apply, rollback=args.rollback), args)
        if args.action == "cooldown":
            return emit(routecmd.cooldown(args.ident, args.target, all_=args.cooldown_all, quote=args.quote), args)
        if args.effective:
            raise OfficeError("usage", "--effective applies to route policy inspection only", exit_code=2)
        return emit(routecmd.change(args.action, role=args.role, route=args.ident, wildcard=args.wildcard,
                                    sizes=[v.strip().upper() for v in args.size.split(",")] if args.size is not None else None), args)
    if cmd == "config" and (args.apply_routing or args.apply_quota or args.apply_verification):
        from office import configcmd
        flags = {"--apply-routing": (args.apply_routing, configcmd.apply_run_routing),
                 "--apply-quota": (args.apply_quota, configcmd.apply_run_quota),
                 "--apply-verification": (args.apply_verification, configcmd.apply_run_verification)}
        chosen = [f for f, (on, _) in flags.items() if on]
        if args.key or args.value or args.unset or args.list_ or args.edit or args.path or len(chosen) > 1:
            raise OfficeError("usage", f"{' / '.join(chosen)} re-pins a run; it takes only --run and --quote", exit_code=2)
        apply = flags[chosen[0]][1]
        con = _con()
        try:
            return emit(apply(con, getattr(args, "run_arg", None), args.quote), args)
        finally:
            con.close()
    if cmd == "config" and getattr(args, "run_arg", None) and args.key:
        from office import configcmd
        if args.unset or args.tier:
            raise OfficeError("usage", "a run's pinned config is read-only: office config --run <id> <key> reads it; "
                              "--apply-routing, --apply-quota or --apply-verification re-pins from the config files", exit_code=2)
        con = _con()
        try:
            if args.value is not None:
                if args.list_ or args.edit or args.path or args.force or args.origin or args.all_:
                    raise OfficeError("usage", "office config --run <id> <key> <value> takes only --quote", exit_code=2)
                return emit(configcmd.run_set(con, args.run_arg, args.key, args.value, args.quote), args)
            return emit(configcmd.run_get(con, args.run_arg, args.key, args.origin, cwd), args)
        finally:
            con.close()
    if cmd == "config":
        from office import configcmd
        return emit(configcmd.config(key=args.key, value=args.value, tier=args.tier, unset=args.unset, list_=args.list_,
                                     all_=args.all_, edit=args.edit, path=args.path, origin=args.origin,
                                     force=args.force, cwd=cwd), args)
    if cmd == "harness":
        from office import harnesscmd
        if args.action == "scaffold":
            return emit(harnesscmd._with_affected(harnesscmd.scaffold(args.ident, args.binary, force=args.force,
                                            override_seed=args.override_seed)), args)
        if args.action == "validate":
            return emit(harnesscmd.validate(args.ident, file=args.file), args)
        if args.action == "smoke":
            return emit(harnesscmd.smoke(args.ident, args.model, effort=args.effort, timeout=args.timeout,
                                         allow_unsafe_flags=args.allow_unsafe_flags), args)
        if args.action == "sync":
            return emit(harnesscmd.manifest_sync(), args)
        if args.action == "manifest":
            return emit(harnesscmd.manifest_list(), args)
        con = _con()
        try:
            return emit(harnesscmd.harness_list(con), args)
        finally:
            con.close()
    if cmd == "model":
        from office import harnesscmd
        if args.action == "add":
            return emit(harnesscmd._with_affected(harnesscmd.model_add(args.ident, args.effort, model_id=args.model_id, roles=args.role)), args)
        if args.action == "disable":
            return emit(harnesscmd._with_affected(harnesscmd.model_disable(args.ident, reason=args.reason)), args)
        if args.action == "enable":
            return emit(harnesscmd._with_affected(harnesscmd.model_enable(args.ident)), args)
        if args.action == "verify":
            return emit(harnesscmd._with_affected(harnesscmd.model_verify(args.ident, args.evidence)), args)
        if args.action in ("ceiling", "unceil"):
            return emit(harnesscmd._with_affected(harnesscmd.model_ceiling(
                args.ident, through=args.through if args.action == "ceiling" else None)), args)
        if args.action == "registry":
            return emit(harnesscmd.model_registry(), args)
        if args.action == "policy":
            return emit(harnesscmd.model_policy(), args)
        return emit(harnesscmd.model_list(args.ident or getattr(args, "harness", None)), args)
    if cmd == "queue":
        from office import queuecmd
        con = _con()
        try:
            return emit(queuecmd.run_command(con, args), args)
        finally:
            con.close()
    if cmd == "web":
        from office.web import server
        out = server.main(args)
        return out if isinstance(out, int) else emit(out, args)
    if cmd == "setup":
        from office import configcmd
        return emit(configcmd.setup(tier=args.tier or "user", yes=args.yes, cwd=cwd), args)
    if cmd == "onboard":
        from office import onboarding
        answers = {"planner": args.planner, "executor": args.executor, "reviewer": args.reviewer}
        if (args.skip or any(answers.values()) or args.enable_free_models is not None
                or args.harness_preference is not None or args.harness_budget):
            return emit(onboarding.apply(answers, skip=args.skip, enable_free_models=args.enable_free_models,
                                         harness_answer=args.harness_preference, harness_budgets=args.harness_budget,
                                         cwd=cwd), args)
        return emit(onboarding.status(harness=args.harness, cwd=cwd), args)
    if cmd == "doctor":
        from office import doctor
        run = None
        named = getattr(args, "run_arg", None) or os.environ.get("OFFICE_RUN_ID")
        if args.probe_route and named:
            # Only an explicitly named run is bound, so a casual doctor call never spends a run's probe cap.
            from office import state
            con = _con()
            try:
                run = state.find_run(con, named)
            finally:
                con.close()
            if run is None or not run.get("office_version"):
                raise OfficeError("no-such-run", f"--probe-route: {named!r} is not a 3.1+ Office run", next_step="office list")
        return emit(doctor.doctor(fix=args.fix, probe_vision=args.probe_vision, probe_route=args.probe_route, run=run), args)
    if cmd == "update":
        from office import self_update
        if args.check:
            return emit(self_update.check(), args)
        return _with_prune_offer(self_update.update(pull=args.pull), args)
    if cmd == "install":
        from office import install
        return emit(install.install(only=args.only, dry_run=args.dry_run, migrate_legacy=args.migrate_legacy_hooks,
                                    shell_guard=args.shell_guard, items=args.items, hooks=args.hooks), args)
    if cmd == "uninstall":
        from office import install
        return emit(install.uninstall(purge=args.purge), args)
    if cmd == "land" and args.batch:
        from office import batch_landing
        if any((args.land_mode, args.detect, args.rebase, args.redeploy, args.mark_deployed, args.quote)):
            raise OfficeError("batch-flags", "--batch cannot be combined with run landing/deploy flags", exit_code=2)
        return emit(batch_landing.land_batch(args.batch, cwd=cwd,
                                             dry_run=args.dry_run, retry_full=args.retry_full), args)
    if cmd == "land" and (args.dry_run or args.retry_full):
        raise OfficeError("batch-flags", "--dry-run and --retry-full require --batch", exit_code=2)
    if cmd == "land" and args.detect:
        from office import land, paths
        ident = paths.repo_identity(cwd)
        return emit(land.detect_deploy(ident[0] if ident else Path(cwd or ".")), args)
    if cmd == "submit" and args.help:
        from office import briefs
        print(SUBMIT_HELP.format(fmt=briefs.PLAN_FORMAT))
        return 0
    if cmd == "raise" and args.help:
        print(RAISE_HELP.rstrip())
        return 0
    con = _con()
    try:
        target = _target(con, args)
        run = target.run
        from office import config as cfg
        if not (cmd == "inspect" or (cmd == "close" and args.abandon)):
            cfg.require_supported_gear(run.get("gear"))
        args._run_id = run["id"]
        from office import root_wake, state
        before_seq = con.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE run_id=?", (run["id"],)).fetchone()[0]
        res = _dispatch_command(con, run, args, unknown, cwd, target)
        if res.exit_code == 0 and cmd not in ("status", "wait", "context", "resume", "inspect", "preflight"):
            root_wake.record_root_activity(con, state.get_run(con, run["id"]), before=before_seq, command=cmd)
        if target.note:
            res.notices.append(target.note)
        if cmd not in ("status", "resume", "preflight", "context"):
            from office import guide, state
            guide.piggyback(con, state.get_run(con, run["id"]), res)
        from office import board_card
        board_card.sweep(con, state.get_run(con, run["id"]))  # the run's board card, if it has one
        return emit(res, args)
    finally:
        con.close()


def _dispatch_command(con, run, args, unknown, cwd, target) -> Result:
    cmd = args.cmd
    if cmd == "resume":
        from office import lifecycle, root_wake, state
        def wake(con, current):
            if args.wake_off:
                return root_wake.attach(con, current, off=True)
            if os.environ.get("OFFICE_DISPATCH_ID"):
                return None
            return root_wake.arm_on_resume(con, current, explicit=args.auto_wake)
        return lifecycle.resume(con, target, harness=args.harness, session=args.session, cwd=cwd, wake=wake)
    if cmd == "status":
        from office import guide, jobs, lifecycle, state
        if not state.is_terminal(run):
            from office import dispatch
            dispatch.reap_orphans(con, run)
            lifecycle.settle(con, run)
            jobs.kick(con, run["id"])
        from office import root_wake
        if not os.environ.get("OFFICE_DISPATCH_ID"):
            root_wake.ensure(state.get_run(con, run["id"]))
        return guide.add_bug_hints(con, run, guide.status(con, run, verbose=args.verbose, probe_panes=True))
    if cmd == "wait":
        from office import guide, lifecycle, root_wake, state
        lifecycle.settle_repository(con, run)
        run = state.get_run(con, run["id"])
        if not os.environ.get("OFFICE_DISPATCH_ID"):
            root_wake.ensure(state.get_run(con, run["id"]))
        with guide.waiting(run["id"]):
            return guide.wait(con, run, timeout=args.timeout, poll=args.poll)
    if cmd == "dispatch":
        from office import dispatch
        return dispatch.dispatch(con, run, args.tasks, parallel=args.parallel, route=args.route,
                                 as_model=args.as_model, quote=args.quote, cli=args.cli, external=args.external,
                                 review_as=args.review_as, review_cli=args.review_cli,
                                 review_external=args.review_external, reroute=args.reroute)
    if cmd == "preflight":
        from office import preflight
        return preflight.preflight(con, run, cwd)
    if cmd == "raise":
        from office import raising
        return raising.raise_issue(con, run, cwd=cwd, kind=args.kind, text=" ".join(args.text or []), files=args.path)
    if cmd == "submit":
        from office import submit
        return submit.submit(con, run, cwd=cwd, plan_path=args.plan, redirect=_redirect(args),
                             request_scope=args.request_scope, exempt=args.self_review_exempt,
                             no_change=args.no_change, reason=" ".join(args.reason or []).strip())
    if cmd == "amend" and args.scope == "options":
        from office import run_options
        unsupported = [*(args.delta or []), *[u for u in unknown if u != "--"]]
        if (args.contract or args.requirements or args.no_review or args.reason or args.route_as or args.restart
                or args.drop_criterion or args.add_criterion or args.drop_non_goal or args.add_non_goal
                or args.deploy_preview or args.deploy_prod or args.deploy_verify or args.add_accept or args.drop_accept or args.add_check or args.drop_check or args.set_fields
                or args.redirect or args.root_cause or args.requirement or args.reviewer):
            unsupported.append("contract/requirements/route/task flag")
        mode = True if args.prs else False if args.no_prs else None
        return run_options.amend(con, run, enable_prs=mode, quote=args.quote, confirm=args.confirm,
                                 extra=unsupported)
    if cmd == "amend" and (args.prs or args.no_prs or args.confirm):
        from office.state import Usage
        raise Usage("option-scope-required", "--prs, --no-prs and --confirm require office amend options",
                    next_step="office amend options --prs|--no-prs --quote '<user approval>' --confirm")
    if cmd == "amend" and args.scope == "route":
        from office import routechange
        from office.state import Refused
        # An empty string is a given value (`--reason ""`), so only the unset defaults are skipped.
        given = [flag for name, flag in _ROUTE_AMEND_ONLY_FLAGS.items() if getattr(args, name) not in (None, False, [])]
        if given:
            raise Refused("route-with-amendment-flags", f"{' '.join(given)} amend the plan, not a route; nothing was recorded",
                          scope=args.delta[0] if args.delta else None, preserved="plan, contracts, and route unchanged",
                          next_step=routechange.USAGE)
        rest = [*(args.delta or []), *[u for u in unknown if u != "--"]]
        return routechange.change_route(con, run, rest[0] if len(rest) == 1 else None, args.route_as, args.quote,
                                        restart=args.restart, cwd=cwd, auto=args.route_auto)
    if cmd == "amend" and getattr(args, "route_auto", False):
        from office.state import Refused
        raise Refused("auto-without-route", "--auto applies to office amend route only; nothing was recorded",
                      next_step='office amend route <task> --auto --quote "<user\'s words>"')
    if cmd == "amend":
        from office import amend
        delta = " ".join([*(args.delta or []), *[u for u in unknown if u != "--"]]).strip()
        if deploy_lines := [f"deploy_{k}: {v}" for k in ("preview", "prod", "verify")
                            if (v := getattr(args, f"deploy_{k}"))]:
            if not (args.requirements or args.scope == "requirements"):
                from office.state import Usage
                raise Usage("deploy-is-requirements", "a deploy command changes only with a requirements amendment",
                            next_step='office amend requirements --quote "<user\'s words>" --deploy-verify <cmd>|none')
            delta = "\n".join(filter(None, [delta, *deploy_lines]))
        edits = {"add_accept": args.add_accept, "drop_accept": args.drop_accept, "add_checks": args.add_check,
                 "drop_checks": args.drop_check,
                 "set_fields": dict(f.split("=", 1) if "=" in f else (f, "") for f in args.set_fields)}
        if any(edits.values()) and not delta:
            delta = amend.edits_delta(args.scope, edits)
        return amend.amend(con, run, args.scope, delta, contract=args.contract, requirements=args.requirements,
                           quote=args.quote, cwd=cwd, redirect=_redirect(args),
                           drop_criteria=args.drop_criterion, add_criteria=args.add_criterion,
                           drop_non_goals=args.drop_non_goal, add_non_goals=args.add_non_goal,
                           no_review=args.no_review, reason=args.reason, edits=edits, route_as=args.route_as,
                           restart=args.restart, orchestrator=args.orchestrator,
                           fresh=args.fresh)
    if cmd == "ack":
        from office import amend
        return amend.ack(con, run, args.amendment)
    if cmd == "land" and args.rebase:
        from office import land
        return land.rebase(con, run)
    if cmd == "land":
        from office import land
        return land.land(con, run, mode=args.land_mode, quote=args.quote, redeploy=args.redeploy,
                         mark_deployed=args.mark_deployed)
    if cmd == "close":
        from office import lifecycle
        if args.abandon:
            return lifecycle.abandon(con, run, args.abandon)
        if args.landed_externally:
            return lifecycle.close_landed_externally(con, run, args.landed_externally, args.quote)
        return lifecycle.close(con, run, handoff=args.handoff)
    if cmd == "benchmarks":
        from office import benchmarks
        if args.action == "brief":
            return benchmarks.brief(con, run)
        if not args.file:
            raise OfficeError("usage", "name the delta file", next_step=benchmarks.SUBMIT_FORM, exit_code=2)
        return benchmarks.submit(con, run, args.file)
    if cmd == "card":
        from office import board_card
        return board_card.command(con, run, args.action, args.target, create_card=args.create)
    if cmd == "context":
        from office import context_snapshot, root_wake
        res = context_snapshot.context(con, run, since=args.since)
        root_wake.observe(con, run)
        return res
    if cmd == "economics":
        from office import economics
        return economics.ingest(con, run, file=args.file, harness=args.usage_harness,
                                session=args.usage_session, role=args.usage_role)
    if cmd == "inspect":
        from office import gates, inspect_cmd
        res = inspect_cmd.inspect(con, run, args.what, args.ident)
        if (args.what or "").lower() == "route":  # plan and lane reviews that left their route (a task's own changes are listed already)
            notices = gates.review_route_lines(con, run["id"], skip_task=(args.ident or "").upper() or None)
            res.lines += notices
            if isinstance(res.data, dict):
                res.data["review_route_changes"] = notices
        return res
    if cmd == "approve":
        from office import authority
        return authority.approve(con, run, args.target, args.quote, args.extra, root_cause=args.root_cause,
                                 by=args.by, report=args.report, actor=args.actor, reason=args.waive_reason)
    if cmd == "decide":
        from office import convergence
        return convergence.decide(con, run, args.scope, args.choice, quote=args.quote, reason=args.reason)
    if cmd == "waive":
        from office import convergence
        return convergence.cap_waive(con, run, args.scope, reason=args.reason)
    if cmd == "disposition":
        from office import convergence
        note = " ".join([*(args.note or []), *[u for u in unknown if u != "--"]]).strip()
        return convergence.disposition(con, run, args.finding, args.how, note, quote=args.quote)
    if cmd == "review" and args.target.lower() == "submit":
        from office import review_submit
        text = (Path(args.review_file).expanduser().read_text(encoding="utf-8", errors="replace")
                if args.review_file else sys.stdin.read())
        return review_submit.submit(con, text)
    if cmd == "review" and args.target.lower() == "plan":
        from office import gates, plans
        from office.state import Usage
        if (args.review_cli or args.review_external) and not args.review_as:
            raise Usage("invalid-override", "--cli/--external need --as <harness>/<model>[@effort]")
        return plans.request_review(con, run, args.quote, args.rounds,
                                    pin=gates.review_pin(args.review_as, args.review_cli, args.review_external,
                                                   quote=args.quote))
    if cmd == "review":
        from office import convergence, gates
        from office.state import Usage
        if not args.report:  # no report: re-run only the review on another reviewer route
            return gates.review_only(con, run, args.target, review_as=args.review_as, review_cli=args.review_cli,
                                     review_external=args.review_external, quote=args.quote)
        if args.review_as or args.review_cli or args.review_external:
            raise Usage("invalid-override", "--as/--cli/--external name a reviewer route; --report is your own review",
                        next_step="office review <task|lane> --as <route>   or   office review <task|lane> --report <file>")
        if not re.match(r"[LS]-", args.target, re.I):
            return gates.orchestrator_task_review(con, run, args.target.upper(), Path(args.report).expanduser())
        return convergence.fallback_review(con, run, args.target, Path(args.report).expanduser(),
                                           inspected=args.inspected)
    if cmd == "revoke":
        if re.fullmatch(r"[LS]-[\w+.-]+:\w+", args.task):  # a lane gate: <scope>:<convergence|visual>
            from office import convergence
            return convergence.revoke_lane_gate(con, run, args.task, args.reason)
        from office import dispatch
        return dispatch.revoke(con, run, args.task, args.reason)
    if cmd == "rerun":
        from office import rerun
        return rerun.rerun(con, run, args.task.upper(), resume=args.resume, fresh=args.fresh, stash_wip=args.stash_wip, ignore_deps=args.ignore_deps,
                           reroute=args.reroute,
                           as_model=args.as_model, quote=args.quote, cli=args.cli, external=args.external, review_as=args.review_as,
                           review_cli=args.review_cli, review_external=args.review_external)
    if cmd == "executor-context":
        from office import executor_context
        return executor_context.decide(con, run, args.task.upper(), args.action, args.tokens)
    if cmd == "dismiss":
        from office import rerun
        return rerun.dismiss(con, run, args.target, all_=args.dismiss_all)
    if cmd == "prompt":
        from office import prompting
        text = " ".join([*(args.message or []), *[u for u in unknown if u != "--"]]).strip()
        return prompting.prompt(con, run, args.target, text)
    if cmd == "answer":
        from office import questions
        text = " ".join([*(args.message or []), *[u for u in unknown if u != "--"]]).strip()
        return questions.answer(con, run, args.target, text, keys=args.keys, choice=args.choice, expect=args.expect)
    from office.state import OfficeError
    raise OfficeError("usage", f"unknown command {cmd}", exit_code=2)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
