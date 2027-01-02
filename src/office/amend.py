"""Amendments: versioned deltas, durable delivery, and applied acknowledgement.

Delivered and applied are different states. The runtime delivers a combined
delta on the worker's next `office` command (and nudges a live Herdr worker).
Only `office ack <id>` records that the worker applied it at a safe boundary.
A newer amendment supersedes an older unapplied one.
"""
from __future__ import annotations

import contextlib
import os
import re
import uuid
from pathlib import Path

from office import (
    db, jobs, lane_repair, paths, planfile, planner_eligibility, planpath, plans, portable, queuecmd, routing, state,
    storage_rules,
)
from office.result import Result
from office.state import Refused, Usage
from office.util import dumps, loads, now_iso, sha256_bytes

# Words that signal an authority-envelope change (external, irreversible, or
# destructive action). An "ordinary" amendment carrying one is refused. A term that
# is one part of a hyphen/underscore compound identifier (`send-keys`, `send_keys`,
# `release-notes`) names a thing, not the action, so it does not count; `--prod` and
# `force-push` still do.
# A `send` addressed only to the orchestrator is a report, not an external action:
#   `send <it | the report/result/status/summary/reply/review> [back] to the orchestrator/Office`, or
#   an all-caps compound protocol word (`send READY-FOR-LIVE`, optionally `to the orchestrator`).
# Nothing after it is interpreted: the rest of the text, to the end of the string (across lines),
# with whitespace normalized and surrounding punctuation trimmed, must be empty or exactly one of
# _REPORT_ENDINGS. Anything else is an external send; a false refusal only routes the amendment
# to review, which is safe.
_REPORT_OBJECT = re.compile(r"(?:it|(?:the|a|an|your)\s+(?:report|result|status|summary|reply|review))(?:\s+back)?\s+",
                            re.I)
_TO_ORCHESTRATOR = re.compile(r"to\s+(?:the\s+)?(?:orchestrator|office)(?![\w@-]|\.\w)", re.I)
_PROTOCOL_WORD = re.compile(r"(?-i:[A-Z][A-Z0-9]*(?:[-_][A-Z0-9]+)+)\b")
_REPORT_ENDINGS = {"and stop", "then stop", "and wait", "then run tests", "and run tests", "when done", "(done)",
                   "for review"}


def _ending_ok(rest: str) -> bool:
    text = " ".join(rest.split()).lower().rstrip(".!?;:,").lstrip(",;: ").strip()
    return text == "" or text in _REPORT_ENDINGS


def _send_is_report(after: str) -> bool:
    """`after` is the text following `send `: whether this send only reports to the orchestrator."""
    m = _REPORT_OBJECT.match(after)
    if m:
        r = _TO_ORCHESTRATOR.match(after, m.end())
        return bool(r) and _ending_ok(after[r.end():])
    m = _PROTOCOL_WORD.match(after)
    if m:
        rest = after[m.end():]
        r = _TO_ORCHESTRATOR.match(rest.lstrip())
        if r:
            rest = rest.lstrip()[r.end():]
        return _ending_ok(rest)
    return False


_OTHER_TERMS = re.compile(
    r"\b(?<!\w-)(?:deploy|publish|release|notify users|delete|drop table|truncate|"
    r"force.?push|merge (?:to|into) main|migrat(?:e|ion) (?:prod|production)|payment|charge|"
    r"rotate (?:key|secret)|credentials?)\b(?!-\w)", re.I)
# Emailing people is an authority action; naming an email field, address or error key is not (#543).
_EMAIL_OUTBOUND = re.compile(
    r"\b(?:(?:bulk|mass)[ -]e-?mails?|e-?mail (?:blast|campaign)s?|"
    r"e-?mail(?:s|ed|ing)? (?:out\b|to (?:the |all |every |our |each )?(?:users?|customers?|members?|people|team|everyone|"
    r"subscribers?|recipients?|list|attendees?|donors?|staff)\b)|"
    r"e-?mail(?:s|ed|ing)? (?:the |all |every |our |each )?(?:users?|customers?|members?|people|team|everyone|subscribers?|"
    r"recipients?|attendees?|donors?|staff|list)\b)", re.I)
_PROD_FLAG = re.compile(r"(?<![\w-])--prod\b", re.I)
_SEND_WORD = re.compile(r"\b(?<!\w-)send\b(?!-\w)", re.I)


class _AuthorityTerms:
    """`AUTHORITY_TERMS.search(text)`: the first authority-envelope term, or None. A `send` that
    only reports to the orchestrator (see above) does not count."""

    def search(self, text: str):
        found = _OTHER_TERMS.search(text)
        for extra in (_PROD_FLAG.search(text), _EMAIL_OUTBOUND.search(text)):
            if extra and (found is None or extra.start() < found.start()):
                found = extra
        for m in _SEND_WORD.finditer(text):
            after = text[m.end():].lstrip(" \t")
            if not _send_is_report(after) and (found is None or m.start() < found.start()):
                return m
        return found


AUTHORITY_TERMS = _AuthorityTerms()


def amend(con, run: dict, scope: str, delta: str, *, contract: bool = False, requirements: bool = False,
          quote: str | None = None, cwd: Path | None = None, redirect: dict | None = None,
          drop_criteria: list[str] | None = None, add_criteria: list[str] | None = None,
          drop_non_goals: list[str] | None = None, add_non_goals: list[str] | None = None,
          no_review: bool = False, reason: str | None = None, edits: dict | None = None,
          route_as: str | None = None, restart: bool = False, orchestrator: str | None = None,
          fresh: bool = False) -> Result:
    """`edits` ({add_accept, drop_accept, add_checks, drop_checks, set_fields}) change the named tasks' structured
    contract in the plan itself (`planfile.edit_task`), so the amendment is enforced, not only delivered as prose.
    `redirect` ({defect, root_cause, requirement, reviewer}) marks a contract
    amendment as the user's redirect of a plan defect (see office.redirect).
    `drop_criteria`/`add_criteria` edit the frozen done criteria (requirements only). A requirements
    amendment that only adds criteria is not delivered to live tasks; naming tasks as the scope
    (`office amend T1,T2 --requirements ...`) forces delivery to those.
    `no_review` (with a `reason`) is the orchestrator's veto of plan review for an ordinary amendment. It
    matters only while a plan-review cycle is open: once it closes, no amendment is reviewed (#418).
    `route_as` and `restart` are refused here: a route changes only through `office amend route` (#896).
    `orchestrator` (harness/model@effort) declares the orchestrator of a run that started without one, so a contract
    revision is checked for planner eligibility like intake did (#1438).
    `fresh` makes the dedicated planner that plans a contract amendment start a new session instead of resuming
    the last ended planner's (#1459)."""
    if os.environ.get("OFFICE_DISPATCH_ID"):
        raise Refused("worker-cannot-amend", "workers do not amend the plan; report the problem in your submission",
                      next_step="office submit")
    if route_as is not None or restart:
        from office import routechange
        flag = f"--as {route_as!r}" if route_as is not None else "--restart"
        raise Refused("route-not-amendment", f"{flag} belongs to a route change, and no contract or ordinary amendment "
                      "makes one; nothing was recorded", scope=scope,
                      preserved="plan, contracts, and route unchanged", next_step=routechange.USAGE)
    if not delta or not delta.strip():
        raise Usage("missing-delta", "an amendment needs a delta", next_step='office amend <scope> -- "<delta>"')
    if fresh and (not contract or requirements or run.get("planner_mode") == "inline"):
        raise Usage("fresh-needs-dedicated-planner", "--fresh starts a new dedicated planner session for a contract "
                    "amendment; this amendment queues no dedicated planner",
                    next_step='drop --fresh, or office amend <scope> --contract --fresh -- "<delta>" on a dedicated-planner run')
    if state.is_terminal(run):
        raise Refused("run-terminal", f"run is {run['phase']}")
    if redirect is not None:
        from office import redirect as redirect_mod
        if not contract or requirements or scope == "requirements":
            raise Usage("redirect-needs-contract", "a defect redirect is a contract amendment",
                        next_step=redirect_mod.AMEND_FORM)
        redirect = redirect_mod.validate(con, run, dict(redirect, quote=quote))
    if (drop_criteria or add_criteria) and not (requirements or scope == "requirements"):
        raise Usage("criteria-are-requirements", "done criteria change only with a requirements amendment",
                    next_step=CRITERIA_FORM)
    if (drop_non_goals or add_non_goals) and not (requirements or scope == "requirements"):
        raise Usage("non-goals-are-requirements", "non-goals change only with a requirements amendment",
                    next_step=CRITERIA_FORM)
    if reason and not no_review:
        raise Usage("reason-needs-no-review", "--reason records why plan review is vetoed; it goes with --no-review",
                    next_step=NO_REVIEW_FORM)
    if no_review:
        if not reason or not reason.strip():
            raise Usage("no-review-needs-reason", "--no-review needs a reason the run's record keeps", next_step=NO_REVIEW_FORM)
        if contract or requirements or scope == "requirements":
            raise Refused("no-review-ordinary-only", "--no-review vetoes review of an ordinary amendment only; a contract "
                          "or requirements revision follows the plan-review cycle (reviewed while it is open, never "
                          "after it closes)", scope=scope, preserved="plan unchanged",
                          next_step="rerun without --no-review (office amend --help)")
    if (requirements or scope == "requirements") and any((edits or {}).values()):
        raise Usage("edits-are-not-requirements", "structured contract edits are not a requirements change; "
                    "amend the task contract and the requirements separately", next_step=EDIT_FORM)
    if requirements or scope == "requirements":
        to = [] if scope == "requirements" else _scope_ids(con, run, scope)
        return _requirements_change(con, run, delta, quote, drop_criteria or [], add_criteria or [], to,
                                    drop_non_goals=drop_non_goals or [], add_non_goals=add_non_goals or [])
    handed_over = None
    if contract:
        # #1438: intake's planner eligibility holds for every revision, not only the first plan.
        with db.transaction(con, run["id"]):
            run = state.get_run(con, run["id"])
            if orchestrator and run.get("planner_mode") == "dedicated":
                try:
                    run = planner_eligibility.declare(con, run, orchestrator)
                except ValueError as exc:
                    raise Usage("bad-orchestrator", str(exc), next_step=f"office amend ... --orchestrator {planner_eligibility.EXPECTED_FORM}")
            run, handed_over = planner_eligibility.adopt_inline(con, run)
    plan_path = _orchestrator_plan_path(con, run, cwd)
    if handed_over and not any((edits or {}).values()):
        pending = _inline_handoff(con, run, scope, delta, plan_path, handed_over)
        if pending is not None:
            return pending
    with _draft_lock(plan_path if any((edits or {}).values()) else None):
        result = _amend_plan(con, run, scope, delta, contract, redirect, plan_path, no_review, reason, edits, fresh=fresh)
    record = (run.get("gates") or {}).get("planner_eligibility")
    if contract and run.get("planner_mode") == "dedicated" and record is not None and not record.get("declared"):
        result.notices.append(planner_eligibility.UNDECLARED_REVISION_NOTICE)
    return result


