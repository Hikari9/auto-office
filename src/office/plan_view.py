"""The plan diagram a user approves: lanes, stacking, route preview, checkpoints.

Parallel vs stacked is derived from `depends` (no new plan field): a task with
no dependency is a parallel root off the run base; a task with dependencies
stacks on the last one, which is the branch `dispatch` bases it on. Routes are
a preview; dispatch re-resolves and reports any drift against the preview.

The runtime writes the diagram into PLAN.md between generated markers. The
parser strips that block, so rewriting it never changes the plan's hash.
"""
from __future__ import annotations

import re
from pathlib import Path

from office import adaptive, candidates, contract, convergence, executor_slates, planfile, route_learning, state, task_sizing, visual
from office.util import dumps, loads

# ------------------------------------------------------------------ layout

def layout(tasks: list[dict]) -> dict[str, dict]:
    """Per task: wave (1-based), base (None = run base), and extra dependencies."""
    graph = {t["id"]: list(t.get("depends") or []) for t in tasks}
    waves: dict[str, int] = {}

    def wave(tid: str) -> int:
        if tid not in waves:
            waves[tid] = 1 + max((wave(d) for d in graph.get(tid, []) if d in graph), default=0)
        return waves[tid]

    out = {}
    for t in tasks:
        deps = [d for d in graph[t["id"]] if d in graph]
        out[t["id"]] = {"wave": wave(t["id"]), "base": deps[-1] if deps else None, "needs": deps[:-1]}
    return out


# ------------------------------------------------------------------ route preview

def short_why(disclosure: dict | None) -> str:
    """The deciding clauses of a selection disclosure, without the gate boilerplate."""
    if not disclosure:
        return ""
    parts = []
    for clause in (disclosure.get("reason") or "").split("; "):
        if clause.startswith("cleared the applicable"):
            continue
        m = re.match(r"matched preferred seed #(\d+)", clause)
        if m:
            parts.append(f"preferred seed #{m.group(1)}")
        elif clause.startswith("won the "):
            parts.append(clause.replace("won the ", "best ").replace(" and local-evidence comparison", "/evidence")
                         .replace(" comparison", ""))
        elif clause == "fit within the protected quota reserve":
            parts.append("quota ok")
        elif "quota headroom explicitly unknown" in clause:
            parts.append("quota unknown")
        elif clause:
            parts.append(clause)
    return ", ".join(parts)


def route_label(disclosure: dict | None) -> str:
    if not disclosure:
        return "no route"
    if not disclosure.get("harness"):
        return disclosure.get("triple") or "no route"
    return f"{disclosure.get('harness')}/{disclosure.get('model_id')}@{disclosure.get('effort')}"


def _preview_one(con, config: dict, run: dict, role: str, tid: str, *,
                 task: dict | None = None, wave_load: dict | None = None, pending_explorations: int = 0,
                 quota_snapshot: dict[str, dict] | None = None,
                 quota_event_seen: set[str] | None = None) -> dict:
    try:
        decision = candidates.route_role(con, config, run, role, task_id=tid, wave_load=wave_load,
                                         pending_explorations=pending_explorations,
                                         quota_snapshot=quota_snapshot, quota_event_seen=quota_event_seen)
    except Exception as exc:  # a preview never blocks submit
        return {"route": None, "why": f"preview failed: {exc}"[:160]}
    if decision.get("status") != "selected":
        top = (decision.get("rejected") or [{}])[0]
        why = f"{decision.get('status')}" + (f": {top.get('reason')}" if top.get("reason") else "")
        return {"route": None, "why": why[:160]}
    d = decision["selection_disclosure"]
    out = {"route": route_label(d), "triple": decision.get("selected"), "why": short_why(d)}
    disc = decision.get("discovery")
    if disc and disc.get("intent") in ("probe", "trial"):
        out["discovery"] = {k: disc.get(k) for k in ("intent", "candidate", "fallback")}
    audit = decision.get("routing")
    if audit:
        # #300: the planner's primary + fallbacks over the router's slate.
        choice = {"routes": (task or {}).get("route"), "why": (task or {}).get("route_why")}
        plan = adaptive.apply_planner_choice(audit, choice)
        slate = adaptive.slate_for(audit, plan)
        primary = decision["qualifying_candidates"][plan["primary"]]
        out.update({"route": adaptive.label(primary), "triple": plan["primary"],
                    "why": slate[0]["reason"] if slate else out["why"],
                    "slate": slate, "route_plan": plan, "decision_hash": decision.get("decision_hash"),
                    "_audit": {**audit, "planner": plan, "phase": "plan", "task_id": tid, "role": role}})
    return out


