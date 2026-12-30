"""Owner-approved Hydrogen and Helium executor canary: a separate fail-closed dispatch gate.

This is deliberately independent of ordinary model discovery and adaptive exploration.
An opportunity is an actual, classified, low-risk S/M executor launch. Entries are
append-only, and booking happens under runs.db's BEGIN IMMEDIATE transaction. A
reserved attempt is spent even if its launch subsequently fails or is abandoned.

Gemini Helium took over Hydrogen's executor slots (2026-12-20) behind this same gate: one size/effort table,
exact-probe veto, safe-task rule, enabled flag and canary limits. The limits are counted per model: a Hydrogen
opportunity row never spends Helium's budget, and the reverse. Since 2026-12-27 (#1774), Helium shares
Hydrogen's three reviewer roles (code and plan at high, visual at low) behind the same exact-allow and fresh-probe gate.
"""
from __future__ import annotations

import uuid

from office import route_policy
from office.util import now_iso

MODEL = "gemini-4-hydrogen"
HELIUM = "gemini-helium"
GATED_MODELS = (MODEL, HELIUM)
_LABELS = {MODEL: "Hydrogen", HELIUM: "Helium"}
WINDOW = 20
CAP = 3
MAX_PER_RUN = 1
# H3 code reviewer (#1168), restored 2026-12-02 (#1414) after #1282 removed it; H5 plan reviewer; visual since agy's
# vision profile launches in read-only plan mode (Rico 2026-11-19).
# Each reviewer role runs Hydrogen at exactly one effort: code and plan at the @high that ran the 5-case planted-bug set
# (research/hydrogen-shadow), visual at @low (the AA v5 visual reviewer rung).
REVIEW_EFFORTS = {"code_reviewer": "high", "plan_reviewer": "high", "visual_reviewer": "low"}
REVIEW_ROLES = frozenset(REVIEW_EFFORTS)
CANARY_MAX = 10  # #1168: owner-approved S canary budget ceiling; a config value above it is refused
HIGH_RISK = frozenset((
    "security", "credential", "credentials", "secret", "secrets", "payment", "payments",
    "finance", "financial", "billing", "infrastructure", "production", "production-data",
    "database", "iam", "permissions", "authentication", "authorization", "deploy",
    "irreversible", "privileged", "compliance", "personal-data", "customer-data",
))


def is_hydrogen(c: dict | None) -> bool:
    c = c or {}
    return MODEL in (c.get("model_id"), c.get("alias_resolved_to")) or str(c.get("invocation_model_id") or "").startswith(MODEL + "-")


def gated_model(c: dict | None) -> str | None:
    """The gated model (Hydrogen or Helium) a candidate names, else None."""
    if is_hydrogen(c):
        return MODEL
    return HELIUM if c and route_policy.is_helium(c) else None


def label(model: str) -> str:
    return _LABELS[model]


def code(model: str, tail: str) -> str:
    """A refusal code that names its model: hydrogen-xl-excluded, helium-xl-excluded."""
    return f"{_LABELS[model].lower()}-{tail}"


def settings(config: dict | None) -> dict:
    raw = ((config or {}).get("routing") or {}).get("hydrogen_trials") or {}
    budget = raw.get("canary_tasks")
    budget = budget if type(budget) is int and 0 <= budget <= CANARY_MAX else 0
    return {"enabled": raw.get("enabled") is True, "max_per_run": MAX_PER_RUN,
            "max_rolling_20": CAP, "window": WINDOW, "canary_tasks": budget}


def validate(config: dict) -> list[str]:
    raw = ((config.get("routing") or {}).get("hydrogen_trials") or {})
    if not isinstance(raw, dict):
        return ["routing.hydrogen_trials must be a mapping"]
    if set(raw) - {"enabled", "canary_tasks"}:
        return ["routing.hydrogen_trials only accepts enabled and canary_tasks; safety limits are immutable"]
    if "enabled" in raw and type(raw["enabled"]) is not bool:
        return ["routing.hydrogen_trials.enabled must be a boolean"]
    if "canary_tasks" in raw and (type(raw["canary_tasks"]) is not int
                                  or not 0 <= raw["canary_tasks"] <= CANARY_MAX):
        return [f"routing.hydrogen_trials.canary_tasks must be an integer from 0 to {CANARY_MAX}"]
    return []