def _inline_handoff(con, run: dict, scope: str, delta: str, plan_path: Path | None, why: str) -> Result | None:
    """The first revision of a run just handed to its orchestrator has no edit to record yet: name the PLAN.md to edit
    instead of dispatching a planner. None when the draft already carries an edit."""
    current = state.current_plan(con, run["id"]) or {}
    if plan_path is not None and sha256_bytes(planfile.strip_generated(plan_path.read_text(encoding="utf-8")).encode()
                                              ) != current.get("content_hash"):
        return None
    where = planpath.display(run)
    return Result(lines=[f"plan revisions now go to the orchestrator inline, no planner dispatched: {why}",
                         f"requested contract change: {delta.strip()}"],
                  next=f'edit {where} (seeded from plan p{current.get("version")}) so it carries the change, then office '
                       f'amend {scope} --contract -- "{delta.strip()[:80]}"')


@contextlib.contextmanager
def _draft_lock(plan_path: Path | None):
    """Serialize amendments that rewrite the plan draft, so a second one reads the first one's edit
    instead of overwriting it with a stale copy."""
    if plan_path is None:
        yield
        return
    with open(plan_path.parent / ".amend.lock", "w") as fh:
        portable.lock_exclusive(fh)
        try:
            yield
        finally:
            portable.unlock(fh)


def _amend_plan(con, run, scope, delta, contract, redirect, plan_path, no_review, reason, edits, *,
                fresh: bool = False) -> Result:
    scope_ids = _scope_ids(con, run, scope)
    plan_text = planfile.strip_generated(plan_path.read_text(encoding="utf-8")) if plan_path else None
    edits = {k: v for k, v in (edits or {}).items() if v}
    original = plan_path.read_text(encoding="utf-8") if plan_path and edits else None
    if edits:
        if not scope_ids:
            raise Usage("edit-needs-task", "structured contract edits name the task they change", next_step=EDIT_FORM)
        if contract and run.get("planner_mode") != "inline":
            # The planner owns the plan text: it receives the requested edits and submits the revised contract.
            delta = f"{delta.strip()}\nrequested contract edits: {_edits_summary(scope_ids, edits)}"
            edits = {}
        else:
            current = state.current_plan(con, run["id"])
            if current is None:
                raise Refused("no-plan", "there is no plan to amend", next_step="office submit the plan first")
            plan_text = _apply_edits(plan_text if plan_text is not None else current["body"], scope_ids, edits)
            if plan_path:
                plan_path.write_text(plan_text, encoding="utf-8")
    try:
        if contract:
            return _contract(con, run, scope, scope_ids, delta, plan_text, redirect, plan_path, fresh=fresh)
        return _ordinary(con, run, scope, scope_ids, delta, plan_text, plan_path, veto_reason=reason.strip() if no_review else None)
    except BaseException:
        if original is not None:
            plan_path.write_text(original, encoding="utf-8")  # a refused amendment leaves the draft as it was
        raise


EDIT_FORM = ('office amend <task> [--add-accept "<criterion>"] [--add-check "<command>"] [--drop-check "<command>"] '
             '[--set depends|scope|interfaces=<value>] -- "<why>"')


def edits_delta(scope: str, edits: dict) -> str:
    """The delta for an amendment that is only structured edits (the rationale is then the edit itself)."""
    return "contract edit " + _edits_summary([scope], {k: v for k, v in edits.items() if v})


def _edits_summary(scope_ids: list[str], edits: dict) -> str:
    parts = [f"{k.replace('_', ' ')} {v}" if k != "set_fields" else "; ".join(f"set {a}={b}" for a, b in v.items())
             for k, v in edits.items()]
    return f"{','.join(scope_ids)}: " + "; ".join(parts)


def _apply_edits(text: str, scope_ids: list[str], edits: dict) -> str:
    try:
        for tid in scope_ids:
            text = planfile.edit_task(text, tid, **edits)
    except ValueError as exc:
        raise Usage("bad-contract-edit", str(exc), next_step=EDIT_FORM) from exc
    return text


def _scope_ids(con, run: dict, scope: str) -> list[str]:
    if scope in ("plan", "all", "run"):
        return []
    ids = [s.strip() for s in re.split(r"[,\s]+", scope) if s.strip()]
    known = {t["id"] for t in state.tasks(con, run["id"])}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise Usage("unknown-task", f"unknown task(s) {', '.join(unknown)}", next_step="scope is plan, or task ids like T2,T3")
    for repair in lane_repair.repairs(con, run):  # its contract is its members' (#1719)
        if repair["id"] in ids:
            first, scope = lane_repair.amend_step(con, run, repair)  # without --contract its members only block
            raise Refused("lane-repair-amend", f"{lane_repair.label(con, run, repair)}; its contract follows its members",
                          scope=repair["id"], preserved="plan and contracts unchanged",
                          next_step=f'{first}office amend {scope} --contract -- "<delta>"')
    return ids


def _orchestrator_plan_path(con, run: dict, cwd: Path | None) -> Path | None:
    ident = paths.repo_identity(cwd)
    if ident is None:
        return None
    root = planpath.orchestrator_root(run, ident)
    if root is None:
        return None
    planpath.relocate_legacy(con, root)
    draft = planpath.draft(root, run)
    return draft if draft.is_file() else None


DEPLOY_LINE = re.compile(r"^\s*deploy_(preview|prod|verify)\s*:\s*(\S.*?)\s*$")


def deploy_edits(delta: str) -> dict[str, str | None]:
    """The deploy commands a requirements delta sets: one `deploy_<preview|prod|verify>: <command>` per line (#758).
    The command `none` clears that label (#711), as `office amend requirements --deploy-verify none` does."""
    found = [(label, None if command.lower() == "none" else command)
             for label, command in (m.groups() for m in map(DEPLOY_LINE.match, delta.splitlines()) if m)]
    labels = [label for label, _ in found]
    repeated = sorted({f"deploy_{label}" for label in labels if labels.count(label) > 1})
    if repeated:
        raise Usage("ambiguous-deploy-amendment", f"{', '.join(repeated)} set more than once in one amendment",
                    next_step="state each deploy_<preview|prod|verify> command once")
    return dict(found)


def _requirements_change(con, run: dict, delta: str, quote: str | None, drop: list[str], add: list[str],
                         to: list[str], *, drop_non_goals: list[str] = (), add_non_goals: list[str] = ()) -> Result:
    if not quote or not quote.strip():
        raise Refused("user-quote-required", "only the user can change requirements; record their words",
                      next_step='office amend requirements --quote "<user\'s exact words>" -- "<change>"')
    deploy = deploy_edits(delta)
    for label, command in deploy.items():
        if command and (problem := planfile.deploy_command_problem(label, command)):
            raise Refused("unsafe-deploy-command", problem, scope="requirements",
                          preserved="the stored requirements are unchanged",
                          next_step="state a read-only or Office-owned deploy command, then amend again")
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        version, targets = record_requirements(con, state.get_run(con, run["id"]), delta, quote, drop=drop, add=add,
                                               to=to, with_targets=True,
                                               drop_non_goals=drop_non_goals, add_non_goals=add_non_goals,
                                               deploy=deploy)
        delivery = _delivery_text(targets, _waiting_on_rerun(con, run, targets), _waiting_on_pause(con, run, targets))
        state.emit(con, run, "requirements.changed",
                   f"REQUIREMENTS r{version}: {delta.strip()[:100]}; {delivery}; authorization required")
    jobs.kick(con, run["id"])
    return Result(lines=[f"requirements r{version} recorded | {delivery} | authorization for r{version} required"],
                  next='ask the user (native question tool) for authorization, then office approve plan --quote "<user\'s words>"')