def _dispatched_routes(con, run_id: str, tasks: list[dict]) -> dict[str, str]:
    """Current routes for tasks with active dispatches, keyed by task id."""
    if not tasks:
        return {}
    recorded_tasks = {t["id"]: t for t in state.tasks(con, run_id)}
    routes = {}
    for task in tasks:
        recorded = recorded_tasks.get(task["id"])
        dispatch_id = recorded and recorded.get("current_dispatch_id")
        dispatch = state.get_dispatch(con, dispatch_id) if dispatch_id else None
        if dispatch and dispatch.get("triple"):
            inline = ((loads(recorded.get("route_json"), {}).get("execution_mode") or {}).get("mode") == "inline")
            routes[task["id"]] = task_sizing.INLINE_ROUTE if inline else dispatch["triple"]
    return routes


def _dispatched_trials(con, run_id: str, routes: dict[str, str]) -> dict[str, dict]:
    """The live discovery trial (route and fallback) among the dispatched tasks, keyed by task id."""
    if not routes:
        return {}
    current = {t["id"]: t.get("current_dispatch_id") for t in state.tasks(con, run_id)}
    return {tid: trial for tid in routes if (trial := route_learning.live_trial(con, current.get(tid)))}


def _frontend_fields(run: dict, config: dict, desc: dict, size: str | None, scope: list | None) -> dict:
    """Whether the task counts as frontend, by the rule its executor is routed with. Only S, M and L have a frontend list."""
    if size not in ("S", *executor_slates.FRONTEND_SIZES):
        return {}
    tree = executor_slates.frontend_tree(run)
    heavy, why = executor_slates.frontend_check(desc, scope, tree)
    if tree is None and (run.get("gates") or {}).get("frontend_folders") and desc.get("domain") != "ui":
        why += "; folders not judged, the base commit cannot be read"
    if heavy and not candidates.uses_size_slate(config, run, size):
        why += "; not used, your own executor list for this size applies"
    elif heavy and not candidates.frontend_gemini(run, config):
        why += "; not used, routing.frontend_gemini is off"
    return {"frontend": heavy, "frontend_why": why}


