"""Planner eligibility by model and effort, never by harness (#1420).

The orchestrator declares its own route at `office start --orchestrator <harness>/<model>@<effort>`. Office
decides from the canonical model and the effort whether that route is an accepted planner. When it is,
the orchestrator plans inline and Office never asks about planning. When it is not, Office needs the
user's consent (`planner-consent`) before the run exists.

An accepted planner is, with the harness ignored throughout:
  (a) a row of the run gear's `planner_preferred` table at the listed effort or higher (XS and S read the
      M table, greenfield reads the XL table);
  (b) a model+effort in the user's planner preference (`roles.planner.preferred_seed`);
  (c) a model+effort the user allowed for the planner role (`routing.user_policy.role_rules`).
A planner-role deny that matches the orchestrator's model+effort removes it from the list.
"""
from __future__ import annotations

import re
from pathlib import Path

from office import candidates, config as cfg, executor_slates, planpath, route_policy, state
from office.state import Refused, Usage

_ORCHESTRATOR = re.compile(r"(?P<harness>[A-Za-z0-9_.-]+)/(?P<model>[^@\s/][^@\s]*)@(?P<effort>[a-z]+)\Z")
EXPECTED_FORM = "<harness>/<model>@<effort>"
_TABLE_GEAR = {"XS": "M", "S": "M", "greenfield": "XL"}


def parse_orchestrator(text: str) -> tuple[str, str, str]:
    """(harness, model, effort) of an `--orchestrator` value; ValueError names the expected form."""
    match = _ORCHESTRATOR.fullmatch((text or "").strip())
    if not match or match["effort"] not in route_policy.EFFORTS:
        raise ValueError(f"--orchestrator {text!r} is not {EXPECTED_FORM} "
                         f"(effort is one of {', '.join(route_policy.EFFORTS)})")
    return match["harness"], match["model"], match["effort"]


def _bare(model: str | None) -> str:
    """A model id without its `provider:` prefix (`anthropic:claude-opus-5-5` -> `claude-opus-5-5`)."""
    return model.rsplit(":", 1)[-1] if isinstance(model, str) else ""


def _rows() -> list[dict]:
    return candidates.catalog_rows()


def canonical_model(model: str, rows: list[dict] | None = None) -> str | None:
    """The catalog's concrete model id for a route's model, or None when the catalog does not know it.

    A row matches on its `model_id` or its `invocation_model_id`; concrete rows take precedence over
    alias rows, and an alias row (`claude/opus`) resolves to its target concrete model so a Hermes, a
    Claude and an alias route for one model compare equal.
    """
    bare = _bare(model)
    if not bare:
        return None
    data = _rows() if rows is None else rows
    for kind in ("concrete", "resolved_alias", "alias"):
        for row in data:
            is_alias = bool(row.get("alias_family"))
            row_kind = ("resolved_alias" if row.get("alias_resolved_to") else "alias") if is_alias else "concrete"
            if row_kind != kind:
                continue
            if bare in (_bare(row.get("model_id")), _bare(row.get("invocation_model_id"))):
                if is_alias:
                    return _bare(row.get("alias_resolved_to") or row.get("invocation_model_id") or row.get("model_id"))
                return _bare(row.get("model_id") or row.get("invocation_model_id"))
    return None


def _effort_at_least(effort: str, floor: str) -> bool:
    return route_policy.EFFORTS.index(effort) >= route_policy.EFFORTS.index(floor)


def _user_seed(config: dict) -> list[dict]:
    """The user's planner preference: the effective seed unless it is the shipped default."""
    seed = ((config.get("roles") or {}).get("planner") or {}).get("preferred_seed") or []
    default = ((cfg.load_yaml(cfg.default_config_path()) or {}).get("roles") or {}).get("planner") or {}
    return [] if seed == (default.get("preferred_seed") or []) else [e for e in seed if isinstance(e, dict)]