def record_requirements(con, run: dict, delta: str, quote: str, *, drop: list[str] = (), add: list[str] = (),
                        to: list[str] = (), with_targets: bool = False,
                        drop_non_goals: list[str] = (), add_non_goals: list[str] = (),
                        deploy: dict[str, str | None] | None = None):
    """Record requirements r(n+1) from the user's words and deliver it to live
    workers. Caller holds the tx. Returns the new version (with `with_targets`, also the tasks
    it was delivered to). `drop` names frozen done criteria the user removed (each must match
    one); `add` appends new ones. A change that only adds criteria concerns no task already
    running its contract, so it is recorded but delivered only to the live tasks in `to`."""
    cur = state.current_requirements(con, run["id"])
    frozen = dict(cur["frozen"])
    criteria = list(frozen.get("done_criteria") or [])
    for text in drop:
        criteria.remove(_match_criterion(criteria, text))
    added = [a.strip() for a in add if a.strip() and a.strip() not in criteria]
    criteria += added
    frozen["done_criteria"] = criteria
    non_goals = list(frozen.get("non_goals") or [])
    for text in drop_non_goals:
        non_goals.remove(_match_criterion(non_goals, text, kind="non-goal"))
    non_goals += [a.strip() for a in add_non_goals if a.strip() and a.strip() not in non_goals]
    frozen["non_goals"] = non_goals
    if deploy:
        # A `None` command clears the label; `user_deploy` keeps the label so a later plan cannot restore it (#711).
        frozen["deploy"] = {k: v for k, v in {**(frozen.get("deploy") or {}), **deploy}.items() if v is not None}
        frozen["user_deploy"] = sorted({*(frozen.get("user_deploy") or []), *deploy})
    frozen.setdefault("user_changes", []).append(delta.strip())
    version = cur["version"] + 1
    con.execute("INSERT INTO requirements(run_id, version, frozen_json, source, quote, created_at) VALUES(?,?,?,?,?,?)",
                (run["id"], version, dumps(frozen), "user", quote.strip(), now_iso()))
    state.update_run(con, run["id"], requirements_version=version)
    amendment_id = _record(con, run, "requirements", [], delta, run["plan_version"], run["plan_version"])
    tasks = state.tasks(con, run["id"])
    live = [t["id"] for t in tasks if t["status"] not in ("accepted", "cancelled", "planned")]
    unstarted = [t["id"] for t in tasks if t["status"] == "planned" and not t.get("current_dispatch_id")]  # #1792
    if added and not (drop or drop_non_goals or add_non_goals or deploy):
        live, unstarted = [t for t in live if t in to], [t for t in unstarted if t in to]
    targets = _deliver(con, state.get_run(con, run["id"]), amendment_id, live + unstarted,
                       f"requirements r{version}: {delta.strip()}", run["plan_version"])
    return (version, targets) if with_targets else version


CRITERIA_FORM = ('office amend requirements --quote "<user\'s words>" [--drop-criterion "<criterion>"]... '
                 '[--add-criterion "<criterion>"]... [--drop-non-goal "<non-goal>"]... '
                 '[--add-non-goal "<non-goal>"]... -- "<change>"')


def _match_criterion(criteria: list[str], text: str, *, kind: str = "criterion") -> str:
    """The one frozen done criterion `text` names: an exact match, else the only one containing it."""
    want = " ".join(text.split()).lower()
    exact = [c for c in criteria if " ".join(str(c).split()).lower() == want]
    hits = exact or [c for c in criteria if want and want in " ".join(str(c).split()).lower()]
    if len(hits) == 1:
        return hits[0]
    listing = "; ".join(str(c)[:80] for c in criteria) or "none"
    raise Refused(f"ambiguous-{kind}" if hits else f"unknown-{kind}",
                  f"{text!r} names {len(hits)} frozen {'done criteria' if kind == 'criterion' else 'non-goals'} "
                  f"(current: {listing})", scope="requirements",
                  preserved="requirements unchanged", next_step=CRITERIA_FORM)


NO_REVIEW_FORM = 'office amend <scope> --no-review --reason "<why review adds nothing>" -- "<delta>"'


def _ordinary(con, run: dict, scope: str, scope_ids: list[str], delta: str, plan_text: str | None,
             plan_path: Path | None = None, veto_reason: str | None = None) -> Result:
    current = state.current_plan(con, run["id"])
    if current is None:
        raise Refused("no-plan", "there is no plan to amend", next_step="office submit the plan first")
    new_text, parsed = _next_plan_text(current, plan_text, scope_ids, delta)
    from office import greenfield
    problems = greenfield.plan_problems(run, parsed.tasks)
    if problems:
        raise Refused("plan-invalid", "greenfield plan has problems: " + "; ".join(problems[:5]),
                      scope=scope, preserved="current plan and phase contract are unchanged")
    unsized = greenfield.sizing_problems(run, parsed.tasks, current.get("tasks"))
    if unsized:
        raise Refused("plan-invalid", "plan has problems: " + "; ".join(unsized), scope=scope,
                      preserved="current plan is unchanged", next_step="add task_size and task_size_rationale, then retry the amendment")
    # Only what the amendment adds can widen authority: an edited plan is judged
    # by its new lines (removing a line that names a deploy adds no action), a
    # delta-only amendment by its delta, which becomes plan text.
    old_lines = set(current["body"].splitlines())
    added = "\n".join(line for line in new_text.splitlines() if line not in old_lines)
    authority = AUTHORITY_TERMS.search(added)
    if authority:
        raise Refused("contract-level-change", f"this delta names authority action {authority.group(0)!r} "
                      "(external, irreversible, or destructive); it is not an ordinary amendment", scope=scope,
                      next_step=f'office amend {scope} --contract -- "<request>" (and user authorization for the new action)')
    changes = _diff(con, run, parsed.tasks)
    contract_hits = changes["contract"] + [f"{t} (new, overlapping scope)" for t in changes["overlap_new"]]
    if parsed.requirements.get("named_actions") and parsed.requirements["named_actions"] != (current["requirements"] or {}).get("named_actions"):
        contract_hits.append("named actions")
    if contract_hits:
        raise Refused("contract-level-change", f"ordinary amendments cannot change scope ownership, interfaces, or "
                      f"authority ({', '.join(contract_hits)})", scope=scope, preserved="plan unchanged",
                      next_step=f'office amend {scope} --contract -- "<request>"')
    res = Result()
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        _refuse_live_detach(con, run, parsed)
        version = run["plan_version"] + 1
        amendment_id = _record(con, run, "ordinary", scope_ids, delta, run["plan_version"], version)
        con.execute("INSERT INTO plans(run_id, version, kind, body, tasks_json, requirements_json, created_by, created_at, "
                    "content_hash, parent_version, amendment_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (run["id"], version, "ordinary", new_text, dumps(parsed.tasks), dumps(parsed.requirements),
                     "orchestrator", now_iso(), sha256_bytes(new_text.encode()), run["plan_version"], amendment_id))
        before = _snapshot(con, run)
        visual_only = _visual_only_changes(con, run, parsed.tasks)
        sync = plans.sync_tasks(con, run, parsed.tasks, version, rerun_checks=True, capture_only=True)
        _audit(con, run, amendment_id, before, version, delta)
        # A checks-only change to an accepted task reruns its checks instead of reopening it; a capture-only
        # visual change reruns its lane's visual capture (#728).
        rerun = sync["checks_only"] + sync["capture_only"]
        # Added tasks are the only affected ones when the plan merely grows: a running task's contract is untouched.
        affected = sorted((set(scope_ids) | set(sync["acceptance"]) | set(sync["contract"]) | set(sync["added"])) - set(rerun))
        if not scope_ids and not affected and not rerun:
            affected = [t["id"] for t in state.tasks(con, run["id"]) if t["status"] not in ("accepted", "cancelled")]
        for tid in scope_ids:
            if tid not in sync["acceptance"] and tid not in rerun:
                state.update_task(con, run["id"], tid, contract_version=version, acceptance_version=version)
        state.update_run(con, run["id"], plan_version=version)
        run = state.get_run(con, run["id"])
        plans.apply_run_checks(con, run, parsed.run_checks)
        run = state.get_run(con, run["id"])
        rechecked = [tid for tid in sync["checks_only"] if plans.rerun_accepted_checks(con, run, tid, amendment_id)]
        for rid in list(sync["repair_checks"]):  # what is left is told to its live worker below
            if plans.rerun_repair_checks(con, run, rid, amendment_id):
                del sync["repair_checks"][rid]
                rechecked += [rid] if state.get_task(con, run["id"], rid)["checks"] else []
        from office import convergence
        convergence.rebase_code_review(con, run, visual_only)
        convergence.reattribute_gaps(con, run, set(scope_ids) | set(sync["contract"]) | set(sync["acceptance"]))
        recaptured = _recapture(con, run, sync["capture_only"], amendment_id)
        delivered = _deliver(con, run, amendment_id, affected, delta.strip(), version, added=sync["added"])
        unstarted = _in_brief(con, run, amendment_id)
        _tell_repairs(con, run, amendment_id, sync, delta.strip(), version)
        rereview = None
        from office import contract
        if veto_reason:
            # The orchestrator's veto: p+1 queues no plan review. A gate already queued or running for an earlier
            # version is left to finish.
            state.emit(con, run, "plan.review_skipped", f"plan p{version}: review vetoed by the orchestrator: {veto_reason}",
                       payload={"plan_version": version, "reason": veto_reason})
        elif contract.is_convergence(run):
            rereview = plans.review_after_revision(con, run, version)
            rereview = rereview if "queued" in rereview else None
        elif plans.review_required(run) and not plans.plan_review_ended(con, run):
            # A round already in flight reviews this revision too: its first PASS ends the review (Q14, S3).
            rereview = None if plans.review_in_flight(con, run) else plans.queue_plan_review(con, run, version)
        if contract.is_convergence(run):
            convergence.reconsider_lanes(con, state.get_run(con, run["id"]))  # #1554: a re-laned accepted set
        state.emit(con, run, "plan.amended", f"plan p{version} ({amendment_id}, ordinary)"
                   + (f" | affected {', '.join(affected)}" if affected else ""), audience="runtime")
    jobs.kick(con, run["id"])
    parts = [f"plan p{version}", amendment_id]
    if rereview:
        parts.append("rereview queued")
    if affected:
        parts.append(f"affected {','.join(affected)}")
    if rechecked:
        parts.append(f"checks rerun on {','.join(rechecked)}")
    waiting = _waiting_on_rerun(con, run, delivered)
    paused = _waiting_on_pause(con, run, delivered)
    ready = [t for t in delivered if t not in waiting and t not in paused]
    if ready:
        parts.append(f"delivering to {','.join(ready)}")
    if waiting:
        parts.append(f"{','.join(waiting)} waits for office rerun (lease revoked)")
    if paused:
        parts.append(f"{','.join(paused)} {_PAUSED_WAIT}")
    if unstarted:
        parts.append(f"{','.join(unstarted)} not started: its first brief carries this text")
    res.add(" | ".join(parts))
    for line in recaptured:
        res.add(line)
    old_tasks = {t["id"]: t for t in current.get("tasks") or []}
    for task in parsed.tasks:
        prior = old_tasks.get(task["id"]) or {}
        for criterion in prior.get("accept") or []:
            if criterion not in (task.get("accept") or []):
                res.add(f"dropped {task['id']} acceptance criterion: {criterion}")
    plans.show_diagram(con, state.get_run(con, run["id"]), version, parsed.tasks, plan_path, res)
    from office import guide
    res.next = guide.next_action(con, state.get_run(con, run["id"]))
    return res