# The automatic Hydrogen executor effort per size (AA v5 table): none for L and XL.
_AUTOMATIC_EFFORT = {"XS": "low", "S": "medium", "M": "high"}
# A user's exact role allow of the route (not an --as) keeps its earlier L effort.
_USER_ALLOW_EFFORT = {**_AUTOMATIC_EFFORT, "L": "high"}


def exact_effort(size: str | None) -> str | None:
    """The effort Hydrogen runs automatically at this size, or None where it has none (L, XL, unsized)."""
    return _AUTOMATIC_EFFORT.get(size)


def user_allowed(rule: dict | None) -> bool:
    """Whether an effective role rule is the user's own exact-route allow (#1163).

    `rule` is route_policy.effective_role_state for this candidate, role and size, so size scope
    is already applied. A wildcard route, an all-role (`role: "*"`) rule, a shipped/seed/override source or a
    non-allow never counts: the allow must name the role (Luna on H5).
    """
    rule = rule or {}
    return (rule.get("state") == "allow" and rule.get("source") == "user" and rule.get("role") != "*"
            and route_policy._is_exact_spec(rule.get("rule")))


def executor_refusal(candidate: dict, *, size: str | None, manual: bool, config: dict | None = None,
                     risk: dict | None = None, descriptor: dict | None = None,
                     user_allowed: bool = False) -> tuple[str, str, str] | None:
    """(code, message, next_step) of the first reason this gated model cannot execute this task, else None.

    Every cause has its own code, so an operator is never sent to re-probe for a size or effort problem (#1282).
    A user's explicit `--as` (`manual`) accepts any effort for an XS-L task; automatic routing and a role
    allow keep the effort the table names for the size. The exact probe is checked by `manual_denial`.
    Codes and messages name the model that was refused (Hydrogen or Helium)."""
    model = gated_model(candidate) or MODEL
    name = label(model)
    if size is None:
        return (code(model, "no-task-size"), f"{name} needs the task's size and this task has none",
                "classify the task (its descriptor task_size) and retry, or route it to another harness")
    if size == "XL":
        return (code(model, "xl-excluded"), f"{name} is excluded for XL tasks even with --as or a user allow",
                f"route the XL task to an Opus, Sol or Neon route; {name} covers XS-L only")
    if size not in _USER_ALLOW_EFFORT:
        return (code(model, "no-task-size"), f"{name} does not know task size {size!r}",
                "classify the task as XS, S, M or L and retry")
    if candidate.get("harness") != "agy":
        return (code(model, "wrong-harness"), f"{name} runs only through agy, not {candidate.get('harness')}",
                f"use agy/{model}@<effort>")
    if manual:
        if candidate.get("effort") in (None, "", "none"):
            return (code(model, "effort-missing"), f"--as {model} names no effort, and {name} has no default effort",
                    f"name one, e.g. --as agy/{model}@low, @medium or @high (each needs its own exact probe pass)")
        return None  # exact conformance is checked separately; --as picks the effort
    want = (_USER_ALLOW_EFFORT if user_allowed else _AUTOMATIC_EFFORT).get(size)
    if candidate.get("effort") != want:
        if want is None:
            return (code(model, "effort-mismatch"),
                    f"{name} has no automatic effort for {size} tasks (got @{candidate.get('effort')})",
                    f"use --as agy/{model}@<effort> with a fresh exact probe pass for that effort")
        return (code(model, "effort-mismatch"),
                f"{name} runs automatically at @{want} for {size} tasks, not @{candidate.get('effort')}",
                f"use agy/{model}@{want}, or name this effort with --as after its exact probe passes")
    if user_allowed:
        return None
    if size not in ("S", "M"):
        return (code(model, "manual-required"), f"{name} {size} requires explicit manual selection after conformance",
                f"use --as agy/{model}@{want} or add the user's exact allow of it")
    if not settings(config)["enabled"]:
        return (code(model, "canary-disabled"), f"automatic {name} canary is disabled pending exact qualification",
                f"use --as agy/{model}@<effort> or enable routing.hydrogen_trials")
    if not safe_task(size, risk, descriptor):
        return (code(model, "task-not-safe"), f"automatic {name} requires a bounded, reversible, low-risk S/M task",
                f"use --as agy/{model}@<effort> or route the task elsewhere")
    return None