def _gear_size(gear: str) -> str | None:
    return gear if gear in route_policy.SIZES else ("XL" if gear == "greenfield" else None)


def _cands_by_canonical(rows: list[dict]) -> dict[str, list[dict]]:
    """Catalog candidates keyed by canonical model id, deduplicated across effort rows."""
    grouped: dict[str, list[dict]] = {}
    seen: set[tuple[str, str | None, str | None, str]] = set()
    for row in rows:
        canonical = canonical_model(row.get("model_id"), rows)
        if canonical is None:
            continue
        inv = _bare(row.get("invocation_model_id"))
        key = (canonical, row.get("invocation_harness"), row.get("model_id"), inv)
        if key in seen:
            continue
        seen.add(key)
        cand = {
            "harness": row.get("invocation_harness"),
            "model_id": row.get("model_id"),
            "invocation_model_id": inv,
        }
        if row.get("alias_resolved_to"):
            cand["alias_resolved_to"] = row["alias_resolved_to"]
        grouped.setdefault(canonical, []).append(cand)
    return grouped


def _state(canonical: str | None, effort: str, grouped: dict[str, list[dict]],
           policies: list[dict], size: str | None) -> dict:
    if canonical is None or effort not in route_policy.EFFORTS:
        return {"state": "neutral", "source": "default", "reason": "unknown"}
    # Judge canonical model+effort on one harness-agnostic candidate so specificity across user rules resolves
    # before merging; fall back to catalog harnesses only for shipped rules when no user rule matched.
    cand = {"harness": "any", "model_id": canonical, "invocation_model_id": canonical, "effort": effort}
    state = route_policy.effective_role_state(cand, "planner", policies, size)
    if state["source"] == "default":
        for c in grouped.get(canonical, ()):
            shipped = route_policy.effective_role_state(
                {**c, "invocation_model_id": canonical, "effort": effort}, "planner", [], size)
            if shipped["state"] == "deny":
                return shipped
    return state


def _is_deny(state: dict) -> bool:
    return state["state"] == "deny"


def _is_user_allow(state: dict) -> bool:
    return state["state"] == "allow" and state.get("source") not in ("shipped", "default")


def _effectively_allowed(canonical: str | None, efforts: tuple[str, ...], grouped: dict[str, list[dict]],
                         policies: list[dict], size: str | None) -> bool:
    return any(
        _is_user_allow(_state(canonical, eff, grouped, policies, size))
        for eff in efforts
    )


def _canonical_spec(spec: str, rows: list[dict], *, keep_effort_specificity: bool) -> str | None:
    if spec.startswith("harness:"):
        return None
    h, m, e = route_policy.spec_parts(spec)
    if not m:
        return spec
    target = canonical_model(m, rows) or _bare(m)
    if keep_effort_specificity and h and e:
        return f"any/{target}@{e}"
    return f"{target}@{e}" if e else target


def _active_harness_allows(raw_policy: dict, size: str | None) -> dict[str, dict]:
    """Harness-only allow rules active at `size` after resolving role and size specificity."""
    by_harness: dict[str, list[dict]] = {}
    for rule in raw_policy.get("role_rules") or ():
        route = rule.get("route")
        if isinstance(route, str) and route.startswith("harness:"):
            by_harness.setdefault(route.split(":", 1)[-1], []).append(rule)
    active: dict[str, dict] = {}
    for harness, hrules in by_harness.items():
        state = route_policy.effective_role_state(
            {"harness": harness, "model_id": "*", "invocation_model_id": "*", "effort": "medium"},
            "planner", [{"role_rules": hrules}], size)
        if _is_user_allow(state):
            active[harness] = {"role": state.get("role", "planner"), "state": "allow", "wildcard": True}
    return active