def _contract(con, run: dict, scope: str, scope_ids: list[str], delta: str, plan_text: str | None,
              redirect: dict | None = None, plan_path: Path | None = None, *, fresh: bool = False) -> Result:
    """Contract amendments belong to the planner. In a run whose orchestrator is
    the planner (inline mode), its edited PLAN.md is the contract amendment."""
    if run.get("planner_mode") == "inline":
        if plan_text is None:
            raise Usage("no-plan-file", f"edit {planpath.rel(run)} with the contract change first",
                        next_step=f'edit {planpath.rel(run)}, then office amend {scope} --contract -- "<summary>"')
        return _apply_contract_text(con, run, scope_ids, delta, plan_text, author="orchestrator-as-planner",
                                    redirect=redirect, plan_path=plan_path)
    from office import dispatch
    from office import redirect as redirect_mod
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        amendment_id = _record(con, run, "contract", scope_ids, delta, run["plan_version"], None)
        request = f"{amendment_id}: {delta.strip()}"
        if redirect:
            redirect_lines = redirect_mod.record(con, run, redirect)
            run = state.get_run(con, run["id"])
            request += "\n" + redirect_mod.planner_note(redirect)
        graph = {t["id"]: t["depends"] for t in state.tasks(con, run["id"])}
        targets = set(scope_ids)
        for tid in scope_ids:
            targets |= planfile.dependants(graph, tid)
        if not scope_ids:
            targets = {t["id"] for t in state.tasks(con, run["id"])}
        paused = []
        for t in state.tasks(con, run["id"]):
            if t["id"] in targets and t["status"] not in ("accepted", "cancelled", "planned", "paused"):
                state.update_task(con, run["id"], t["id"], status="paused", pause_reason=f"contract amendment {amendment_id}")
                paused.append(t["id"])
        planner = dispatch.create_planner_task(con, run, contract_request=request, fresh=fresh)
        state.emit(con, run, "plan.contract_requested", f"contract amendment {amendment_id} requested; planner {planner} "
                   f"retained or queued", audience="runtime")
    jobs.kick(con, run["id"])
    return Result(lines=[f"contract amendment {amendment_id} | planner {planner} retained or queued"
                         + (f" | paused {','.join(paused)}" if paused else "")] + (redirect_lines if redirect else []),
                  next="no action; the revised plan returns here (unaffected work continues)")


def _apply_contract_text(con, run, scope_ids, delta, text, author, redirect: dict | None = None,
                         plan_path: Path | None = None) -> Result:
    parsed = planfile.parse(text)
    planfile.grandfather_entries(parsed, (state.current_plan(con, run["id"]) or {}).get("tasks"))
    from office import greenfield
    parsed.errors.extend(greenfield.plan_problems(run, parsed.tasks))
    parsed.errors.extend(greenfield.sizing_problems(run, parsed.tasks, (state.current_plan(con, run["id"]) or {}).get("tasks")))
    if parsed.errors:
        raise Refused("plan-invalid", "plan has problems: " + "; ".join(parsed.errors[:5]),
                      next_step=f"fix {planpath.rel(run)}, then retry the amendment")
    # A contract amendment must never silently accept a Requirements-level deploy
    # change while continuing to execute the older, frozen command at land (#567).
    # Deploy changes are user-owned requirements changes, not task contracts.
    current_plan = state.current_plan(con, run["id"]) or {}
    previous_deploy = (current_plan.get("requirements") or {}).get("deploy") or {}
    proposed_deploy = parsed.requirements.get("deploy") or {}
    # A user-quoted deploy amendment (#758) lives in the stored requirements, not the older plan text: a plan whose
    # deploy lines match what is stored is no change.
    # A label the user cleared (#711) is in `user_deploy` but no longer in `deploy`: the older plan text no longer sets it.
    frozen = state.current_requirements(con, run["id"])["frozen"]
    cleared = set(frozen.get("user_deploy") or []) - set(frozen.get("deploy") or {})
    stored_deploy = {k: v for k, v in {**previous_deploy, **(frozen.get("deploy") or {})}.items() if k not in cleared}
    if proposed_deploy != stored_deploy:
        raise Refused("requirements-change", "deploy command changed in the Requirements section; a plan contract "
                      "amendment cannot apply it. No task or reviewer route was changed", scope="requirements",
                      preserved="the authorized deploy command and plan are unchanged",
                      next_step='office amend requirements --quote "<user words>" -- "<deploy change>"')
    _require_contract_edit(con, run, scope_ids, delta, text, parsed)
    with db.transaction(con, run["id"], rules=storage_rules.DISPATCHING):
        run = state.get_run(con, run["id"])
        _refuse_live_detach(con, run, parsed)
        redirect_lines = []
        if redirect:
            from office import redirect as redirect_mod
            redirect_lines = redirect_mod.record(con, run, redirect)
            run = state.get_run(con, run["id"])
        version = run["plan_version"] + 1
        amendment_id = _record(con, run, "contract", scope_ids, delta, run["plan_version"], version)
        # Contract requests a dedicated planner never took (the run was handed to its orchestrator, #1438) land here.
        con.execute("UPDATE amendments SET to_plan_version=? WHERE run_id=? AND class='contract' "
                    "AND to_plan_version IS NULL", (version, run["id"]))
        con.execute("INSERT INTO plans(run_id, version, kind, body, tasks_json, requirements_json, created_by, created_at, "
                    "content_hash, parent_version, amendment_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (run["id"], version, "contract", text, dumps(parsed.tasks), dumps(parsed.requirements), author,
                     now_iso(), sha256_bytes(text.encode()), run["plan_version"], amendment_id))
        before = _snapshot(con, run)
        prior_graph = {t["id"]: t["depends"] for t in state.tasks(con, run["id"])}
        visual_only = _visual_only_changes(con, run, parsed.tasks)
        sync = plans.sync_tasks(con, run, parsed.tasks, version, capture_only=True)
        _audit(con, run, amendment_id, before, version, delta)
        _sync_leases(con, run, sync["contract"])
        state.update_run(con, run["id"], plan_version=version)
        run = state.get_run(con, run["id"])
        plans.apply_run_checks(con, run, parsed.run_checks)
        run = state.get_run(con, run["id"])
        affected = (set(scope_ids) | set(sync["contract"]) | set(sync["acceptance"])) - set(sync["capture_only"])
        ripple = _ripple(con, run, prior_graph, sync, version)
        affected -= set(ripple)
        from office import convergence
        convergence.rebase_code_review(con, run, visual_only)
        convergence.reattribute_gaps(con, run, set(scope_ids) | set(sync["contract"]) | set(sync["acceptance"]))
        recaptured = _recapture(con, run, sync["capture_only"], amendment_id)
        affected = sorted(affected)
        _deliver(con, run, amendment_id, affected, delta.strip(), version,
                 hold=_amended_holds(con, run, affected), added=sync["added"])
        unstarted = _in_brief(con, run, amendment_id)
        owners = sorted(sync["contract"])
        _deliver(con, run, amendment_id, ripple, f"{delta.strip()} {_ripple_note(owners)}", version,
                 hold=ripple, owners=owners)
        _tell_repairs(con, run, amendment_id, sync, delta.strip(), version)
        flagged = _envelope_changes(con, run, parsed)
        from office import contract
        if contract.is_convergence(run):
            plans.review_after_revision(con, run, version)
        elif plans.review_required(run):
            plans.queue_plan_review(con, run, version, escalated=plans.plan_review_ended(con, run))
        _resume_amendment_pauses(con, run)
        if contract.is_convergence(run):
            # #1554: re-laning accepted tasks accepts nothing, so only this queues the new lane's composition.
            convergence.reconsider_lanes(con, state.get_run(con, run["id"]))
            if sync["cancelled"]:  # #1767: the lanes left may all be approved already: nothing else queues their landing
                convergence.progress(con, state.get_run(con, run["id"]))
        state.emit(con, run, "plan.amended", f"plan p{version} ({amendment_id}, contract)", audience="runtime")
    jobs.kick(con, run["id"])
    lines = [f"plan p{version} | {amendment_id} contract | affected {','.join(affected) or 'none'}"
             + (f" | {','.join(unstarted)} not started: its first brief carries this text" if unstarted else ""), *recaptured,
             *redirect_lines]
    if flagged:
        lines.append(f"new authority entries need user authorization: {', '.join(flagged)}")
    res = Result(lines=lines, next=('ask the user (native question tool) for authorization, then office approve ' + flagged[0] + ' --quote "<words>"')
                 if flagged else "exceptions only; office status")
    plans.show_diagram(con, state.get_run(con, run["id"]), version, parsed.tasks, plan_path, res)
    return res