def preview(con, run: dict, tasks: list[dict]) -> dict:
    """Route every executor task and its code reviewer as a non-binding preview."""
    config = state.pinned_config(run)
    code_review = bool((run.get("gates") or {}).get("code_review"))
    lay = layout(tasks)
    from office import fastlane
    fastlane_gate = fastlane.gate(run)
    fastlane_parallel = fastlane.parallel(tasks) if fastlane_gate is not None else False
    roles = ["executor"] + (["code_reviewer"] if code_review else [])
    quota_snapshot = candidates.probe_quota_snapshot(
        con, roles, family_floors=config.get("model_family_floors")) if tasks else {}
    quota_event_seen: set[str] = set()
    dispatched_routes = _dispatched_routes(con, run["id"], tasks)
    dispatched_trials = _dispatched_trials(con, run["id"], dispatched_routes)
    out = {}
    audits = []
    loads: dict[int, dict[str, int]] = {}
    for t in tasks:
        # Soft spread: routes already planned in this wave weigh a little less.
        wave_load = loads.setdefault(lay[t["id"]]["wave"], {})
        explored = sum(1 for a in audits if (a.get("exploration") or {}).get("picked") == (a.get("planner") or {}).get("primary"))
        ex = _preview_one(con, config, run, "executor", t["id"], task=t, wave_load=wave_load,
                          pending_explorations=explored, quota_snapshot=quota_snapshot,
                          quota_event_seen=quota_event_seen)
        if ex.get("triple"):
            wave_load[ex["triple"]] = wave_load.get(ex["triple"], 0) + 1
        if ex.get("_audit"):
            audits.append(ex.pop("_audit"))
        rv = {}
        if code_review:
            rv = _preview_one(con, config, run, "code_reviewer", t["id"], quota_snapshot=quota_snapshot,
                              quota_event_seen=quota_event_seen)
        dispatched_route = dispatched_routes.get(t["id"])
        visual_gate = visual.applicability(con, run, t, [])["status"] in ("required", "probe")
        if contract.is_convergence(run):
            task_gates = ["checks"] if t.get("checks") else []
        else:
            task_gates = (["checks"] if t.get("checks") else []) + (["code review"] if code_review else []) \
                + (["ui review"] if visual_gate else [])
        desc = t.get("descriptor") or {}
        if ((run.get("gates") or {}).get("gear_model_version") == "run-gear-1"
                and (not desc.get("task_size") or not desc.get("profile_version"))):
            sizing = task_sizing.classify({**t, "descriptor": desc}, run_gear=run.get("gear"))
        else:
            sizing = desc or task_sizing.classify(t, run_gear=run.get("gear"))
        mode = task_sizing.execution_mode(task_sizing.execution_gear(run), {**desc, **sizing}, run.get("risk"), task_count=len(tasks),
                                          fastlane=fastlane_gate, parallel=fastlane_parallel)
        out[t["id"]] = {"title": t["title"], "depends": list(t.get("depends") or []), **lay[t["id"]],
                        "task_size": sizing.get("task_size"),
                        "task_size_rationale": sizing.get("task_size_rationale"),
                        "task_size_version": sizing.get("task_size_version"),
                        "profile": sizing.get("profile"), "profile_version": sizing.get("profile_version"),
                        **_frontend_fields(run, config, desc, sizing.get("task_size"), t.get("scope")),
                        "decomposition_recommended": sizing.get("decomposition_recommended", False),
                        **_execution_fields(mode),
                        "preferred_route": ex.get("triple"),
                        "preferred_route_reason": ex.get("why"),
                        "fallback_routes": [dict(s) for s in (ex.get("slate") or [])[1:]],
                        "selected_route": dispatched_route,
                        "route": dispatched_route or ex.get("route"), "dispatched_route": dispatched_route,
                        **({"trial": dispatched_trials[t["id"]]} if t["id"] in dispatched_trials else {}),
                        **({"discovery": ex["discovery"]} if "discovery" in ex else {}),
                        "why": ex.get("why"), "gates": task_gates,
                        "lane": t.get("lane"), "converge": list(t.get("converge") or []),
                        "visual_gate": visual_gate,
                        "review": rv.get("route"), "review_why": rv.get("why"),
                        **{k: ex[k] for k in ("slate", "route_plan", "decision_hash") if k in ex}}
    from office import prs
    frozen = state.current_requirements(con, run["id"])["frozen"]
    s = prs.settings(con, run)
    gear_gates = run.get("gates") or {}
    return {"tasks": out, "run_gear": run.get("gear"),
            "run_gear_rationale": gear_gates.get("run_gear_rationale"),
            "effective_gates": {k: gear_gates.get(k) for k in
                                ("plan_review", "code_review", "visual", "dedicated_planner", "review_floor",
                                 "review_contract", "convergence_max_rounds")},
            "gear_model_version": gear_gates.get("gear_model_version", "legacy-pinned"),
            "run_gear_recommendation": gear_gates.get("run_gear_recommendation"),
            "tasks_version": run.get("plan_version"),
            "end_state": frozen.get("end_state") or "ask", "deploy": frozen.get("deploy") or {},
            "prs": {k: s.get(k) for k in ("enabled", "reason", "base_branch", "merge_method")}, "_audits": audits}


def store(con, run: dict, version: int, pv: dict) -> None:
    """Store the diagram and, for each adaptive route plan, its full audit record. Caller holds the tx."""
    for audit in pv.pop("_audits", None) or []:
        audit_id = record_audit(con, run, audit, plan_version=version)
        task = (pv.get("tasks") or {}).get(audit["task_id"])
        if task is not None:
            task["audit_id"] = audit_id
    con.execute("UPDATE plans SET preview_json=? WHERE run_id=? AND version=?", (dumps(pv), run["id"], version))