def _eval_user_policy(raw_policy: dict, rows: list[dict], grouped: dict[str, list[dict]],
                      active_harnesses: dict[str, dict]) -> dict:
    """Normalize user rules to canonical model+effort with harness ignored."""
    rules = []
    for rule in raw_policy.get("role_rules") or ():
        route = rule.get("route")
        if not isinstance(route, str):
            rules.append(rule)
            continue
        if route.startswith("harness:"):
            continue
        norm = _canonical_spec(route, rows, keep_effort_specificity=True)
        if norm is not None:
            rules.append({**rule, "route": norm})
    for harness, hrule in active_harnesses.items():
        for canonical, cands in grouped.items():
            if any(c.get("harness") == harness for c in cands):
                rules.append({**hrule, "route": canonical})
    denied = [norm for spec in raw_policy.get("denied") or ()
              if isinstance(spec, str) and (norm := _canonical_spec(spec, rows, keep_effort_specificity=False))]
    return {**raw_policy, "role_rules": rules, "denied": denied}


def _seed_policy(seed: list[dict], rows: list[dict]) -> dict:
    """Normalize planner preference entries to canonical model+effort."""
    expanded = []
    for entry in seed:
        model, effort = entry.get("model_id"), entry.get("effort")
        if isinstance(model, str) and isinstance(effort, str) and model and effort:
            target = canonical_model(model, rows) or _bare(model)
            expanded.append({"harness": "any", "model_id": target, "effort": effort})
    return route_policy.preferred_seed_policy("planner", expanded)


def _accepted_table_entries(row: dict, canonical: str | None, grouped: dict[str, list[dict]],
                            eval_policies: list[dict], size: str | None) -> list[str]:
    if canonical is None:
        return []
    efforts = [e for e in route_policy.EFFORTS if _effort_at_least(e, row["effort"])]
    allowed = [e for e in efforts if not _is_deny(_state(canonical, e, grouped, eval_policies, size))]
    if not allowed:
        return []
    # Only claim "or higher" when every effort from allowed[0] upward is undenied.
    if len(allowed) > 1 and allowed == [e for e in efforts if _effort_at_least(e, allowed[0])]:
        return [f"{row['model_id']}@{allowed[0]} or higher"]
    return [f"{row['model_id']}@{e}" for e in allowed]


def _accepted(table: list[dict], seed: list[dict], eval_policies: list[dict], raw_user_policy: dict,
              rows: list[dict], grouped: dict[str, list[dict]], size: str | None,
              active_harnesses: dict[str, dict]) -> list[str]:
    out: list[str] = []
    for row in table:
        out.extend(_accepted_table_entries(row, canonical_model(row["model_id"], rows), grouped, eval_policies, size))
    for entry in seed:
        harness, model, effort = entry.get("harness"), entry.get("model_id"), entry.get("effort")
        if isinstance(model, str) and isinstance(effort, str) and model and effort and _effectively_allowed(
                canonical_model(model, rows), (effort,), grouped, eval_policies, size):
            out.append(f"{harness}/{model}@{effort}" if isinstance(harness, str) and harness else f"{model}@{effort}")
    for spec in route_policy.allow_specs("planner", [raw_user_policy]):
        _, model, effort = route_policy.spec_parts(spec)
        if model is None:
            if spec.startswith("harness:"):
                harness = spec.split(":", 1)[-1]
                if harness in active_harnesses and any(
                        _effectively_allowed(canonical, route_policy.EFFORTS, grouped, eval_policies, size)
                        for canonical, cands in grouped.items()
                        if any(c.get("harness") == harness for c in cands)):
                    out.append(spec)
            continue
        canonical = canonical_model(model, rows)
        if effort:
            if _effectively_allowed(canonical, (effort,), grouped, eval_policies, size):
                out.append(spec)
        else:
            allowed_efforts = [e for e in route_policy.EFFORTS
                               if _effectively_allowed(canonical, (e,), grouped, eval_policies, size)]
            if len(allowed_efforts) == len(route_policy.EFFORTS):
                out.append(spec)
            else:
                out.extend(f"{spec}@{e}" for e in allowed_efforts)
    return list(dict.fromkeys(out))