def _recapture(con, run: dict, task_ids: list[str], amendment_id: str) -> list[str]:
    """A capture-only visual amendment (#728): the accepted task is not reopened; its lane recaptures. Caller holds tx."""
    from office import contract, convergence
    lines = []
    for tid in task_ids:
        state.emit(con, run, "task.capture_amended", f"{tid} visual capture contract changed by {amendment_id}; "
                   "the task stays accepted", task_id=tid, audience="runtime")
        if contract.is_convergence(run):
            lines += convergence.recapture_visual(con, run, tid, amendment_id)
        else:
            lines.append(f"{tid} visual capture contract updated by {amendment_id}; its next visual capture uses it")
    return lines


def _visual_only_changes(con, run: dict, planned: list[dict]) -> list[str]:
    """Live tasks whose plan entry differs from the record in the `visual:` block alone (#1183): the convergence
    code review judged nothing that changed. A greenfield run also versions phase changes, so none qualifies."""
    from office import greenfield
    if greenfield.enabled(run):
        return []
    out = []
    for p in planned:
        cur = state.get_task(con, run["id"], p["id"])
        if cur and cur["status"] != "cancelled" and cur["visual"] != p["visual"] \
                and not _task_changed({**cur, "visual": p["visual"]}, p):
            out.append(p["id"])
    return out


def _task_changed(cur: dict, planned: dict | None) -> bool:
    """Whether the plan's entry for a task differs from the task's recorded
    contract and acceptance (the fields plans.sync_tasks versions)."""
    if planned is None:
        return cur["status"] != "cancelled"  # removed from the plan
    return (cur["scope"] != planned["scope"] or (cur["interfaces"] or []) != planned["interfaces"]
            or cur["accept"] != planned["accept"] or cur["checks"] != (planned["checks"] or [])
            or cur["visual"] != planned["visual"] or cur["depends"] != planned["depends"]
            or cur["title"] != planned["title"])


def _refuse_live_detach(con, run: dict, parsed, *, planner: bool = False) -> dict[str, str]:
    """An amendment never detaches a running executor (#1310): a task it removes would keep a session whose work is
    refused, and one it adds back would show as ready while dispatch refuses worker-live. Runs inside the transaction that
    changes the tasks, so no dispatch can start between the check and the change. A submitted plan (`planner`) may remove a
    task, but may not add one back either. Returns the removed tasks with their live session, read before plan sync
    revokes the lease, for contract_from_planner to report."""
    from office import gates
    planned, running = {p["id"] for p in parsed.tasks}, {}
    for t in state.tasks(con, run["id"]):
        removed = t["id"] not in planned and t["status"] not in ("accepted", "cancelled")  # an accepted one has its work in
        readded = t["id"] in planned and t["status"] == "cancelled"
        if t["role"] == "planner" or lane_repair.is_repair(t) or not (removed or readded):
            continue
        if live := gates.live_task_session(con, run["id"], t["id"]):
            if planner and removed:  # a planner cannot end an executor, so its revision lands and says so
                running[t["id"]] = live
                continue
            raise Refused("worker-live", f"{t['id']} still has a live executor ({live}), and this {'plan' if planner else 'amendment'} "
                          + ("removes the task" if removed else "adds the removed task back"), scope=t["id"],
                          preserved="plan unchanged; the executor keeps working",
                          next_step=f"let {t['id']} finish, or office revoke {t['id']} (its worktree is kept), then "
                                    + ("submit the plan again" if planner else "amend again"))
    return running


def _require_contract_edit(con, run: dict, scope_ids: list[str], delta: str, text: str, parsed) -> None:
    """An inline contract amendment is the edited PLAN.md. Without the edit it
    would bump the plan version while the named task keeps its old contract, so
    a relaunched executor works to the old scope; refuse instead."""
    scope = ",".join(scope_ids) or "plan"
    nxt = (f"edit {planpath.rel(run)} so {'the ' + scope + ' task entry' if scope_ids else 'the plan'} states the "
           f'contract change, then office amend {scope} --contract -- "{delta.strip()[:80]}"')
    current = state.current_plan(con, run["id"])
    if current and sha256_bytes(text.encode()) == current["content_hash"]:
        raise Refused("plan-not-edited", f"{planpath.rel(run)} is identical to the current plan "
                      f"p{current['version']}; a contract amendment records the edited plan, not the request text",
                      scope=scope, preserved="plan and task contracts unchanged", next_step=nxt)
    if not scope_ids:
        return
    planned = {p["id"]: p for p in parsed.tasks}
    unchanged = [tid for tid in scope_ids if not _task_changed(state.get_task(con, run["id"], tid), planned.get(tid))]
    if unchanged:
        changed = sorted(tid for tid, p in planned.items()
                         if tid not in scope_ids and (state.get_task(con, run["id"], tid) is None
                                                      or _task_changed(state.get_task(con, run["id"], tid), p)))
        raise Refused("contract-not-edited", f"{planpath.rel(run)} does not change the entry for {', '.join(unchanged)}; "
                      "its contract would stay at the old version"
                      + (f" (the edit changes {', '.join(changed)})" if changed else ""),
                      scope=scope, preserved="plan and task contracts unchanged",
                      next_step=nxt if not changed else
                      f"edit {', '.join(unchanged)} in {planpath.rel(run)}, or name the tasks the edit changes: "
                      f'office amend {",".join(changed)} --contract -- "<summary>"')


def _ripple(con, run: dict, prior_graph: dict, sync: dict, version: int | None = None) -> list[str]:
    """The tasks built on one whose scope or interface just changed: dependants in the old plan or the new one
    (an edit that drops the edge still changed what the dependant built on), plus any other unaccepted task whose
    scope meets a path the edit added to a changed task (it now shares ownership of that code), minus the changed
    tasks. An accepted task that only shares a path owes nothing: its contract and its work are unchanged, and the
    changed task builds on or is composed with that work, so it stays accepted (#1556). Caller holds tx."""
    tasks = state.tasks(con, run["id"])
    graph = {t["id"]: t["depends"] for t in tasks}
    out: set[str] = set()
    for tid in sync["contract"]:
        out |= planfile.dependants(graph, tid) | planfile.dependants(prior_graph, tid)
    plan = (state.get_plan(con, run["id"], version) if version else None) or {}
    parent = state.get_plan(con, run["id"], plan["parent_version"]) if plan.get("parent_version") else None
    old_scopes = {t.get("id"): t.get("scope") or [] for t in (parent or {}).get("tasks") or []}
    for t in tasks:
        if t["id"] in sync["contract"] and parent:
            added = [p for p in t["scope"] if p not in old_scopes.get(t["id"], [])]
            out |= {o["id"] for o in tasks if o["status"] not in ("accepted", "cancelled") and o["id"] != t["id"]
                    and planfile.scopes_overlap(added, o["scope"])}
    out -= {r["id"] for r in lane_repair.repairs(con, run)}  # plan sync already made a repair follow its members
    return sorted(out - set(sync["contract"]) - set(sync["acceptance"]) - set(sync["cancelled"]))


def contract_from_planner(con, run: dict, amendment_id: str | None, changes: dict, version: int,
                          prior_graph: dict | None = None) -> None:
    """Deliver a planner-submitted contract revision. Caller holds tx."""
    aid = amendment_id or "P" + str(version)
    affected = sorted(set(changes.get("contract", [])) | set(changes.get("acceptance", [])))
    # Validate every revised scope BEFORE launching any newly affected worker.
    # Otherwise a first relaunch can hold a lease against the second task from
    # the same atomic contract revision (#660).
    _sync_leases(con, run, changes.get("contract", []))
    _deliver(con, run, aid, affected, f"plan p{version} contract revision", version,
             hold=_amended_holds(con, run, affected))
    ripple = _ripple(con, run, prior_graph or {}, changes, version)
    owners = sorted(changes.get("contract", []))
    _deliver(con, run, aid, ripple, f"plan p{version} contract revision {_ripple_note(owners)}",
             version, hold=ripple, owners=owners)
    _tell_repairs(con, run, aid, changes, f"plan p{version} contract revision", version)
    for tid, live in (changes.get("removed_live") or {}).items():
        state.emit(con, run, "task.removed_live", f"{tid} was removed in plan p{version} while its executor {live} still "
                   f"runs; its work is not accepted: office revoke {tid} ends it", task_id=tid, dispatch_id=live)
    _resume_amendment_pauses(con, run)