def route_refusal(candidate: dict, *, role: str, size: str | None, manual: bool,
                  config: dict | None = None, risk: dict | None = None,
                  descriptor: dict | None = None, user_allowed: bool = False) -> str | None:
    """Hard veto even when a user allow, benchmark bypass or adaptive exploration exists.

    `user_allowed` (see `user_allowed()`) skips only the automatic-canary checks, like `manual`."""
    model = gated_model(candidate)
    if model is None:
        return None
    name = label(model)
    if role in REVIEW_ROLES:
        # H3 (#1168) code reviewer, H5 (Rico 2026-11-15) plan reviewer; Rico 2026-11-19: also the first visual reviewer,
        # through agy's plan-mode vision profile; Helium shares these three roles (2026-12-27, #1774).
        # Only the one exact effort the role runs at, only under the user's exact allow (a manual --review-as does not
        # stand in for it, H4 #1178), always behind a fresh exact probe (manual_conformance), never through discovery
        # or adaptive exploration.
        effort = REVIEW_EFFORTS[role]
        if candidate.get("harness") != "agy" or candidate.get("effort") != effort:
            return f"{name} reviews only as the exact agy/{model}@{effort} route"
        if not user_allowed:
            return f"{name} review needs the user's exact allow of agy/{model}@{effort} for {role}"
        return None
    if role != "executor":
        return (f"{name} is an executor, a code, plan or visual reviewer only "
                "(never a worker, planner or other reviewer)")
    refusal = executor_refusal(candidate, size=size, manual=manual, config=config, risk=risk,
                               descriptor=descriptor, user_allowed=user_allowed)
    return refusal[1] if refusal else None


def safe_task(size: str | None, risk: dict | None, descriptor: dict | None) -> bool:
    risk, descriptor = risk or {}, descriptor or {}
    if size not in ("S", "M") or descriptor.get("task_size") != size:
        return False
    if risk.get("irreversible") or risk.get("blast_radius") not in ("local", "repo"):
        return False
    if risk.get("size_class") not in ("S", "M") or descriptor.get("bounds") != "bounded":
        return False
    # A positive bounded, reversible classification is required; unknown/high-risk
    # domains are not silently treated as safe.
    domain = str(descriptor.get("domain") or "").strip().lower()
    if not domain or any(word in domain for word in HIGH_RISK):
        return False
    for item in (risk.get("domain"), risk.get("category"), descriptor.get("risk"), descriptor.get("risk_category")):
        if item and any(word in str(item).lower() for word in HIGH_RISK):
            return False
    return True


def manual_denial(con, candidate: dict, *, role: str, size: str | None,
                  user_allowed: bool = False) -> tuple[str, str, str] | None:
    """(code, message, next_step) when a manual Hydrogen or Helium route is refused, else None.

    Manual XS-L (and a manual or allowed review) needs a fresh *exact* model+effort probe receipt.
    A plan or visual review also needs the user's exact allow (`user_allowed`); manual selection alone is not one."""
    model = gated_model(candidate) or MODEL
    name = label(model)
    if gated_model(candidate) and role == "executor":
        denial = executor_refusal(candidate, size=size, manual=True)
    else:
        message = route_refusal(candidate, role=role, size=size, manual=True, user_allowed=user_allowed)
        hint = (" or add the user's exact allow"
                if (model != HELIUM or (role in REVIEW_ROLES and not user_allowed)) else "")
        denial = ((code(model, "role-refused"), message,
                   f"route this role to a non-{name} route{hint}")
                  if message else None)
    if denial:
        return denial
    if con is None:
        return (code(model, "no-probe"), f"{name} conformance requires durable runs.db evidence",
                "run the command against the live Office state")
    from office import route_probe
    receipt = route_probe.status(con, candidate)
    if not receipt or receipt.get("result") != "pass":
        # The receipt names the harness version, so every agy update ends it until the route is probed again (#1851).
        stale = route_probe.stale_pass(con, candidate)
        why = (f": the last pass is for agy {stale['old']}, installed is {stale['new']}" if stale else
               f": the last probe result is {receipt.get('result')}" if receipt else "")
        return (code(model, "no-probe"),
                f"{name} needs a fresh exact harness/model/effort conformance receipt{why}",
                f"run office doctor --probe-route agy/{model}@{candidate.get('effort')}, then retry")
    return None