def undeclared() -> dict:
    return {"declared": False, "listed": None}


def check(config: dict, gear: str, orchestrator: str) -> dict:
    """The eligibility record of a declared orchestrator route on this gear. ValueError on an unparseable route."""
    harness, model, effort = parse_orchestrator(orchestrator)
    rows = _rows()
    grouped = _cands_by_canonical(rows)
    canonical = canonical_model(model, rows)
    table_gear = _TABLE_GEAR.get(gear, gear)
    table = executor_slates.planner_seed(table_gear)
    seed = _user_seed(config)
    raw_user = route_policy.user_policy(config)
    size = _gear_size(gear)
    active_harnesses = _active_harness_allows(raw_user, size)
    policies = [_seed_policy(seed, rows), _eval_user_policy(raw_user, rows, grouped, active_harnesses)]
    record = {"declared": True, "orchestrator": f"{harness}/{model}@{effort}", "harness": harness, "model": model,
              "canonical_model": canonical, "effort": effort, "gear": gear, "table_gear": table_gear,
              "listed": False, "matched": None, "reason": None,
              "accepted": _accepted(table, seed, policies, raw_user, rows, grouped, size, active_harnesses)}
    if canonical is None:
        record["reason"] = f"model {model} is not in the catalog"
        return record
    state = _state(canonical, effort, grouped, policies, size)
    if _is_deny(state):
        rule = str(state.get("rule") or state.get("reason") or "").removeprefix("any/")
        record["reason"] = f"denied for the planner role by {state.get('source')} policy {rule}"
        return record
    for row in table:
        if canonical_model(row["model_id"], rows) == canonical and _effort_at_least(effort, row["effort"]):
            record.update(listed=True, matched=f"{row['model_id']}@{row['effort']} (gear {table_gear} planner table)")
            return record
    if _is_user_allow(state):
        where = "planner preference" if state["source"] == "preferred_seed" else "planner-role allow"
        rule = str(state.get("rule") or "").removeprefix("any/")
        record.update(listed=True, matched=f"{rule} ({where})")
        return record
    record["reason"] = f"{canonical}@{effort} is not in the accepted planner list for gear {gear}"
    return record


def describe(record: dict | None) -> str | None:
    """One line for `office inspect run`."""
    if not record:
        return None
    choice = choice_line(record)
    if not record.get("declared"):
        line = "planner eligibility: no --orchestrator declared (not checked)"
        return f"{line} | {choice}" if choice else line
    line = (f"planner eligibility: orchestrator {record['orchestrator']} "
            f"({record.get('canonical_model') or 'unknown model'}@{record['effort']}) | listed: "
            + ("yes, " + str(record["matched"]) if record["listed"] else "no, " + str(record["reason"])))
    if record.get("quote"):
        line += f" | user said: \"{record['quote'][:120]}\" -> {record.get('planner')}"
    if choice:
        line += f" | {choice}"
    return line


PRESET_IGNORED_NOTICE = ("the gear preset's dedicated_planner is ignored: the orchestrator plans unless "
                         "--planner dedicated --quote is given (#1420)")