def _resume_amendment_pauses(con, run: dict) -> None:
    """Release the tasks a queued contract amendment paused once its revision has landed. Caller holds tx."""
    from office import gates
    for t in state.tasks(con, run["id"]):
        if t["status"] == "paused" and (t.get("pause_reason") or "").startswith("contract amendment"):
            state.update_task(con, run["id"], t["id"], status=gates.derive_status(con, run, t), pause_reason=None)


def _envelope_changes(con, run: dict, parsed) -> list[str]:
    old = {(e.get("action"), tuple(e.get("preconditions") or [])) for e in (run.get("envelope") or [])}
    flagged = []
    envelope = list(run.get("envelope") or [])
    for a in parsed.requirements.get("named_actions") or []:
        key = (a["action"], tuple(a.get("preconditions") or []))
        if key not in old:
            entry = {"id": f"X{len(envelope) + 1}", **a, "needs_authorization": True}
            envelope.append(entry)
            flagged.append(entry["id"])
    if flagged:
        state.update_run(con, run["id"], envelope=envelope)
    return flagged


def _next_plan_text(current: dict, plan_text: str | None, scope_ids: list[str], delta: str):
    if plan_text and sha256_bytes(plan_text.encode()) != current["content_hash"]:
        parsed = planfile.parse(plan_text)
        planfile.grandfather_entries(parsed, current.get("tasks"))
        if parsed.errors:
            raise Refused("plan-invalid", "the edited plan draft has problems: " + "; ".join(parsed.errors[:5]),
                          next_step="fix the edited plan draft, then retry the amendment")
        return plan_text, parsed
    note = f"\n\n<!-- amendment -->\nAmendment ({', '.join(scope_ids) or 'plan'}): {delta.strip()}\n"
    text = current["body"].rstrip() + note
    return text, planfile.parse(current["body"])


def _diff(con, run, planned: list[dict]) -> dict:
    existing = {t["id"]: t for t in state.tasks(con, run["id"])}
    out = {"contract": [], "overlap_new": []}
    for p in planned:
        cur = existing.get(p["id"])
        if cur is None:
            others = [t for t in existing.values() if t["status"] not in ("cancelled", "accepted")]
            if any(planfile.scopes_overlap(p["scope"], o["scope"]) for o in others):
                out["overlap_new"].append(p["id"])
            continue
        if cur["scope"] != p["scope"] or (cur["interfaces"] or []) != p["interfaces"]:
            out["contract"].append(p["id"])
    return out


def _snapshot(con, run: dict) -> dict:
    """Each live task's contract as recorded now (what a plan version versions)."""
    return {t["id"]: {"scope": t["scope"], "depends": t["depends"], "interfaces": t["interfaces"] or [],
                      "accept": t["accept"], "checks": t["checks"]}
            for t in state.tasks(con, run["id"]) if t["status"] != "cancelled" and not lane_repair.is_repair(t)}


def _audit(con, run: dict, amendment_id: str, before: dict, version: int, delta: str) -> dict:
    """Record what an amendment did to the structured task contracts: the old contract, the effective one, and the
    rationale (its delta), on the amendment row and as an event `office inspect amendments` shows. A note that
    changes no contract records nothing extra. Caller holds the tx."""
    after = _snapshot(con, run)
    changed = {tid: {"before": before.get(tid), "after": after.get(tid)}
               for tid in sorted(set(before) | set(after)) if before.get(tid) != after.get(tid)}
    if changed:
        record = {"plan_version": version, "rationale": delta.strip(), "changed": changed}
        con.execute("UPDATE amendments SET structured_json=? WHERE id=?", (dumps(record), f"{run['id'][:8]}:{amendment_id}"))
        state.emit(con, run, "amendment.contract_changed",
                   f"{amendment_id} changed the contract of {', '.join(changed)} (plan p{version})", audience="runtime",
                   payload={"amendment": amendment_id, **record})
    return changed


def _amended_holds(con, run: dict, task_ids: list[str]) -> list[str]:
    """Defer dependent or overlapping relaunches in one atomic contract edit.

    All changed contracts and leases are validated as a unit; only then do we
    launch compatible roots. Dependants (and overlapping peers) remain
    changes_required for the orchestrator to rerun after the roots are accepted.
    """
    changed = {tid: state.get_task(con, run["id"], tid) for tid in task_ids}
    changed = {tid: task for tid, task in changed.items() if task and task["status"] != "cancelled"}
    # Topological order with task id as the deterministic tie-break. The plan
    # parser has already rejected cycles.
    remaining = set(changed)
    order = []
    while remaining:
        ready = sorted(tid for tid in remaining if not set(changed[tid]["depends"]) & remaining)
        if not ready:
            ready = sorted(remaining)  # defensive: plans normally reject cycles
        order.extend(ready)
        remaining.difference_update(ready)
    launching = []
    hold = []
    for tid in order:
        task = changed[tid]
        deps = task["depends"]
        # A changed dependency that _deliver reopens (it has a dispatch) is no longer accepted once this
        # amendment lands, so its dependant waits for it even when the scopes are disjoint.
        unaccepted = [dep for dep in deps
                      if (dep in changed and changed[dep].get("current_dispatch_id"))
                      or (state.get_task(con, run["id"], dep) or {}).get("status") != "accepted"]
        if unaccepted or any(planfile.scopes_overlap(task["scope"], prev["scope"]) for prev in launching):
            hold.append(tid)
        elif task.get("current_dispatch_id"):
            launching.append(task)
    return hold


def _sync_leases(con, run: dict, task_ids: list[str]) -> None:
    """A changed scope is the scope the task's live lease holds, so it must not overlap another live task's.
    A dormant lease (no live session of its task, dispatch.lease_dormant) holds no scope on either side: the
    next session of that task acquires its lease against the new scopes then (#307)."""
    from office import dispatch
    for tid in task_ids:
        task = state.get_task(con, run["id"], tid)
        lease = con.execute("SELECT * FROM leases WHERE run_id=? AND task_id=? AND released_at IS NULL AND revoked_at IS NULL",
                            (run["id"], tid)).fetchone()
        if task is None or lease is None:
            continue
        holder = None if dispatch.lease_dormant(con, run["id"], lease) else dispatch.scope_holder(con, run, task)
        if holder:
            raise Refused("scope-held", f"{tid}'s new scope overlaps {holder}, which holds a live lease",
                          scope=tid, preserved="plan unchanged",
                          next_step=f"give {tid} and {holder} scopes that do not overlap and submit the revision again: "
                                    f"{holder} is paused until a revision lands, so its session cannot end first (#1543)"
                                    if _amendment_paused(con, run, holder) else
                                    f"wait for {holder}'s session to end (submit, accept, or office revoke {holder}), "
                                    f"or keep {tid}'s scope off its files")
        con.execute("UPDATE leases SET scope=? WHERE id=?", (dumps(task["scope"]), lease["id"]))


def _record(con, run, klass, scope_ids, delta, from_v, to_v) -> str:
    seq = con.execute("SELECT COUNT(*) FROM amendments WHERE run_id=?", (run["id"],)).fetchone()[0] + 1
    amendment_id = f"A{seq}"
    con.execute("INSERT INTO amendments(id, run_id, seq, class, scope_json, delta, from_plan_version, to_plan_version, "
                "requested_by, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (f"{run['id'][:8]}:{amendment_id}", run["id"], seq, klass, dumps(scope_ids), delta.strip(), from_v, to_v,
                 "orchestrator", "committed", now_iso()))
    return amendment_id


def _relaunch_decision(con, run: dict, task: dict) -> dict | None:
    """The route an amendment's relaunch runs: the route recorded on the task.
    `office amend route` records a declared route there, and every dispatch records
    the route it ran, so the relaunch never falls back to the ended session's route (#456).
    A task `amend route --auto` returned to automatic routing relaunches on the plan slate (#1106).
    A user deny that now rejects the recorded route does the same, and records the deny as a route change.
    Caller holds the tx."""
    from office import dispatch
    if state.returned_to_automatic(task):
        decision = dispatch.replan_from_slate(con, run, task)
    else:
        rec = state.recorded_route(task)
        if not rec:
            return None
        denied = dispatch.route_denial(con, run, task, rec)
        if not denied:
            return {**rec, "status": "selected", "selected": routing.candidate_id(rec["candidate"])}
        decision = dispatch.replan_from_slate(con, run, task, denied=(routing.candidate_id(rec["candidate"]), denied))
    # A _qualified decision skips request_launch's recording, so record it here: the relaunch replaces
    # the returned_to_automatic marker (or the denied route) with the route it actually dispatches (#1106 H3).
    dispatch._record_routing(con, run, decision)
    dispatch.note_route(con, run, task, decision)
    return decision


def _owners_label(owners: list[str]) -> str:
    return ", ".join(owners) or "a task you build on"


def _ripple_note(owners: list[str]) -> str:
    return f"({_owners_label(owners)} changed its contract, not yours: adjust only work that relies on what changed)"


def _delivery_text(targets: list[str], held: list[str], paused: list[str] = ()) -> str:
    """What `amend requirements` reports as delivery. A task `office revoke` ended is waiting, not delivered (#1085)."""
    ready = [t for t in targets if t not in held and t not in paused]
    text = f"delivered to {', '.join(ready)}" if ready else "not delivered to live tasks"
    if held:
        text += f"; {', '.join(held)} waits for office rerun (lease revoked)"
    if paused:
        text += f"; {', '.join(paused)} {_PAUSED_WAIT}"
    return text