def record_audit(con, run: dict, audit: dict, *, plan_version: int | None, dispatched: str | None = None,
                 explored: bool | None = None) -> str:
    """Append one routing audit row (`route_audit`): the complete decision, for inspect and replay."""
    import uuid

    from office import route_learning
    from office.util import now_iso
    route_learning.ensure_schema(con)
    audit_id = "RA" + uuid.uuid4().hex[:12]
    plan = audit.get("planner") or {}
    primary = plan.get("primary") or ((audit.get("slate") or [{}])[0]).get("route")
    con.execute("INSERT INTO route_audit(id, run_id, task_id, role, phase, plan_version, decision_hash, policy_version, "
                "learner_version, seed, primary_route, dispatched_route, explored, disclosure_json, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (audit_id, run["id"], audit.get("task_id"), audit.get("role"), audit.get("phase", "plan"), plan_version,
                 audit.get("decision_hash"), audit.get("policy_version"), audit.get("learner_version"),
                 (audit.get("clincher") or {}).get("seed"), primary, dispatched,
                 int(explored if explored is not None
                     else bool((audit.get("exploration") or {}).get("picked")) and primary == audit["exploration"]["picked"]),
                 dumps(audit), now_iso()))
    # Existing routing path doubles as the retention schedule: at most one small batch a minute.
    route_learning.maybe_compact_route_audit(con)
    return audit_id


def _execution_fields(mode: dict) -> dict:
    """The diagram's view of a task's execution mode: who owns it, why, the estimated savings, the outcome."""
    return {"execution_mode": mode.get("mode"), "execution_owner": mode.get("owner"),
            "execution_reason": mode.get("why"), "estimated_savings": mode.get("estimated_savings"),
            "execution_outcome": (mode.get("outcome") or {}).get("status")}


def execution_line(mode: dict) -> str:
    """One line for a dispatch receipt or the diagram: owner, reasoning, estimated savings and outcome."""
    savings = mode.get("estimated_savings")
    return (f"{mode.get('mode') or 'delegated'} (owner {mode.get('owner') or 'executor'}): "
            f"{mode.get('why') or 'dedicated executor default'}"
            + (f"; estimated savings {task_sizing.number(savings['savings'])} {savings['unit']}" if savings else "")
            + (f"; outcome {mode['outcome']['status']}" if mode.get("outcome") else ""))


def stored(con, run_id: str, version: int) -> dict | None:
    """The diagram as the plan stored it."""
    row = con.execute("SELECT preview_json FROM plans WHERE run_id=? AND version=?", (run_id, version)).fetchone()
    return loads(row["preview_json"], None) if row else None


def load(con, run_id: str, version: int) -> dict | None:
    """The stored diagram, with each dispatched task's recorded execution mode and outcome laid over the
    planned preview: the plan predicts who will execute a task, the task records who did and how it went."""
    pv = stored(con, run_id, version)
    for task in state.tasks(con, run_id) if pv else ():
        mode = loads(task.get("route_json"), {}).get("execution_mode")
        entry = pv["tasks"].get(task["id"])
        if entry is not None and isinstance(mode, dict) and mode.get("mode"):
            entry.update(_execution_fields(mode))
            if mode["mode"] == "inline" and task.get("current_dispatch_id"):
                entry.update(dispatched_route=task_sizing.INLINE_ROUTE, selected_route=task_sizing.INLINE_ROUTE,
                             route=task_sizing.INLINE_ROUTE)
    return pv


# ------------------------------------------------------------------ render

def _where(entry: dict) -> str:
    if entry["base"] is None:
        return "off base"
    extra = f" (+ needs {', '.join(entry['needs'])})" if entry["needs"] else ""
    return f"stacked on {entry['base']}{extra}"


