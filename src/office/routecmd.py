"""User-facing role policy inspection/edits. No running Office run is required (#837).

Writes the *user* config only; never writes repo policy or mutable trust acts.
A user dispatch override is separately authenticated at dispatch time and is not
created by setting a persistent role rule.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from office import (
    adapters, candidates, config as cfg, configcmd, db, executor_slates, harness_preference, hydrogen_trials, model_lineages,
    paths, route_policy, route_probe, scoring, storage_rules,
)
from office.result import Result


def _require_route(spec: str | None, *, wildcard: bool) -> None:
    if not isinstance(spec, str) or not spec.strip():
        raise configcmd._usage("route is required: harness/model@effort or harness@major/model@effort")
    if not (route_policy._valid_spec(spec) or route_policy._canonical_spec(spec)):
        raise configcmd._usage(f"invalid route: {spec!r}")
    if not route_policy._is_exact_spec(spec) and not wildcard:
        raise configcmd._usage("broad route requires explicit --wildcard")


def _require_family_spelling(spec: str, role: str, action: str) -> None:
    """Refuse a "latest" route that is not an accepted family rule, so it is never stored as an exact route.

    A model the catalog really has keeps its name, whatever it ends in."""
    model, _, effort = spec.rsplit("/", 1)[-1].partition("@")
    if effort != "latest" and not model.lower().endswith("-latest"):
        return
    if not route_policy.family_spec(spec):
        if effort != "latest" and any(model in (r.get("model_id"), r.get("invocation_model_id"))
                                      for r in candidates.catalog_rows()):
            return
        aliases = model_lineages.alias_lineages()
        raise configcmd._usage(f"invalid route: {spec!r}; to follow the newest released generation write "
                               "<harness>/<alias>-latest@<effort>, e.g. claude/opus-latest@low or codex/luna-latest@high "
                               f"(aliases: {', '.join(sorted(aliases))})")
    if why := route_policy.family_refusal(role, spec, action):
        raise configcmd._usage(f"{spec!r} for {role}: {why}")


def _canonicalize(spec: str) -> str:
    """Pin known short aliases to one concrete harness-major/model/effort identity.

    Unknown exact invocations are kept as written so a user can provision policy
    before a new route enters the catalog; no guessed provider/lineage is used.
    """
    if route_policy._canonical_spec(spec) or not route_policy._is_exact_spec(spec) or route_policy.family_spec(spec):
        return spec  # a family rule is stored as written
    harness, name_effort = spec.split("/", 1)
    model, effort = name_effort.split("@", 1)
    sources = adapters.load_sources()
    if harness not in sources:
        return spec
    matches = [r for r in candidates.catalog_rows() if r.get("invocation_harness") == harness
               and r.get("effort") == effort
               and model in (r.get("model_id"), r.get("invocation_model_id"))]
    identities = {r.get("alias_resolved_to") or r.get("model_id") for r in matches}
    if len(identities) != 1:
        return spec  # ambiguous or future route: never guess which model the user intended
    version = adapters.route_version(harness, sources[harness][0], sources)
    major = scoring.harness_major(version)
    target = next(iter(identities))
    # The sandbox or a first install may not have a harness executable. Never
    # fabricate its version or write an invalid `@unknown` canonical identity.
    return f"{harness}@{major}/{target}@{effort}" if major.isdigit() else f"{harness}/{target}@{effort}"


def _dispatch_view(row: dict, state: dict, installed: bool = True, has_profile: bool = True, *,
                   candidate: dict | None = None, role: str = "executor", size: str | None = None,
                   config: dict | None = None, probe: dict | None = None,
                   canary: dict | None = None, stale: dict | None = None) -> tuple[bool | None, str]:
    """(dispatches, why) for one catalog route under one role, including the Hydrogen and Helium exception."""
    if model := hydrogen_trials.gated_model(candidate or row):
        name = hydrogen_trials.label(model)
        candidate = candidate or {**row, "harness": row.get("invocation_harness")}
        scope = ("executes XS-L tasks and reviews code and plans (@high) and visuals (@low) only as the exact "
                 f"user-allowed agy/{model} route for that role; never XL; " if model == hydrogen_trials.MODEL else
                 "executes XS-L tasks (low, medium and high, never xhigh or XL) and reviews code and plans (@high) "
                 f"and visuals (@low) only as the exact user-allowed agy/{model} route for that role; "
                 "never a planner, worker or other reviewer; ")
        rules = (f"{name} {scope}"
                 "automatic effort per size (XS/low, S/medium, M/high, none for L); "
                 "automatic only for bounded, reversible, low-risk S/M tasks when routing.hydrogen_trials.enabled "
                 "is true, at most 3 per rolling 20 and one per run (counted per model); "
                 "a manual --as takes any effort for XS-L; "
                 "manual --as and the automatic canary "
                 "both require a fresh exact conformance probe pass; an exact user allow of the route skips the "
                 "canary limits (enabled flag, S/M, risk) but still needs that pass")
        if canary and canary.get("budget"):
            # #1168: the S canary prefers the user-allowed agy/<model>@medium route until its budget is spent.
            rules += ("; S canary complete " if canary.get("complete") else "; S canary ") + \
                f"{canary['spent']}/{canary['budget']}" + (", ordinary scoring again" if canary.get("complete") else
                                                           " (prefers the user-allowed S route, one per run)")
        # Synthetic risk/descriptor are hypothetical, for display only.
        allowed = hydrogen_trials.user_allowed(state)
        if size or role != "executor":
            refusal = hydrogen_trials.route_refusal(
                candidate, role=role, size=size, manual=False, user_allowed=allowed, config=config,
                risk={"size_class": size, "blast_radius": "local"},
                descriptor={"task_size": size, "bounds": "bounded", "domain": "repo"})
        else:
            refusal = ("depends on task size; automatic canary disabled"
                       if not hydrogen_trials.settings(config)["enabled"] else "depends on task size")
        if state["state"] == "deny":
            refusal = f"denied by {state['source']}"
        elif not installed:
            refusal = f"{candidate.get('harness')} is not installed here"
        elif not has_profile:
            refusal = f"{candidate.get('harness')} has no launch profile for this role"
        proof = "" if probe and probe.get("result") == "pass" else "; cannot dispatch until a fresh exact probe passes"
        if proof and stale:
            proof += ": " + route_probe.stale_text(stale, candidate)
        if refusal is None and allowed and role in hydrogen_trials.REVIEW_ROLES:
            # H3, H5, visual: the exact user-allowed route is a voting reviewer, never a canary trial.
            kind = {"code_reviewer": "code", "plan_reviewer": "plan", "visual_reviewer": "visual"}[role]
            if not proof:
                return True, f"user allow; exact probe passed; a voting {kind} reviewer; " + rules
            return False, f"user allow as a {kind} reviewer; {rules}{proof}"
        if refusal is None and allowed and size:
            if not proof:
                return True, ("user allow; exact probe passed; a normal executor route for this size, "
                              "outside the automatic canary limits; " + rules)
            return False, f"user allow; {rules}{proof}"
        if refusal is None and not proof:
            return None, ("can dispatch as an automatic canary trial on eligible bounded, reversible, low-risk S/M tasks, "
                          "within 3 per rolling 20 and 1 per run, after a cold start of 19 recorded opportunities; " + rules)
        if refusal is None:
            refusal = f"automatic {name} requires a bounded, reversible, low-risk S/M task"
        return False, f"{refusal}; {rules}{proof}"
    if state["state"] == "deny":
        return False, f"denied by {state['source']}"
    if not installed:
        return False, f"{row.get('invocation_harness')} is not installed here"
    if not has_profile:
        return False, f"{row.get('invocation_harness')} has no launch profile for this role"
    if row.get("dispatchable") is False:
        if state["state"] == "allow":
            was = "your catalog overlay disabled it" if row.get("user_disabled") else "its catalog row is not dispatchable"
            return True, f"your allow overrides this ({was})" + _stale_note(candidate, probe, stale)
        was = "your catalog overlay disables it" if row.get("user_disabled") else "its catalog row is not dispatchable"
        return False, f"{was}; `office route allow` makes it dispatch"
    return True, "ready" + _stale_note(candidate, probe, stale)


def _is_probed_gemini(c: dict) -> bool:
    """An agy Hydrogen, Helium or Neon route: the exact-probe models office doctor reports stale passes for (#1414)."""
    from office import doctor
    return c.get("harness") == "agy" and c.get("model_id") in doctor.GEMINI_PROBED_MODELS


def _stale_note(candidate: dict | None, probe: dict | None, stale: dict | None) -> str:
    """Neon's dispatch verdict does not depend on a probe here; name a stale last pass and the re-probe command anyway."""
    if not (candidate and stale) or (probe and probe.get("result") == "pass"):
        return ""
    return "; " + route_probe.stale_text(stale, candidate)


def _by_size(cand: dict, role: str, policies: list[dict], unsized: dict) -> dict | None:
    """Each task size's (state, source) when any size differs from the unsized verdict, else None (#1099)."""
    by_size = {s: route_policy.effective_role_state(cand, role, policies, s) for s in route_policy.SIZES}
    if all((v["state"], v["source"]) == (unsized["state"], unsized["source"]) for v in by_size.values()):
        return None
    return {s: {"state": v["state"], "source": v["source"]} for s, v in by_size.items()}


def _by_size_text(by_size: dict) -> str:
    """`deny XS,S,M (shipped), allow L (shipped)`: sizes that share a state and source are grouped."""
    groups: dict[tuple[str, str], list[str]] = {}
    for size, verdict in by_size.items():
        groups.setdefault((verdict["state"], verdict["source"]), []).append(size)
    return ", ".join(f"{state} {','.join(sizes)} ({source})" for (state, source), sizes in groups.items())


def _slate_entry(row: dict, role: str) -> str:
    """One slate or seed rung as harness/model@effort, with what a conditional rung needs to dispatch."""
    harness = row.get("harness") or "*"
    route = f"{harness}/{row['model_id']}" + (f"@{row['effort']}" if row.get("effort") else "")
    if not row.get("conditional"):
        return route
    if model := next((m for m in hydrogen_trials.GATED_MODELS if m in route), None):
        gate = (f"the user's exact allow: office route allow {route} --role {role}"
                if role in hydrogen_trials.REVIEW_ROLES
                else f"the {hydrogen_trials.label(model)} gate (hydrogen_trials)")
        return f"{route} (conditional, not dispatching without {gate})"
    return f"{route} (conditional)"


def _frontend_text(size: str) -> str:
    """What a frontend-heavy task of the size does instead (#1852); empty where nothing changes."""
    if rows := (executor_slates.POLICY.get("executor_frontend") or {}).get(size):
        return "; a frontend-heavy task uses " + " > ".join(f"{r['rung']} {_slate_entry(r, 'executor')}" for r in rows)
    return "; a frontend-heavy task moves its agy gemini-* rung to rung 1 for that task only" if size == "S" else ""


def _slate_view(roles: tuple[str, ...], cfg_effective: dict, size: str | None) -> tuple[list[str], dict]:
    """Executor slates in rung order per size, and each reviewer role's preferred_seed order (AA v5)."""
    lines, data = [], {"executor_slates": {}, "preferred_seed": {}}
    if "executor" in roles:
        for s in ([size] if size else list(route_policy.SIZES)):
            rows = executor_slates.POLICY["executor_preferred"].get(s, ())
            data["executor_slates"][s] = [{"rung": row.get("rung"), "route": _slate_entry({**row, "conditional": False}, "executor"),
                                           "conditional": bool(row.get("conditional"))} for row in rows]
            if rows:
                lines.append(f"  executor slate {s}: " + " > ".join(
                    f"{row.get('rung')} {_slate_entry(row, 'executor')}" for row in rows)
                    + _frontend_text(s))
    for r in roles:
        if r in ("executor", "worker"):
            continue
        seed = candidates.role_policy(cfg_effective, r).get("preferred_seed") or []
        if seed:
            data["preferred_seed"][r] = [_slate_entry({**row, "conditional": False}, r) for row in seed]
            lines.append(f"  {r} preferred_seed: " + " > ".join(_slate_entry(row, r) for row in seed))
    return lines, data


def _floor_pass_note(cand: dict, floor: dict | None) -> str | None:
    """What to say for a route that clears its role's benchmark floor only through the shipped newest-generation pass."""
    if scoring.evaluate_capability_floor(cand, floor)[0]:
        return None
    named = route_policy.newest_generation_pass(cand, floor)
    return f"ready: passes the benchmark floor as the newest {named} (shipped floor pass)" if named else None


def _family_rules(role: str, user: dict, rows: list[dict]) -> list[dict]:
    """Each family rule of `role` with the route it means now and what that route does, from the evaluated rows."""
    out = []
    for rule in user.get("role_rules", ()):
        parts = rule.get("role") == role and route_policy.family_spec(rule.get("route"))
        if not parts:
            continue
        harness, lineage, effort = parts
        model = route_policy.newest_model(lineage, harness, effort)
        route = f"{harness}/{model}@{effort}" if model else None
        row = next((x for x in rows if x["role"] == role and x["route"] == route), None)
        if not row:
            text = f"no route now: {harness} serves no released {lineage} generation at @{effort}"
        else:
            does = ("dispatches" if row["dispatches"] else "does not dispatch") + f" ({row['dispatch_reason']})"
            text = f"now {route}: {row['state']} ({row['source']}) -> {does}"
        out.append({"role": role, "rule": rule["route"], "source": user["sources"].get("role_rules") or "user",
                    "resolves_to": route if row else None, "state": row and row["state"],
                    "dispatches": bool(row and row["dispatches"]), "text": text,
                    **({"sizes": list(rule["sizes"])} if "sizes" in rule else {})})
    return out


def policy(*, role: str | None = None, effective: bool = False, size: str | None = None) -> Result:
    if size and size not in route_policy.SIZES:
        raise configcmd._usage(f"unknown task size {size!r} (known: {', '.join(route_policy.SIZES)})")
    if role and role not in route_policy.POLICY_ROLES:
        raise configcmd._usage(f"unknown routing role {role!r}")
    cfg_effective, _ = cfg.resolve(configcmd._repo_root(Path.cwd()))
    p = route_policy.user_policy(cfg_effective)
    sources = adapters.load_sources()
    roles = (role,) if role else tuple(sorted(route_policy.POLICY_ROLES))
    show_rows = role is not None or effective
    output = []
    families: list[dict] = []
    lines = ["effective role routing policy (#845): an allowed route dispatches with no proof or qualification gate, "
             "except Hydrogen, which also needs a fresh exact probe; automatic executor picks still pass "
             "role and size floors (#1555); "
             "a runtime failure is logged and falls back to the next eligible route:"]
    lines.append(f"  for task size {size}" if size else
                 "  task size unknown: size-scoped rules do not apply (use --size XS|S|M|L|XL)")
    unknown_versions = set()
    con = None
    probe_db_checked = False
    for r in roles:
        count = {"allow": 0, "neutral": 0, "deny": 0}
        kind = candidates.KIND_FOR_ROLE.get(r, "worker")
        # An exact entry of the role's preferred_seed is an allow too (#845), exactly as candidate building reads it.
        seed = route_policy.preferred_seed_policy(r, candidates.role_policy(cfg_effective, r).get("preferred_seed"))
        dispatching = 0
        role_lines = []
        for row in candidates.catalog_rows():
            harness = row.get("invocation_harness")
            if harness not in sources or not row.get("model_id") or not row.get("effort"):
                continue
            adapter = sources[harness][0]
            version = adapters.route_version(harness, adapter, sources)
            if not scoring.harness_major(version).isdigit():
                unknown_versions.add(harness)
            c = {"harness": harness, "harness_version": version,
                 "model_id": row["model_id"], "invocation_model_id": row.get("invocation_model_id"),
                 "alias_resolved_to": row.get("alias_resolved_to"), "effort": row["effort"]}
            state = route_policy.effective_role_state(c, r, [seed, p], size)
            probe = stale = None
            if hydrogen_trials.gated_model(c) or _is_probed_gemini(c):
                if not probe_db_checked:
                    probe_db_checked = True
                    try:
                        con = db.connect_readonly(timeout=5)
                    except sqlite3.OperationalError:
                        pass
                if con is not None:
                    try:
                        probe = route_probe.status(con, c, adapter=adapter)
                        stale = None if probe else route_probe.stale_pass(con, c, adapter=adapter)
                    except sqlite3.DatabaseError:
                        pass  # Missing or unreadable probe evidence cannot qualify the route.
            canary = None
            if (gated := hydrogen_trials.gated_model(c)) and con is not None:
                try:
                    canary = hydrogen_trials.canary_progress(
                        con, hydrogen_trials.settings(cfg_effective)["canary_tasks"], gated)
                except sqlite3.DatabaseError:
                    canary = None  # an older read-only runs.db without the canary column
            dispatches, why = _dispatch_view(row, state, adapters.installed(adapter), bool(adapters.profile_for(
                                                 adapter, kind, row.get("invocation_model_id") or row["model_id"], row["effort"])),
                                             candidate=c, role=r, size=size, config=cfg_effective, probe=probe,
                                             canary=canary, stale=stale)
            if dispatches is True and r in route_policy.REVIEWER_ROLES and state["source"] in ("shipped", "default", "preferred_seed"):
                why = _floor_pass_note({**row, **c}, candidates.role_policy(cfg_effective, r).get("floor")) or why
            result = {"role": r, "route": f"{harness}/{row['model_id']}" + (f"@{row['effort']}" if row.get("effort") else ""),
                      "state": state["state"], "source": state["source"],
                      "technical_dispatchable": row.get("dispatchable") is not False,
                      "dispatches": dispatches, "dispatch_reason": why}
            by_size = None if size else _by_size(c, r, [seed, p], state)
            if by_size:
                result["by_size"] = by_size
            output.append(result)
            count[state["state"]] += 1
            dispatching += dispatches is True
            role_lines.append(f"  {result['route']}: {state['state']} ({state['source']}) -> "
                              + ("conditionally dispatches" if dispatches is None else
                                 "dispatches" if dispatches else "does not dispatch") + f" ({why})"
                              + (" at an unknown size" if by_size else "")
                              + (f"; by size: {_by_size_text(by_size)}" if by_size else ""))
        lines.append(f"  {r}: {dispatching} dispatch; allow {count['allow']}, neutral {count['neutral']}, deny {count['deny']}")
        for found in _family_rules(r, p, output):
            families.append(found)
            lines.append(f"  {r}: family rule {found['rule']} ({found['source']}"
                         + (f", sizes {','.join(found['sizes'])}" if found.get("sizes") else "") + f") -> {found['text']}")
        if show_rows:
            lines += role_lines
    if con is not None:
        con.close()
    slate_data = {}
    if show_rows:
        slate_lines, slate_data = _slate_view(roles, cfg_effective, size)
        lines += slate_lines
    rows = candidates.catalog_rows()
    for r in roles:
        seed = route_policy.preferred_seed_policy(r, candidates.role_policy(cfg_effective, r).get("preferred_seed"))
        for spec in route_policy.allow_specs(r, [seed, p]):
            harness, model, effort = route_policy.spec_parts(spec)
            if model and not any(row.get("invocation_harness") == harness
                                 and model in (row.get("model_id"), row.get("invocation_model_id"))
                                 and (not effort or row.get("effort") == effort) for row in rows):
                lines.append(f"  {r}: {spec}: allow -> does not dispatch (the catalog has no such route; office model add)")
    pref_data = {}
    if prefs := harness_preference.settings(cfg_effective):
        scoped = harness_preference.roles(cfg_effective)
        pref_data = {"harness_preference": {"weights": prefs, "roles": scoped}}
        lines.append("harness preference: " + "; ".join(
            f"{scope} " + ", ".join(f"{h}={w:g}" for h, w in weights.items()) for scope, weights in prefs.items())
            + f" for {', '.join(scoped) if scoped is not None else 'every role'}"
            + " (one seeded draw per run and task among routes that pass every gate; the other harness is the fallback)")
    if not show_rows:
        lines.append("use --role <role> or --effective to list every route and what it does")
    if unknown_versions:
        lines.append("warning: harness major unknown for " + ", ".join(sorted(unknown_versions))
                     + "; exact shipped major-scoped allowances cannot be resolved until installed/probed")
    legacy = [d for d in p["denied"] if isinstance(d, str)]
    if legacy:
        lines.append(f"legacy global denied_models ({len(legacy)}): " + ", ".join(legacy)
                     + " (a role allow overrides one; `office route migrate --apply` turns them into editable role rules)")
    from office import user_catalog
    overlay = (user_catalog.load() or {}).get("disabled") or []
    if overlay:
        lines.append("user catalog overlay disables: " + ", ".join(
            f"{d.get('harness')}/{d.get('model_id')}" + (f"@{d['effort']}" if d.get("effort") else "") for d in overlay)
            + " (a role allow overrides it; `office model enable <route>` removes it)")
    lines.append("reshuffle in one command: office route allow|neutral|deny|clear <route>[,<route>...] --role <role>; "
                 "order a role with office config roles.<role>.preferred_seed")
    return Result(lines=lines, data={"policy": p, "effective": output, "legacy_denied": legacy, "family_rules": families,
                                     "catalog_overlay_disabled": overlay, **slate_data, **pref_data})


def change(action: str, *, role: str | None, route: str | None, wildcard: bool = False,
           sizes: list[str] | None = None) -> Result:
    """Transactional-in-effect YAML edit: validate all layers BEFORE atomic file write.

    `route` may be several comma-separated routes: one command reshuffles a role's list (#845).
    `sizes` scopes the rule to those XS-XL task sizes (#850); a rule is replaced only by one of the same scope."""
    if sizes is not None:
        if not sizes or any(v not in route_policy.SIZES for v in sizes):
            raise configcmd._usage(f"--size takes a comma-separated list of {', '.join(route_policy.SIZES)}")
        sizes = sorted(set(sizes), key=route_policy.SIZES.index)
    if role not in route_policy.POLICY_ROLES and not (role == "*" and wildcard):
        raise configcmd._usage(f"a specific --role is required (known: {', '.join(sorted(route_policy.POLICY_ROLES))})")
    specs = [r.strip() for r in (route or "").split(",") if r.strip()]
    if action not in (*route_policy.ROLE_STATES, "clear"):
        raise configcmd._usage(f"invalid action {action!r}")
    for spec in specs or [route]:
        if action != "clear" and spec:
            _require_family_spelling(spec, role, action)
        _require_route(spec, wildcard=wildcard)
    path = configcmd._tier_path("user", Path.cwd())
    raw = configcmd._load(path)
    routing = raw.setdefault("routing", {})
    if not isinstance(routing, dict):
        raise configcmd._usage("user routing config must be a mapping")
    user_policy = routing.setdefault("user_policy", {})
    if not isinstance(user_policy, dict):
        raise configcmd._usage("user routing policy must be a mapping")
    old = user_policy.get("role_rules", [])
    if not isinstance(old, list):
        raise configcmd._usage("existing user role_rules must be a list; refusing to overwrite")
    new = list(old)
    routes = []
    for original_spec in specs:
        canonical = _canonicalize(original_spec)
        routes.append(canonical)
        new = [r for r in new if not (isinstance(r, dict) and r.get("role") == role and r.get("route") in (canonical, original_spec)
                                      and (sorted(r.get("sizes") or []) == sorted(sizes or [])))]
        if action != "clear":
            new.append({"role": role, "route": canonical, "state": action, **({"sizes": sizes} if sizes else {}),
                        **({"wildcard": True} if wildcard else {})})
    label = ", ".join(routes) + (f" [{','.join(sizes)}]" if sizes else "")
    if new == old:
        return Result(lines=[f"{role}/{label}: no policy change"], data={"changed": False})
    user_policy["role_rules"] = new
    configcmd._validate(raw, "user", Path.cwd())
    notes = paths.stranded_user_config_notes()
    backup = configcmd._write(path, raw)
    lines = [f"{role}/{label}: {'cleared user rule' if action == 'clear' else action} (user config)", f"wrote {path}"]
    for spec in routes if action == "allow" else ():
        if parts := route_policy.family_spec(spec):
            newest = route_policy.newest_model(parts[1], parts[0], parts[2])
            lines.append(f"{spec} follows the newest released {parts[1]} that {parts[0]} serves: now "
                         + (f"{parts[0]}/{newest}@{parts[2]}" if newest else "none"))
    if action == "allow":
        lines.append("an allowed route dispatches with no proof or qualification gate, except Hydrogen, which also needs a fresh exact probe; a runtime failure falls back to the next eligible route")
    if backup:
        lines.append(f"commented source backed up at {backup}")
    if action == "clear":
        # Live runs re-read the user policy each decision; a run started while the rule was set keeps its pinned copy.
        lines.append("running runs drop the rule at their next routing decision, except a run started while the rule was set, "
                     "which keeps its pinned copy until `office config --run <id> --apply-routing --quote \"<words>\"`")
    else:
        lines.append(f"running runs apply this rule at their next routing decision; `office config --run <id> --apply-routing "
                     "--quote \"<words>\"` re-pins the rest of a run's pinned routing")
    return Result(lines=lines, notices=notes,
                  next="office route policy --effective --role " + (role if role != "*" else "code_reviewer"),
                  data={"changed": True, "role": role, "route": routes[0], "routes": routes, "action": action,
                        "path": str(path)})


def _issuer_note(r: dict) -> str:
    issuer = r.get("issuer")
    if not issuer:
        return ""  # issued before the issuer was recorded: a terminal receipt
    note = f" [{issuer}" + (f" pane {r['pane']}" if r.get("pane") else "")
    if issuer == "quoted":
        note += f" quoted {r.get('quoted_at')}: {r.get('quote')!r}"
    return note + "]"


def override(*, route: str | None, role: str | None, run: str | None, reason: str | None, ttl: str | None,
             revoke: str | None = None, list_receipts: bool = False,
             rico_quote: str | None = None, quoted_at: str | None = None) -> Result:
    """The user's one-off override of a role deny. A person at a terminal issues one, or a non-worker caller
    relaying the user's verbatim words (--rico-quote with --quoted-at). A worker never can."""
    from office import db, route_override
    con = db.connect()
    try:
        if list_receipts:
            rows = route_override.list_receipts(con, run)
            lines = [f"{r['id']} run {r['run_id'][:8]} {r['role']} {r['route']} until {r['expires_at']}"
                     + (" (revoked)" if r["revoked_at"] else "") + _issuer_note(r) for r in rows] or ["no override receipts"]
            return Result(lines=lines, data={"receipts": [{k: v for k, v in r.items() if k != "mac"} for r in rows]})
        if revoke:
            ok = route_override.revoke(con, revoke)
            return Result(lines=[f"{revoke}: " + ("revoked" if ok else "not found or already revoked")], data={"revoked": ok})
        if not (route and role and run):
            raise configcmd._usage("override needs <route>, --role and --run")
        receipt = route_override.issue(con, run_id=run, role=role, route=route, reason=reason or "",
                                       ttl_s=route_override.parse_ttl(ttl), quote=rico_quote, quoted_at=quoted_at)
    finally:
        con.close()
    lines = [f"{receipt['id']}: {receipt['role']} may run {receipt['route']} in run {receipt['run_id'][:8]} "
             f"until {receipt['expires_at']}. Policy is unchanged; capability, sandbox, independence and "
             "landing checks still apply."]
    if note := route_override.effort_note(receipt, receipt["role"]):
        lines.append(note.strip())
    if receipt["issuer"] == "quoted":
        lines.append("issued on the user's quoted words: report this override to the user")
    return Result(lines=lines,
                  next=f"the orchestrator re-dispatches with --as/--review-as {receipt['route']}",
                  data={"receipt": {k: v for k, v in receipt.items() if k != "mac"}})


def cooldown(action: str | None, target: str | None, *, all_: bool = False, quote: str | None = None) -> Result:
    """`office route cooldown list` shows the routes a usage or quota wall holds out of routing; `office route cooldown
    clear <route>|--all --quote "<words>"` ends them now and records each clear in route_audit."""
    from office import cooldowns, db
    if action not in ("list", "clear"):
        raise configcmd._usage("route cooldown takes list or clear")
    con = db.connect()
    try:
        if action == "list":
            rows = cooldowns.active(con)
            lines = [f"{r['route']} until {r['expires_at'][:16]}Z (set {r['updated_at'][:16]}Z)" for r in rows] \
                or ["no active route cooldowns"]
            return Result(lines=lines, data={"cooldowns": rows})
        if bool(target) == bool(all_):
            raise configcmd._usage("route cooldown clear takes one route or --all")
        if not (quote or "").strip():
            raise configcmd._usage('route cooldown clear needs --quote "<the user\'s words asking for it>"')
        with db.transaction(con, rules=(storage_rules.ROUTE_COOLDOWNS, storage_rules.ROUTE_LEARNING)):
            rows = cooldowns.clear(con, target, all_=all_, quote=quote.strip())
    finally:
        con.close()
    if not rows:
        return Result(lines=[f"no active cooldown matches {target or 'any route'}"], data={"cleared": []})
    return Result(lines=[f"cleared {r['route']} (was until {r['expires_at'][:16]}Z)" for r in rows]
                  + ["recorded in route_audit; the next dispatch may pick these routes again"],
                  data={"cleared": rows})


_MIGRATION_BACKUP = ".pre-837-migrate.bak"
_MIGRATION_ADDED = ".837-added.json"


def migrate(*, apply: bool = False, rollback: bool = False) -> Result:
    """Dry-run by default: what #837 changes for existing settings and which routes stop being trust-blocked.

    `--apply` rewrites only the user config: each legacy global `denied_models` entry also becomes an
    explicit all-role deny rule (same meaning, now editable per role). Nothing is removed, so rollback
    is the backup copy. Historical trust acts, runs and pinned policies are never rewritten."""
    import shutil
    notes: list[str] = []
    path = configcmd._tier_path("user", Path.cwd())
    backup = path.with_name(path.name + _MIGRATION_BACKUP)
    added_file = path.with_name(path.name + _MIGRATION_ADDED)
    if rollback:
        if not added_file.is_file():
            raise configcmd._usage(f"no migration record at {added_file}; the full pre-migration copy is {backup}")
        added = json.loads(added_file.read_text(encoding="utf-8"))
        raw = configcmd._load(path)
        up = raw.setdefault("routing", {}).setdefault("user_policy", {})
        keep = [r for r in up.get("role_rules") or [] if r not in added]
        removed = len(up.get("role_rules") or []) - len(keep)
        up["role_rules"] = keep
        configcmd._validate(raw, "user", Path.cwd())
        notes = paths.stranded_user_config_notes()
        configcmd._write(path, raw)
        added_file.unlink()
        return Result(lines=[f"removed {removed} migrated rule(s) from {path}; other settings are untouched", f"wrote {path}"],
                      notices=notes,
                      data={"rolled_back": True, "removed": removed})
    raw = configcmd._load(path)
    user_policy = ((raw.get("routing") or {}).get("user_policy") or {})
    legacy = [d for d in (user_policy.get("denied_models") or []) if isinstance(d, str)]
    existing = {(r.get("role"), r.get("route")) for r in user_policy.get("role_rules") or [] if isinstance(r, dict)}
    pending = [d for d in dict.fromkeys(legacy) if ("*", d) not in existing]  # de-duplicated, order kept
    lines = [f"legacy global denied_models: {len(legacy)} (all roles, still enforced); {len(pending)} not yet explicit role rules"]
    lines += [f"  deny * {d}  (wildcard, every role)" for d in pending]
    data = {"legacy_denied": legacy, "pending": pending, "applied": False}
    trust = _legacy_trust_diff()
    lines += trust["lines"]
    data["trust_diff"] = trust["data"]
    if apply and pending:
        routing = raw.setdefault("routing", {})
        up = routing.setdefault("user_policy", {})
        rules = list(up.get("role_rules") or [])
        new_rules = [{"role": "*", "route": d, "state": "deny", "wildcard": True} for d in pending]
        rules += new_rules
        up["role_rules"] = rules
        configcmd._validate(raw, "user", Path.cwd())
        if path.is_file():
            shutil.copy2(path, backup)
        notes = paths.stranded_user_config_notes()
        configcmd._write(path, raw)
        prior = json.loads(added_file.read_text(encoding="utf-8")) if added_file.is_file() else []
        added_file.write_text(json.dumps(prior + new_rules), encoding="utf-8")
        lines.append(f"applied; undo with `office route migrate --rollback` (removes only these rules; full copy {backup})")
        data["applied"] = True
        lines.append(f"wrote {path}")
    elif not apply:
        lines.append("dry run: nothing written. `office route migrate --apply` writes the rules above.")
    return Result(lines=lines, next="office route policy --effective --role code_reviewer", data=data,
                  notices=notes if data["applied"] else [])


def _legacy_trust_diff() -> dict:
    """Routes the old trust gate blocked that role policy now admits. Read-only; audit rows untouched."""
    from office import db, routing as routing_mod
    out = {"lines": [], "data": {"newly_eligible": 0, "quarantined_by_user": []}}
    try:
        con = db.connect()
    except Exception:  # no runs.db yet: nothing historical to compare
        return out
    try:
        scoring.ensure_trust_schema(con)
        acts = con.execute("SELECT triple, target_state, actor_id FROM adapter_trust_acts").fetchall()
        out["lines"].append(f"historical trust acts: {len(acts)} (audit only; never converted into a deny)")
        quarantined = sorted({a["triple"] for a in acts if a["target_state"] == "quarantined" and a["actor_id"] == "user"})
        for triple in quarantined:
            out["lines"].append(f"  you once quarantined {triple}: keep it denied with `office route deny <route> --role <role>`")
        out["data"]["quarantined_by_user"] = quarantined
        blocked = 0
        for role in sorted(routing_mod.MUTABLE_TRUST_ROLES):
            cands, _ = candidates.build_candidates(con, role, probe=False, user_policies=[])
            for c in cands:
                if scoring.evaluate_trust_state(con, routing_mod.candidate_id(c))[1] != "proven":
                    blocked += 1
        out["data"]["newly_eligible"] = blocked
        out["lines"].append(f"routes the old trust gate blocked that are now neutral/eligible: {blocked} (role x route pairs)")
    finally:
        con.close()
    return out