_PAUSED_WAIT = "waits for office queue resume, then office rerun (paused by the operator)"


def _waiting_on_pause(con, run: dict, task_ids: list[str]) -> list[str]:
    """The tasks with no live session that the operator paused: no executor opens for them until the resume (#1755)."""
    from office import dispatch, gates
    return [t for t in task_ids if queuecmd.paused_block(con, run["id"], t)
            and not gates.live_task_session(con, run["id"], t) and not dispatch.revoked_without_live_lease(con, run["id"], t)]


def _waiting_on_rerun(con, run: dict, task_ids: list[str]) -> list[str]:
    """The tasks `office revoke` ended: their queued delivery waits for `office rerun`, which takes it over (#1085)."""
    from office import dispatch
    return [t for t in task_ids if dispatch.revoked_without_live_lease(con, run["id"], t)]


def _deliver(con, run: dict, amendment_id: str, task_ids: list[str], text: str, target_version: int,
             hold: list[str] = (), owners: list[str] | None = None, added: list[str] = ()) -> list[str]:
    """Queue one combined delta per affected dispatched task and supersede older
    unapplied ones. A task in `hold` is built on a task being redone: it gets the delta and is reopened, but no
    executor is relaunched until the orchestrator reruns it (office rerun), after the dependency is accepted again.
    `owners` marks a ripple delivery (#960): the receiving tasks build on the `owners`, whose contract changed,
    so their prompt says so instead of telling them to apply someone else's amendment.
    A task with no session yet has nobody to deliver to: the text is kept `in_brief` and every brief of the task
    carries it (#1792), except for a task this amendment `added` and for someone else's change. Caller holds tx."""
    from office import dispatch, gates
    targets = []
    # Folding carries older deliveries into this one, and a relaunch supersedes a delivery whose delta the contract
    # already holds. A requirements delta is not in the contract, so only a requirements delivery folds one (#1085).
    own = con.execute("SELECT class, delta FROM amendments WHERE run_id=? AND id=?",
                      (run["id"], f"{run['id'][:8]}:{amendment_id}")).fetchone()
    requirements = own is not None and own["class"] == "requirements"
    for tid in task_ids:
        task = state.get_task(con, run["id"], tid)
        if task is None or task["status"] == "cancelled":
            continue
        if not task.get("current_dispatch_id"):
            if own is not None and owners is None and tid not in added and task["status"] != "accepted":
                # A dedicated planner's revision arrives under its request's id: the request is the text to keep.
                con.execute("INSERT INTO deliveries(id, run_id, amendment_id, task_id, target_version, status, content, "
                            "created_at) VALUES(?,?,?,?,?,'in_brief',?,?)",
                            (f"{run['id'][:8]}:{amendment_id}:{tid}", run["id"], amendment_id, tid, target_version,
                             own["delta"].strip() if own["class"] == "contract" else text, now_iso()))
            continue
        d = state.get_dispatch(con, task["current_dispatch_id"])
        applied = d.get("applied_plan_version") or 0
        older = con.execute("SELECT id, content FROM deliveries WHERE run_id=? AND task_id=? AND status IN ('queued','delivered') "
                            f"AND (?=1 OR {dispatch.NOT_REQUIREMENTS_DELIVERY}) ORDER BY target_version",
                            (run["id"], tid, int(requirements))).fetchall()
        combined = [r["content"] for r in older] + [f"{amendment_id} (p{target_version}): {text}"]
        did = f"{run['id'][:8]}:{amendment_id}:{tid}"
        for r in older:
            con.execute("UPDATE deliveries SET status='superseded', superseded_by=? WHERE id=?", (did, r["id"]))
        # A re-delivery under the same id starts over: the delivery marks go back to their defaults.
        con.execute("INSERT INTO deliveries(id, run_id, amendment_id, task_id, dispatch_id, target_version, status, "
                    "content, created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET run_id=excluded.run_id, "
                    "amendment_id=excluded.amendment_id, task_id=excluded.task_id, dispatch_id=excluded.dispatch_id, "
                    "target_version=excluded.target_version, status=excluded.status, content=excluded.content, "
                    "created_at=excluded.created_at, delivered_at=NULL, delivered_count=0, applied_at=NULL, "
                    "superseded_by=NULL",
                    (did, run["id"], amendment_id, tid, d["id"], target_version, "queued",
                     "\n".join(combined) + f"\n(from p{applied} to p{target_version})", now_iso()))
        if task["status"] == "accepted":
            state.update_task(con, run["id"], tid, status="changes_required", pause_reason=f"amended by {amendment_id}")
        if gates.worker_live(con, d["id"]):
            from office import submit as submit_mod
            # A task blocked by this worker's own refused submit or scope request is unblocked
            # only once the prompt below is confirmed delivered to a live agent (the
            # notify_worker job); `worker_live` alone can be a dead pane.
            state.enqueue(con, run, "notify_worker", {"dispatch_id": d["id"], "task_id": tid,
                          "unblock": submit_mod.self_blocked(task), "amendment_id": amendment_id,
                          "block_id": submit_mod.block_id(con, d["id"]),
                          "text": (f"AMENDMENT {amendment_id}: run office status, apply it, office ack {amendment_id}, "
                                   "then office submit again." if owners is None else
                                   f"AMENDMENT {amendment_id} changed the contract of {_owners_label(owners)}, "
                                   f"not yours: run office status, change your work only where it relies on what changed, "
                                   f"office ack {amendment_id}, then office submit again.")},
                          dedup_key=f"notify:{did}", max_attempts=1)
        elif task["status"] in ("planned",):
            # Nothing has run: the first session starts from the current contract.
            con.execute("UPDATE deliveries SET status='superseded', superseded_by='relaunch' WHERE id=?", (did,))
        elif tid in hold:
            # A task only an earlier amendment demoted keeps that reason, so office revoke can still restore it (#1556).
            if task["status"] != "accepted" and not (task.get("pause_reason") or "").startswith("amended by"):
                state.update_task(con, run["id"], tid, status="changes_required",
                                  pause_reason=f"waiting for the amended task(s) it depends on ({amendment_id})")
            else:
                state.update_task(con, run["id"], tid, status="changes_required", pause_reason=f"amended by {amendment_id}; "
                                  "rerun after its dependency is accepted again")
        elif dispatch.revoked_without_live_lease(con, run["id"], tid):
            # `office revoke` ended this task on purpose. Its delivery stays queued on the ended dispatch until the
            # next launch takes it over (dispatch.request_launch). A relaunch here would take a fresh lease on the
            # task's scope and block overlapping tasks in this same amendment (#1085).
            state.emit(con, run, "delivery.waiting", f"{amendment_id} waits for office rerun: {tid} lease revoked",
                       task_id=tid, dispatch_id=d["id"])
        elif held := queuecmd.paused_block(con, run["id"], tid):
            # The operator holds this task or run: no path opens an executor until the resume (#1755). The delivery
            # stays queued on the ended dispatch until the next launch takes it over.
            state.update_task(con, run["id"], tid, status="changes_required" if task["status"] == "accepted" else task["status"],
                              pause_reason=f"{amendment_id} waits: {held['id']} is paused by the operator; "
                              f"{queuecmd.resume_command(held)}, then office rerun {tid}")
            state.emit(con, run, "delivery.waiting", f"{amendment_id} waits for {queuecmd.resume_command(held)}: {tid} is paused",
                       task_id=tid, dispatch_id=d["id"])
        elif repair := _held_by_repair(con, run, task):
            # A second writer on the repair's files is refused, and the amendment with it: the task waits instead.
            state.update_task(con, run["id"], tid, status="changes_required",
                              pause_reason=f"waiting for the amended files {repair} holds: rerun once its session ends "
                              f"({amendment_id})")
        elif holder := _held_by_paused(con, run, task):
            # That session waits for this very revision, so refusing until it ends would never end (#1543).
            state.update_task(con, run["id"], tid, status="changes_required",
                              pause_reason=f"waiting for the amended files {holder} holds: rerun once its session ends "
                              f"({amendment_id})")
        else:
            # The worker is gone. The relaunched session starts from the current contract, but an ordinary
            # delta is not in the contract and a reopened task has no findings: hand the delivery to the new
            # session so its brief carries the delta, and it is delivered once that prompt is confirmed.
            try:
                new_did = dispatch.request_launch(con, run, tid, role="executor", fix_of=task.get("current_revision_id"),
                                                  decision=_relaunch_decision(con, run, task))
            except Refused as exc:
                if exc.category not in ("route-unavailable", "no-route"):
                    raise
                # The refusal rolls the amendment back (#721). Name the user's route choice, never dispatch (#814).
                raise Refused(exc.category, exc.message, scope=tid, preserved=exc.preserved,
                              next_step=f'office amend route {tid} --as <harness>/<model>[@effort] --quote "<user\'s words>" '
                                        f'or office rerun {tid} --fresh --as <harness>/<model>[@effort] --quote '
                                        '"<user\'s words>", then amend again') from exc
            con.execute("UPDATE deliveries SET dispatch_id=?, status='queued', superseded_by=NULL WHERE id=?",
                        (new_did, did))
        targets.append(tid)
    return targets