# #1459: with no --planner, Office picks the planner mode from the intake size and the goal text.
# #1546 (Rico, 2026-12-09): an L run is dedicated only when its goal signals 5+ tasks. Measured on closed L/XL
# runs, a dedicated planner saved about 35% on runs that reached 5+ tasks but its ~1.5M-token fixed cost was never
# recovered on smaller ones; stated requirements alone over-picked (7 locked requirements of one feature, 2 tasks).
DEDICATED_SIZES = ("XL",)               # always a dedicated planner
REQUIREMENTS_SIZES = ("L",)             # dedicated when the goal signals 5+ tasks
MIN_DEDICATED_ISSUES = 5                # distinct issue references alone: a batch of issues
MIN_DEDICATED_REQUIREMENTS = 5          # distinct numbered or bulleted requirements in the goal ...
MIN_REQUIREMENTS_ISSUES = 2             # ... spread over at least this many distinct issue references
_REQUIREMENT_LINE = re.compile(r"^\s*(?:[-*+\N{BULLET}]|\(?\d{1,3}[.):])\s+(?P<text>\S.*)$")
_INLINE_MARKER = re.compile(r"(?<![\w(])\((\d{1,3})\)\s+\S")  # "(1) do x (2) do y" in a one-line goal
_ISSUE_REF = re.compile(r"(?<![\w&])(?P<repo>[\w.-]+/[\w.-]+)?#(?P<n>\d{1,6})\b")  # #12, owner/repo#12, #11/#12
_ISSUE_URL = re.compile(r"github\.com/(?P<repo>[\w.-]+/[\w.-]+)/(?:issues|pull)/(?P<n>\d{1,6})\b")
_URL = re.compile(r"\S+://\S+|\bwww\.\S+")


def stated_requirements(goal: str | None) -> int:
    """Distinct numbered (`1.`, `2)`, `(3)`) or bulleted (`-`, `*`, `+`, a bullet sign) lines in the goal,
    or, when larger, the distinct inline `(n)` markers of a one-line goal (goals usually arrive as one argument)."""
    seen = set()
    for line in (goal or "").splitlines():
        match = _REQUIREMENT_LINE.match(line)
        if match:
            seen.add(" ".join(match["text"].lower().split()))
    inline = {m.group(1) for m in _INLINE_MARKER.finditer(goal or "")}
    return max(len(seen), len(inline))


def issue_refs(goal: str | None) -> int:
    """Distinct issue or PR references in the goal: `#12`, `owner/repo#12` and GitHub issue or pull URLs (each
    distinct token counts once). Other URLs are dropped first so their `#fragment` never counts."""
    text = goal or ""
    refs = {(m["repo"].lower(), int(m["n"])) for m in _ISSUE_URL.finditer(text)}
    refs |= {((m["repo"] or "").lower(), int(m["n"])) for m in _ISSUE_REF.finditer(_URL.sub(" ", text))}
    return len(refs)


def choose_planner(size: str | None, goal: str | None) -> tuple[str, str]:
    """(mode, reason): Office's pick of inline or dedicated planning. Pure; size is --size-class, else the gear."""
    if size in DEDICATED_SIZES:
        return "dedicated", f"size {size} plans with a dedicated planner"
    if size in REQUIREMENTS_SIZES:
        issues, reqs = issue_refs(goal), stated_requirements(goal)
        counts = f"size {size} with {issues} issue reference(s) and {reqs} stated requirement(s)"
        if issues >= MIN_DEDICATED_ISSUES:
            return "dedicated", f"{counts} (>= {MIN_DEDICATED_ISSUES} issues) plans with a dedicated planner"
        if reqs >= MIN_DEDICATED_REQUIREMENTS and issues >= MIN_REQUIREMENTS_ISSUES:
            return "dedicated", (f"{counts} (>= {MIN_DEDICATED_REQUIREMENTS} requirements across "
                                 f">= {MIN_REQUIREMENTS_ISSUES} issues) plans with a dedicated planner")
        return "inline", (f"{counts} (below {MIN_DEDICATED_ISSUES} issues, or {MIN_DEDICATED_REQUIREMENTS} "
                          f"requirements across {MIN_REQUIREMENTS_ISSUES} issues) plans inline")
    return "inline", f"size {size or 'unknown'} plans inline"


def intake_size(size_class: str | None, gear: str | None) -> str | None:
    """The size the pick reads: --size-class when given, else a sized gear (greenfield is not a size)."""
    if size_class in route_policy.SIZES:
        return size_class
    return gear if gear in route_policy.SIZES else None