def checkpoints(run: dict, pv: dict) -> str:
    tasks = pv["tasks"]
    waves: dict[int, list[str]] = {}
    for tid, task in tasks.items():
        waves.setdefault(task["wave"], []).append(tid)
    task_steps = []
    for wave in sorted(waves):
        ids = sorted(waves[wave], key=convergence._tid_key)
        parallel = " | ".join(_accepted(tid, tasks[tid]) for tid in ids)
        task_steps.append(f"wave {wave} {{{parallel}}}")

    if contract.is_convergence(run):
        review_steps = _convergence_checkpoints(tasks, code_review=bool((run.get("gates") or {}).get("code_review")))
    else:
        review_steps = ["integration review"]
    return " -> ".join([*task_steps, *review_steps, *landing_chain(pv)])


def _accepted(tid: str, task: dict) -> str:
    gates = task.get("gates") or []
    suffix = f" [{', '.join(gates)}]" if gates else ""
    return f"{tid} accepted{suffix}"


def _convergence_checkpoints(tasks: dict[str, dict], *, code_review: bool) -> list[str]:
    """List the convergence and visual reviews for each connected ownership lane."""
    lanes = convergence.group_planned_tasks(
        [{"id": tid, "depends": task.get("depends"), "lane": task.get("lane")}
         for tid, task in tasks.items()])
    checkpoints = []
    lane_by_converge: dict[str, list[str]] = {}
    for lane in lanes:
        tids = lane["tasks"]
        names = lane["lane_names"]
        lane_id = lane["id"]
        label = f"lane {names[0]}" if names else f"lane {', '.join(tids)}"
        if code_review:
            checkpoints.append(f"{label} convergence review")
        if any(tasks[tid].get("visual_gate") for tid in tids):
            checkpoints.append(f"{label} visual review")
        for tid in tids:
            for name in tasks[tid].get("converge") or []:
                lane_by_converge.setdefault(name, []).append(lane_id)
    if code_review:
        for name, lane_ids in sorted(lane_by_converge.items()):
            if len(set(lane_ids)) > 1:
                checkpoints.append(f"shared-scope {name} review")
    return checkpoints


def landing_chain(pv: dict) -> list[str]:
    """What happens after the integration review, per the user's end state."""
    p, end, deploy = pv.get("prs") or {}, pv.get("end_state") or "ask", pv.get("deploy") or {}
    if not p.get("enabled"):
        tail = ["handoff PR (task PRs off: " + (p.get("reason") or "unknown") + ")"]
        return tail + (["merge/deploy need task PRs"] if end in ("merge", "e2e") else [])
    verify = [f"verify `{deploy['verify']}`"] if deploy.get("verify") else []
    merge = f"merge PRs bottom-up into {p.get('base_branch')} ({p.get('merge_method')})"
    return {"ask": ["PRs ready", "ask: merge / preview / e2e / stop"],
            "preview": ["PRs ready", f"deploy preview `{deploy.get('preview')}`", *verify, "PRs left open"],
            "merge": ["PRs ready", merge, "closeout"],
            "e2e": ["PRs ready", merge, f"deploy prod `{deploy.get('prod')}`", *verify, "closeout"]}[end]


LANE_REVIEW_PREVIEW_NOTE = " [lane convergence preview, not per-task review]"