def manual_conformance(con, candidate: dict, *, role: str, size: str | None,
                       user_allowed: bool = False) -> str | None:
    denial = manual_denial(con, candidate, role=role, size=size, user_allowed=user_allowed)
    return denial[1] if denial else None


def run_safe(config: dict, run: dict, task: dict) -> bool:
    if not settings(config)["enabled"]:
        return False
    gates = run.get("gates") or {}
    # No experiment when independent code review is skipped/unknown.
    if gates.get("code_review") is not True:
        return False
    desc = task.get("descriptor") or {}
    return safe_task(desc.get("task_size"), run.get("risk"), desc)


def canary_spent(con, model: str = MODEL) -> int:
    """Booked S canary dispatches of one gated model (#1168). Append-only rows, so the count never goes down.

    A row with no `model` predates Helium and is Hydrogen's."""
    if con is None:
        return 0
    return int(con.execute("SELECT COUNT(*) FROM hydrogen_trial_opportunities WHERE canary=1 AND COALESCE(model, ?)=?",
                           (MODEL, model)).fetchone()[0])


def live_budget(run: dict | None = None) -> int:
    """The S canary budget from the live user/repo config, not the run's pinned snapshot (#1168).

    The budget is one global cap counted in runs.db, so a run started before it was set
    still sees it. It only reorders routes the run's pinned policy already admits
    (pinned enabled flag plus the exact user allow); it never widens access.
    An unreadable or invalid live config reads as no budget."""
    from pathlib import Path
    from office import config as cfg
    root = (run or {}).get("repo_root")
    try:
        live, _ = cfg.resolve(Path(root) if root else None)
    except Exception:  # noqa: BLE001 - fail closed: no canary preference
        return 0
    if validate(live):
        return 0
    return settings(live)["canary_tasks"]


def canary_progress(con, budget: int, model: str = MODEL) -> dict:
    spent = canary_spent(con, model) if budget else 0
    return {"budget": budget, "spent": min(spent, budget) if budget else spent,
            "remaining": max(0, budget - spent), "complete": bool(budget) and spent >= budget}


def _run_canaries(con, run_id: str | None, model: str = MODEL) -> int:
    return con.execute("SELECT COUNT(*) FROM hydrogen_trial_opportunities WHERE run_id=? AND canary=1 "
                       "AND COALESCE(model, ?)=?", (run_id, MODEL, model)).fetchone()[0]


def canary_active(con, config: dict | None, run: dict, task: dict | None, budget: int, model: str = MODEL) -> bool:
    """Whether this S task should prefer this model's user-allowed route (#1168).

    `config` is the run's pinned config: its `enabled` flag must be true. `budget` is
    `live_budget(run)`. The canary only reorders an already admitted user allow; every
    hard veto and exact-probe check still runs. At the budget it reverts to ordinary
    scoring. One canary per run keeps the evidence spread over independent runs. Spend and the per-run
    limit are counted per model."""
    if con is None or not settings(config)["enabled"] or not budget:
        return False
    task = task or {}
    desc = task.get("descriptor") or {}
    if desc.get("task_size") != "S" or not run_safe(config or {}, run, task):
        return False
    return canary_spent(con, model) < budget and _run_canaries(con, run.get("id"), model) < MAX_PER_RUN


def book_canary(con, run_id: str, task_id: str, selected_route: str, budget: int, model: str = MODEL) -> dict:
    """Book a canary dispatch under the caller's dispatch transaction.

    The live budget and per-run limit are re-checked under the writer lock, per model. A lost race
    still launches (the user allow already permits the model) but books canary=0: it is
    not spent budget, and like every canary-path row the trial path never reads it."""
    if not con.in_transaction:
        raise RuntimeError("Hydrogen canary booking requires a BEGIN IMMEDIATE dispatch transaction")
    used_run = _run_canaries(con, run_id, model)
    spent = canary_spent(con, model)
    counted = bool(budget) and spent < budget and used_run < MAX_PER_RUN
    event_id = "HO" + uuid.uuid4().hex
    con.execute("INSERT INTO hydrogen_trial_opportunities(id, run_id, task_id, selected_route, experimental, "
                "created_at, canary, model) VALUES (?,?,?,?,?,?,?,?)",
                (event_id, run_id, task_id, selected_route, 1, now_iso(), 1 if counted else 0, model))
    return {"id": event_id, "canary": counted, "spent": spent + int(counted), "budget": budget,
            "blocked": None if counted else ("canary-complete" if spent >= budget else "one-canary-per-run")}