def resolve(record: dict, planner: str | None, quote: str | None, *, preset_dedicated: bool = False,
            choice: tuple[str, str] | None = None) -> tuple[str, list[str]]:
    """The run's planner mode and notices, or a refusal. Runs before anything is written.

    `choice` is Office's pick (`choose_planner`). It applies only when --planner is absent and the
    orchestrator is an accepted planner or undeclared; an Office-picked dedicated never raises planner-listed."""
    quote = (quote or "").strip() or None
    notices: list[str] = []
    preset_ignored = planner is None and preset_dedicated
    office_dedicated = planner is None and (choice or ("inline",))[0] == "dedicated"
    if planner is None and quote:
        raise Usage("quote-without-planner", "--quote records the user's answer to the planner question, so it "
                    "needs --planner inline|dedicated", next_step='office start ... --planner inline|dedicated --quote "<words>"')
    if record["declared"] and record["listed"]:
        if office_dedicated:
            return "dedicated", notices
        if planner == "dedicated":
            raise Refused("planner-listed", f"the orchestrator {record['orchestrator']} is already an accepted planner "
                          f"({record['matched']}), so it plans; no dedicated planner is queued",
                          next_step="drop --planner dedicated; the orchestrator writes the plan")
        if preset_ignored:
            notices.append(PRESET_IGNORED_NOTICE)
        return "inline", notices
    if record["declared"]:
        if planner is None or not quote:
            raise Refused("planner-consent",
                          f"the orchestrator {record['orchestrator']} ({record.get('canonical_model') or 'unknown model'}"
                          f"@{record['effort']}) is not an accepted planner for gear {record['gear']}: {record['reason']}. "
                          "Accepted planners: " + (", ".join(record["accepted"]) or "none"),
                          scope="start",
                          next_step="ask the user whether the orchestrator plans or a dedicated planner does, then rerun "
                                    'office start with --planner inline --quote "<words>" or --planner dedicated '
                                    '--quote "<words>"')
        return planner, notices
    if planner == "dedicated" and not quote:
        raise Usage("planner-quote", "--planner dedicated needs --quote, the user's verbatim intake answer",
                    next_step='office start ... --planner dedicated --quote "<words>"')
    notices.append("no --orchestrator declared: planner eligibility not checked; declare "
                   f"--orchestrator {EXPECTED_FORM} so Office can check it")
    if office_dedicated:
        return "dedicated", notices
    if preset_ignored:
        notices.append(PRESET_IGNORED_NOTICE)
    return planner or "inline", notices


def choice_record(planner: str | None, mode: str, choice: tuple[str, str]) -> dict:
    """Who picked the planner mode and why, for gates.planner_eligibility."""
    if planner is not None:
        return {"planner_choice_by": "user", "planner_choice_reason": f"--planner {planner}"}
    return {"planner_choice_by": "office", "planner_choice_reason": choice[1]}


def choice_line(record: dict | None) -> str | None:
    """`planner: <mode> (by <who>: <why>)`, or None for a record that predates the pick."""
    if not record or not record.get("planner_choice_by"):
        return None
    return (f"planner: {record.get('planner')} (by {record['planner_choice_by']}: "
            f"{record.get('planner_choice_reason') or 'no reason recorded'})")


# ---------------------------------------------------------------- plan revisions (#1438)

UNDECLARED_REVISION_NOTICE = ("this run never declared its orchestrator (office start --orchestrator), so planner "
                              "eligibility cannot be checked for this revision and the dedicated planner chosen at start "
                              "stays; start the run with --orchestrator " + EXPECTED_FORM + " to have an accepted "
                              "orchestrator plan its revisions")