def render(run: dict, version: int, pv: dict) -> list[str]:
    tasks = pv["tasks"]
    waves = sorted({e["wave"] for e in tasks.values()})
    width = max((len(f"{t}  {e['title']}") for t, e in tasks.items()), default=0)
    width = min(max(width, 20), 44)
    route_w = max((len(_display_route(e)) for e in tasks.values()), default=8)
    lines = [f"plan p{version} diagram (routes are previews until dispatched; actual route shown after dispatch)", ""]
    if pv.get("run_gear"):
        lines += [*run_dispatch_lines(pv["run_gear"], pv.get("run_gear_rationale"), pv.get("effective_gates"),
                                      pv.get("run_gear_recommendation")), ""]
    for w in waves:
        ids = [t for t, e in tasks.items() if e["wave"] == w]
        lines.append(f"wave {w}" + (f"  ({' | '.join(ids)} in parallel)" if len(ids) > 1 else ""))
        for tid in ids:
            e = tasks[tid]
            head = f"{tid}  {e['title']}"
            head = head if len(head) <= width else head[: width - 1] + "~"
            if e.get("dispatched_route"):
                lines.append(f"  {head:<{width}}  {_display_route(e):<{route_w}}  {_where(e)}")
            elif e.get("slate") is not None:
                lines.append(f"  {head:<{width}}  {_where(e)}")
                lines.extend(adaptive.render_slate(e["slate"], indent="      ", notes=_slate_notes(e)))
            else:
                lines.append(f"  {head:<{width}}  {_display_route(e):<{route_w}}  {_where(e)}")
                if e.get("why"):
                    lines.append(f"  {'':<{width}}  why: {e['why']}")
            if e.get("task_size"):
                lines.append(f"  {'':<{width}}  size: {e['task_size']} | {e.get('task_size_rationale') or 'unclassified'}")
                if "frontend" in e:
                    lines.append(f"  {'':<{width}}  frontend: {'yes' if e['frontend'] else 'no'} ({e['frontend_why']})")
                lines.append(f"  {'':<{width}}  profile: {e.get('profile') or 'balanced'} "
                             f"({e.get('profile_version') or 'legacy'})")
                lines.append(f"  {'':<{width}}  execution: " + execution_line(_entry_mode(e)))
                if e.get("decomposition_recommended"):
                    lines.append(f"  {'':<{width}}  XL subtask: evaluate decomposition before execution")
                if e.get("selected_route"):
                    lines.append(f"  {'':<{width}}  ACTUAL DISPATCH: {e['selected_route']}")
                elif e.get("preferred_route"):
                    lines.append(f"  {'':<{width}}  preferred (preview only): {e['preferred_route']}")
            if e.get("review"):
                why = f" ({e['review_why']})" if e.get("review_why") else ""
                note = LANE_REVIEW_PREVIEW_NOTE if contract.is_convergence(run) else ""
                lines.append(f"  {'':<{width}}  review: {e['review']}{why}{note}")
        lines.append("")
    lines.append(f"checkpoints: {checkpoints(run, pv)}")
    lines.append(f"end state: {pv.get('end_state') or 'ask'}")
    return lines


def task_wave(con, run: dict, tid: str | None) -> int | None:
    """The wave the current plan places a task in (None when no preview is stored)."""
    pv = stored(con, run["id"], run["plan_version"]) if tid and run.get("plan_version") else None
    return ((pv or {}).get("tasks") or {}).get(tid, {}).get("wave")


def run_dispatch_lines(gear: str, rationale: str | None, gates: dict | None, recommendation: dict | None = None) -> list[str]:
    """The run gear, why it was pinned, and the gates it funds: shown with every plan diagram and wave dispatch."""
    gates = gates or {}
    lines = [f"RUN DISPATCH gear {gear}", f"  why: {rationale or 'legacy pinned run; no new gear fit applied'}"]
    if recommendation:
        lines.append(f"  planner recommends gear {recommendation['gear']} (advisory; pinned gear stays {gear}): "
                     f"{recommendation['why']}")
    lines.append("  funded gates: " + ", ".join(
        f"{name}={'yes' if gates.get(field) else 'no'}" for name, field in
        (("plan review", "plan_review"), ("convergence", "code_review"),
         ("browser", "visual"), ("dedicated planner", "dedicated_planner"))))
    return lines


def _entry_mode(entry: dict) -> dict:
    return {"mode": entry.get("execution_mode"), "owner": entry.get("execution_owner"),
            "why": entry.get("execution_reason"), "estimated_savings": entry.get("estimated_savings"),
            "outcome": {"status": entry["execution_outcome"]} if entry.get("execution_outcome") else None}


def _slate_notes(entry: dict) -> list[str]:
    plan = entry.get("route_plan") or {}
    notes = []
    if plan.get("chooser") == "planner":
        notes.append("planner choice" + (", departs from ranking" if plan.get("departs_from_ranking") else ""))
    if plan.get("planner_error"):
        notes.append(f"planner route ignored: {plan['planner_error']}")
    if plan.get("planner_notice"):
        notes.append(plan["planner_notice"])
    disc = entry.get("discovery") or {}
    if disc.get("intent") == "trial":
        notes.append(f"trial route {disc.get('candidate')}, fallback {disc.get('fallback')}")
    elif disc.get("intent") == "probe":
        notes.append(f"probe candidate {disc.get('candidate')}: a trial only if a fresh exact probe passes, "
                     f"fallback {disc.get('fallback')}")
    return notes