def snapshot(con, model: str = MODEL) -> dict:
    """Last nineteen eligible opportunities, plus this pending opportunity, with this model's trials counted.

    The window is shared (every eligible launch is an opportunity); only the trial count is the model's own."""
    # Canary-path rows (#1168, canary NOT NULL) are their own ledger; the trial window ignores them.
    rows = con.execute("SELECT experimental, model FROM hydrogen_trial_opportunities WHERE canary IS NULL "
                       "ORDER BY seq DESC LIMIT ?", (WINDOW - 1,)).fetchall()
    count = sum(int(r[0]) for r in rows if (r[1] or MODEL) == model)
    return {"previous": len(rows), "trial_used": count, "trial_remaining": max(0, CAP - count),
            "window": WINDOW, "limit": CAP, "cold_start": len(rows) < WINDOW - 1}


def book(con, run_id: str, task_id: str, selected_route: str, *, experiment: bool,
         fallback_route: str | None = None, model: str | None = None) -> dict:
    """Caller MUST already hold the same SQLite writer tx that will create the dispatch.

    Records all eligible opportunities, including non-trials, so a failed trial
    cannot vanish from the 20-entry denominator. No updates/deletes of prior rows.
    `model` is the gated model the opportunity concerns (None for an ordinary launch): the rolling cap and the
    per-run cap count that model's trials only.
    """
    if not con.in_transaction:
        raise RuntimeError("Hydrogen reservation requires a BEGIN IMMEDIATE dispatch transaction")
    counted = model or MODEL
    before = snapshot(con, counted)
    if experiment:
        used_run = con.execute("SELECT COUNT(*) FROM hydrogen_trial_opportunities WHERE run_id=? "
                               "AND experimental=1 AND canary IS NULL AND COALESCE(model, ?)=?",
                               (run_id, MODEL, counted)).fetchone()[0]
        if used_run >= MAX_PER_RUN:
            experiment = False
            blocked = "one-trial-per-run"
        elif before["cold_start"]:
            experiment = False
            blocked = "cold-start"
        elif before["trial_used"] >= CAP:
            experiment = False
            blocked = "rolling-cap"
        else:
            blocked = None
    else:
        blocked = None
    if blocked and fallback_route:
        selected_route = fallback_route
    event_id = "HO" + uuid.uuid4().hex
    con.execute("INSERT INTO hydrogen_trial_opportunities(id, run_id, task_id, selected_route, experimental, "
                "created_at, model) VALUES (?,?,?,?,?,?,?)", (event_id, run_id, task_id, selected_route,
                                                              int(experiment), now_iso(), model))
    return {"id": event_id, "experimental": experiment, "blocked": blocked, "route": selected_route, "prior": before,
            "after": snapshot(con, counted)}


def trial_refusal(con, run: dict, task: dict, candidate: dict, fallback: dict, config: dict) -> str | None:
    """Additional Hydrogen or Helium gate, after generic probe+quota checks, inside the dispatch transaction."""
    desc = task.get("descriptor") or {}
    size = desc.get("task_size")
    denial = route_refusal(candidate, role="executor", size=size, manual=False,
                           config=config, risk=run.get("risk"), descriptor=desc)
    if denial:
        return denial
    if not run_safe(config, run, task):
        return "risk-or-independent-review"
    from office import executor_slates, route_probe
    if not fallback or fallback.get("status") != "selected" or not fallback.get("candidate"):
        return "no-fallback"
    known = fallback["candidate"]
    if gated_model(known) or known.get("route_status", "available") != "available":
        return f"fallback-must-be-known-working-non-{label(gated_model(candidate) or MODEL).lower()}"
    if executor_slates.benchmark_gate(known, size):
        return "fallback-not-qualified-for-same-size"
    exact = route_probe.status(con, candidate)
    if not exact or exact.get("result") != "pass":
        return "conformance-missing"
    return None