def revision_mode(run: dict) -> tuple[str, str | None]:
    """Who revises this run's plan: ("inline", why) when the orchestrator does, else (the run's mode, None).

    A run's planner mode is frozen at start, but intake's rule holds for every later plan revision and
    amendment too: an orchestrator whose model and effort are accepted planners revises the plan itself,
    and a separate planner only runs for an orchestrator that is not listed and only after intake consent.
    A dedicated run is re-checked here against its recorded orchestrator and its pinned config, the way
    intake checked it. A run with no record (pinned before #1420) or no declared orchestrator keeps its mode.
    """
    mode = run.get("planner_mode")
    if mode != "dedicated":
        return mode or "inline", None
    record = (run.get("gates") or {}).get("planner_eligibility") or {}
    if not record.get("declared"):
        return mode, None
    if record.get("planner_choice_by") == "office":
        # #1459: Office picked a dedicated planner at start for the run's size, so it stays dedicated and resumes
        # its session on amendment. A user's --planner dedicated and runs from before that pick keep #1438's rule.
        return mode, None
    listed, matched = bool(record.get("listed")), record.get("matched")
    if not listed:
        try:
            fresh = check(state.pinned_config(run), run["gear"], f"{record['harness']}/{record['model']}@{record['effort']}")
        except (KeyError, ValueError, TypeError):
            fresh = None
        if fresh and fresh["listed"]:
            listed, matched = True, fresh["matched"]
    if not listed:
        return mode, None
    return "inline", f"the orchestrator {record['orchestrator']} is an accepted planner ({matched})"


def declare(con, run: dict, orchestrator: str) -> dict:
    """Record the orchestrator of a run that started without declaring one, so its revisions can be checked.

    Only an undeclared run takes it: a recorded declaration is intake's answer and stays. The check runs against
    the run's pinned config and gear, exactly as at start. ValueError on an unparseable route. Caller holds tx.
    """
    gates = dict(run.get("gates") or {})
    prior = gates.get("planner_eligibility")
    if prior is not None and prior.get("declared"):
        return run
    record = check(state.pinned_config(run), run["gear"], orchestrator)
    keep = {k: v for k, v in (prior or {}).items()
            if k in ("planner", "quote", "planner_choice_by", "planner_choice_reason")}
    gates["planner_eligibility"] = {**record, "planner": run.get("planner_mode") or "inline", **keep,
                                    "declared_at": "revision"}
    state.update_run(con, run["id"], gates=gates)
    state.emit(con, run, "plan.orchestrator_declared", f"orchestrator {record['orchestrator']} declared for plan "
               f"revisions | {describe(gates['planner_eligibility'])}", payload={"planner_eligibility": gates["planner_eligibility"]})
    return state.get_run(con, run["id"])


def adopt_inline(con, run: dict) -> tuple[dict, str | None]:
    """Hand a dedicated run's plan revisions to its eligible orchestrator: (run, why) when the mode changed.

    Nothing changes while a planner dispatch is still open (it owns the revision it was briefed with; the
    follow-up path calls this again when it ends). The draft is seeded from the current plan so the
    orchestrator edits PLAN.md like any inline run. Caller holds the transaction.
    """
    mode, why = revision_mode(run)
    if mode != "inline" or run.get("planner_mode") != "dedicated":
        return run, None
    if con.execute("SELECT 1 FROM dispatches WHERE run_id=? AND role='planner' AND ended_at IS NULL LIMIT 1",
                   (run["id"],)).fetchone():
        return run, None
    gates = dict(run.get("gates") or {})
    gates["planner_eligibility"] = {**(gates.get("planner_eligibility") or {}), "planner": "inline", "revisions": "inline"}
    state.update_run(con, run["id"], planner_mode="inline", gates=gates)
    state.emit(con, run, "plan.revision_inline", f"plan revisions go to the orchestrator inline: {why}; no planner "
               "is dispatched", payload={"reason": why, "planner_mode": "inline"})
    run = state.get_run(con, run["id"])
    current = state.current_plan(con, run["id"])
    if current:
        draft = planpath.draft(Path(run["repo_root"]), run)
        if not draft.exists():
            draft.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(current["body"], encoding="utf-8")
    return run, why