def _display_route(entry: dict) -> str:
    route, trial, disc = entry.get("dispatched_route"), entry.get("trial"), entry.get("discovery") or {}
    if route:
        return f"dispatched: {route}" + (f" (trial, fallback {trial['fallback'] or 'none'})" if trial else "")
    label = entry.get("route") or "no route"
    return f"{label} (trial, fallback {disc.get('fallback')})" if disc.get("intent") == "trial" else label


def diff(prev: dict | None, cur: dict, prev_version: int, *, run: dict | None = None) -> list[str]:
    """What changed against the previous plan version's diagram."""
    if not prev:
        return []
    a, b = prev.get("tasks") or {}, cur["tasks"]
    out = []
    for tid in b:
        if tid not in a:
            out.append(f"{tid} added: {b[tid]['title']} ({b[tid]['route'] or 'no route'}, {_where(b[tid])})")
            continue
        x, y = a[tid], b[tid]
        if x.get("title") != y["title"]:
            out.append(f"{tid} title: {x.get('title')} -> {y['title']}")
        if (x.get("base"), x.get("needs")) != (y["base"], y["needs"]):
            out.append(f"{tid} {_where(x)} -> {_where(y)}")
        if not y.get("dispatched_route") and x.get("route") != y["route"]:
            out.append(f"{tid} route: {x.get('route') or 'no route'} -> {y['route'] or 'no route'}"
                       + (f" ({y['why']})" if y.get("why") else ""))
        if x.get("task_size") != y.get("task_size"):
            out.append(f"{tid} size: {x.get('task_size') or 'unknown'} -> {y.get('task_size') or 'unknown'} "
                       f"({y.get('task_size_rationale') or 'new evidence'})")
        if x.get("execution_mode") != y.get("execution_mode"):
            out.append(f"{tid} execution: {x.get('execution_mode') or 'unknown'} -> {y.get('execution_mode') or 'unknown'} "
                       f"({y.get('execution_reason') or 'new evidence'})")
        if x.get("profile") != y.get("profile"):
            out.append(f"{tid} profile: {x.get('profile') or 'unknown'} -> {y.get('profile') or 'unknown'}")
        if x.get("review") != y.get("review"):
            why = f" ({y['review_why']})" if y.get("review_why") else ""
            note = LANE_REVIEW_PREVIEW_NOTE if contract.is_convergence(run) else ""
            out.append(f"{tid} review: {x.get('review') or 'none'} -> {y.get('review') or 'none'}{why}{note}")
    out += [f"{tid} removed" for tid in a if tid not in b]
    if not out:
        return [f"diagram unchanged from p{prev_version}"]
    return [f"changes vs p{prev_version}:"] + [f"  {line}" for line in out]


def write_into(plan_path: Path, version: int, lines: list[str]) -> None:
    """Replace the generated diagram block at the end of PLAN.md."""
    try:
        text = planfile.strip_generated(plan_path.read_text(encoding="utf-8"))
        block = [f"{planfile.DIAGRAM_BEGIN} p{version} (generated by office; edits here are ignored) -->", "```text", *lines, "```", planfile.DIAGRAM_END]
        plan_path.write_text(text.rstrip("\n") + "\n\n" + "\n".join(block) + "\n", encoding="utf-8")
    except OSError:
        pass  # the diagram in PLAN.md is a convenience; submit output carries it too


def drift(con, run: dict, tid: str, decision: dict) -> str | None:
    """One line when dispatch picked a different route than the approved preview."""
    pv = load(con, run["id"], run["plan_version"]) if run.get("plan_version") else None
    planned = ((pv or {}).get("tasks") or {}).get(tid, {}).get("route")
    now = route_label(decision.get("selection_disclosure"))
    if not planned or planned == now:
        return None
    why = decision.get("route_note") or short_why(decision.get("selection_disclosure"))
    return f"{tid} route differs from the plan preview: {planned} -> {now}" + (f" ({why})" if why else "")