def _in_brief(con, run: dict, amendment_id: str) -> list[str]:
    """The tasks with no session yet whose briefs carry this amendment's text (#1792)."""
    return [r[0] for r in con.execute("SELECT task_id FROM deliveries WHERE run_id=? AND amendment_id=? "
                                      "AND status='in_brief' ORDER BY task_id", (run["id"], amendment_id))]


def _amendment_paused(con, run: dict, task_id: str) -> bool:
    """Whether a queued contract amendment paused this task: it stays paused until a plan revision lands."""
    task = state.get_task(con, run["id"], task_id) or {}
    return task.get("status") == "paused" and (task.get("pause_reason") or "").startswith("contract amendment")


def _held_by_paused(con, run: dict, task: dict) -> str | None:
    """The task a contract amendment paused whose live session holds `task`'s files, or None (#1543)."""
    from office import dispatch
    holder = dispatch.scope_holder(con, run, task)
    return holder if holder and _amendment_paused(con, run, holder) else None


def _held_by_repair(con, run: dict, task: dict) -> str | None:
    """The running lane repair whose lease holds `task`'s files, or None (#1719)."""
    from office import dispatch
    holder = dispatch.scope_holder(con, run, task)
    return holder if holder and lane_repair.is_repair(state.get_task(con, run["id"], holder)) else None


def _tell_repairs(con, run: dict, amendment_id: str, sync: dict, delta: str, version: int) -> None:
    """A running lane repair follows the plan: its live worker is told which of its members changed. A finished repair
    is restacked once they are accepted again, and a relaunch keeps its commits (#1719). Caller holds tx."""
    from office import gates
    for rid, changed in sync.get("repairs", {}).items():  # a `changes` built without the key has none
        checked = sync.get("repair_checks", {}).get(rid, [])
        if not (changed or checked) or not gates.worker_live(con, state.get_task(con, run["id"], rid).get("current_dispatch_id")):
            continue
        removed = [tid for tid in changed if tid in sync["cancelled"]]
        note = (delta + (f" {_ripple_note(changed)}" if changed else "")
                + (f"; the plan removed {', '.join(removed)}" if removed else "")
                + (f" (the checks of {', '.join(checked)} changed, and this repair runs them too)" if checked else ""))
        _deliver(con, run, amendment_id, [rid], note, version, hold=[rid], owners=sorted({*changed, *checked}))


def confirm_launch_deliveries(con, run: dict) -> int:
    """Mark delivered the amendments a relaunched session carries in its brief once that brief's
    prompt landed in its running agent (launch.json records it). Only deliveries recorded before the
    session started are in its brief; a later one reaches it by its own prompt. Returns how many changed."""
    import json
    n = 0
    for r in con.execute("SELECT dl.id, dl.dispatch_id, dl.created_at <= d.started_at AS early FROM deliveries dl "
                         "JOIN dispatches d ON d.id=dl.dispatch_id WHERE dl.run_id=? AND dl.status='queued' "
                         "AND d.status='running' AND d.ended_at IS NULL", (run["id"],)).fetchall():
        ddir = paths.run_dir(run["id"]) / "dispatches" / r["dispatch_id"]
        try:
            # The brief records what it carried: an amendment made while the session was
            # still launching is in it too (review F7). Older dispatches fall back to time.
            carried = json.loads((ddir / "brief-deliveries.json").read_text())
        except (OSError, ValueError):
            carried = None
        if not (r["id"] in carried if isinstance(carried, list) else r["early"]):
            continue
        try:
            spec = json.loads((ddir / "launch.json").read_text())
        except (OSError, ValueError):
            continue
        if isinstance(spec, dict) and spec.get("prompt_landed"):
            with db.transaction(con, run["id"]):
                n += con.execute("UPDATE deliveries SET status='delivered', delivered_at=COALESCE(delivered_at, ?) "
                                 "WHERE id=? AND status='queued'", (now_iso(), r["id"])).rowcount
    return n


def pending_block(con, run: dict, dispatch_id: str) -> list[str]:
    """Delivery rides on the worker's command responses. Marks delivered."""
    d = state.get_dispatch(con, dispatch_id)
    if d is None or not d.get("task_id"):
        return []
    rows = con.execute("SELECT * FROM deliveries WHERE run_id=? AND task_id=? AND dispatch_id=? AND status IN ('queued','delivered') "
                       "ORDER BY target_version DESC LIMIT 1", (run["id"], d["task_id"], dispatch_id)).fetchall()
    if not rows:
        return []
    r = rows[0]
    with db.transaction(con, run["id"]):
        con.execute("UPDATE deliveries SET status='delivered', delivered_at=COALESCE(delivered_at, ?), "
                    "delivered_count=delivered_count+1 WHERE id=?", (now_iso(), r["id"]))
    return [f"AMENDMENT {r['amendment_id']} delivered | task {r['task_id']} | plan -> p{r['target_version']}",
            *[f"  {line}" for line in r["content"].splitlines()[:8]],
            f"apply it at a safe boundary, then: office ack {r['amendment_id']}"]


MESSAGE_KIND = "prompt.queued"


def pending_messages(con, run: dict, dispatch_id: str) -> list[str]:
    """Orchestrator messages queued by `office prompt` for a headless worker (#445). They
    ride the worker's command responses like an amendment, are marked delivered (the
    dispatch's cursor moves past them) when shown, and ask for no ack."""
    consumer = f"message:{dispatch_id}"
    sql = ("SELECT seq, payload_json FROM events WHERE run_id=? AND audience='runtime' AND kind=? AND dispatch_id=? "
           "AND seq>COALESCE((SELECT last_seq FROM cursors WHERE run_id=? AND consumer=?), 0) ORDER BY seq")
    args = (run["id"], MESSAGE_KIND, dispatch_id, run["id"], consumer)
    if not con.execute(sql, args).fetchone():
        return []  # the common case: nothing queued, no write lock taken
    with db.transaction(con, run["id"]):
        # Read and advance together, so a hook and a command cannot both deliver the same message.
        events = con.execute(sql, args).fetchall()
        if not events:
            return []
        state.advance_cursor(con, run["id"], consumer, events[-1]["seq"])
    return ["ORCHESTRATOR MESSAGE (not a plan change; no ack needed):",
            *[f"  {line}" for e in events for line in (loads(e["payload_json"], {}).get("text") or "").splitlines()[:12]]]


def ack(con, run: dict, amendment_id: str) -> Result:
    dispatch_id = os.environ.get("OFFICE_DISPATCH_ID")
    if not dispatch_id:
        raise Refused("not-a-worker", "office ack is run by the worker that applied the amendment",
                      next_step="the worker runs office ack <id> after applying it")
    amendment_id = amendment_id.upper()
    with db.transaction(con, run["id"]):
        d = state.get_dispatch(con, dispatch_id)
        row = con.execute("SELECT * FROM deliveries WHERE run_id=? AND task_id=? AND amendment_id=? ORDER BY created_at DESC LIMIT 1",
                          (run["id"], d["task_id"], amendment_id)).fetchone()
        if row is None:
            raise Refused("unknown-amendment", f"no amendment {amendment_id} was delivered to {d['task_id']}",
                          next_step="office status shows pending amendments")
        if row["status"] == "applied":
            return Result(lines=[f"{amendment_id} already applied"], next="continue; office submit when ready")
        if row["status"] == "in_brief":
            return Result(lines=[f"{amendment_id} was in this task's brief from the start: nothing to acknowledge"],
                          next="continue; office submit when ready")
        if row["status"] == "superseded":
            current = con.execute("SELECT * FROM deliveries WHERE run_id=? AND task_id=? AND status IN ('queued','delivered') "
                                  "ORDER BY target_version DESC LIMIT 1", (run["id"], d["task_id"])).fetchone()
            nxt = f"apply {current['amendment_id']} instead, then office ack {current['amendment_id']}" if current else "office status"
            raise Refused("amendment-superseded", f"{amendment_id} was superseded"
                          + (f" by {current['amendment_id']}:\n{current['content']}" if current else ""),
                          scope=d["task_id"], next_step=nxt)
        if row["dispatch_id"] != dispatch_id:
            holder = state.get_dispatch(con, row["dispatch_id"]) if row["dispatch_id"] else None
            task = state.get_task(con, run["id"], d["task_id"])
            if (holder and holder.get("ended_at") is None and holder.get("status") in ("launching", "running")) \
                    or task["current_dispatch_id"] != dispatch_id:
                raise Refused("wrong-holder", f"{amendment_id} was delivered to another session of {d['task_id']}")
            # The session it was delivered to has ended and this one holds the
            # task now: the amendment is this session's to apply.
            con.execute("UPDATE deliveries SET dispatch_id=? WHERE id=?", (dispatch_id, row["id"]))
        con.execute("UPDATE deliveries SET status='applied', applied_at=?, delivered_at=COALESCE(delivered_at, ?) WHERE id=?",
                    (now_iso(), now_iso(), row["id"]))
        # Acks come in any order: an older amendment acknowledged last never lowers what the session applied (#1477).
        applied = max(d.get("applied_plan_version") or 0, row["target_version"])
        con.execute("UPDATE dispatches SET applied_plan_version=? WHERE id=?", (applied, dispatch_id))
        state.emit(con, run, "amendment.applied", f"{d['task_id']} applied {amendment_id}", audience="runtime",
                   task_id=d["task_id"])
    return Result(lines=[f"{amendment_id} applied | task contract now p{applied}"],
                  next="continue work; office submit when ready")
