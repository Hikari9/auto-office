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

from office import candidates, config as cfg, executor_slates, route_policy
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
    return (model or "").rsplit(":", 1)[-1]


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
    for alias_ok in (False, True):
        for row in data:
            if bool(row.get("alias_family")) is not alias_ok:
                continue
            if bare in (_bare(row.get("model_id")), _bare(row.get("invocation_model_id"))):
                if row.get("alias_family"):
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


def _states(canonical: str | None, effort: str, grouped: dict[str, list[dict]],
            policies: list[dict], size: str | None) -> list[dict]:
    if canonical is None or effort not in route_policy.EFFORTS:
        return []
    # The harness never counts: judge the model+effort on every harness the catalog has it under.
    # The bare invocation id keeps Hermes' provider-credential probe out of a question about policy.
    return [route_policy.effective_role_state({**cand, "effort": effort}, "planner", policies, size)
            for cand in grouped.get(canonical, ())]


def _first_deny(states: list[dict]) -> dict | None:
    return next((s for s in states if s["state"] == "deny"), None)


def _first_user_allow(states: list[dict]) -> dict | None:
    return next((s for s in states if s["state"] == "allow" and s.get("source") not in ("shipped", "default")), None)


def _effectively_allowed(canonical: str | None, efforts: tuple[str, ...], grouped: dict[str, list[dict]],
                         policies: list[dict], size: str | None) -> bool:
    for eff in efforts:
        st = _states(canonical, eff, grouped, policies, size)
        if not _first_deny(st) and _first_user_allow(st):
            return True
    return False


def _eval_user_policy(raw_policy: dict) -> dict:
    """Strip `@major` on canonical user rules so planner eligibility evaluates model+effort harness-agnostically."""
    rules = []
    for rule in raw_policy.get("role_rules") or ():
        route = rule.get("route")
        if isinstance(route, str) and "@" in route.split("/", 1)[0]:
            h, m, e = route_policy.spec_parts(route)
            if h and m and e:
                rule = {**rule, "route": f"{h}/{m}@{e}"}
        rules.append(rule)
    return {**raw_policy, "role_rules": rules}


def _seed_policy(seed: list[dict], rows: list[dict], grouped: dict[str, list[dict]]) -> dict:
    """Expand harness-less `model_id@effort` planner preference entries across catalog harnesses."""
    expanded: list[dict] = []
    for entry in seed:
        model, effort = entry.get("model_id"), entry.get("effort")
        if not (model and effort):
            continue
        if entry.get("harness"):
            expanded.append(entry)
            continue
        canonical = canonical_model(model, rows)
        for cand in grouped.get(canonical or "", ()):
            if cand.get("harness") and cand.get("model_id"):
                expanded.append({"harness": cand["harness"], "model_id": cand["model_id"], "effort": effort})
    return route_policy.preferred_seed_policy("planner", expanded)


def _accepted(table: list[dict], seed: list[dict], eval_policies: list[dict], raw_user_policy: dict,
              rows: list[dict], grouped: dict[str, list[dict]], size: str | None) -> list[str]:
    out: list[str] = []
    for row in table:
        canonical = canonical_model(row["model_id"], rows)
        if canonical is not None and not _first_deny(_states(canonical, row["effort"], grouped, eval_policies, size)):
            out.append(f"{row['model_id']}@{row['effort']} or higher")
    for entry in seed:
        harness, model, effort = entry.get("harness"), entry.get("model_id"), entry.get("effort")
        if model and effort and _effectively_allowed(
                canonical_model(model, rows), (effort,), grouped, eval_policies, size):
            out.append(f"{harness}/{model}@{effort}" if harness else f"{model}@{effort}")
    for spec in route_policy.allow_specs("planner", [raw_user_policy]):
        _, model, effort = route_policy.spec_parts(spec)
        if model is None:
            if spec.startswith("harness:"):
                harness = spec.split(":", 1)[-1]
                if any(_effectively_allowed(canonical, route_policy.EFFORTS, grouped, eval_policies, size)
                       for canonical, cands in grouped.items()
                       if any(c.get("harness") == harness for c in cands)):
                    out.append(spec)
            continue
        efforts = (effort,) if effort else route_policy.EFFORTS
        if _effectively_allowed(canonical_model(model, rows), efforts, grouped, eval_policies, size):
            out.append(spec)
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
    policies = [_seed_policy(seed, rows, grouped), _eval_user_policy(raw_user)]
    size = _gear_size(gear)
    record = {"declared": True, "orchestrator": f"{harness}/{model}@{effort}", "harness": harness, "model": model,
              "canonical_model": canonical, "effort": effort, "gear": gear, "table_gear": table_gear,
              "listed": False, "matched": None, "reason": None,
              "accepted": _accepted(table, seed, policies, raw_user, rows, grouped, size)}
    if canonical is None:
        record["reason"] = f"model {model} is not in the catalog"
        return record
    states = _states(canonical, effort, grouped, policies, size)
    if deny := _first_deny(states):
        record["reason"] = ("denied for the planner role by " + str(deny.get("source")) + " policy "
                            + str(deny.get("rule") or deny.get("reason") or ""))
        return record
    for row in table:
        if canonical_model(row["model_id"], rows) == canonical and _effort_at_least(effort, row["effort"]):
            record.update(listed=True, matched=f"{row['model_id']}@{row['effort']} (gear {table_gear} planner table)")
            return record
    if allow := _first_user_allow(states):
        where = "planner preference" if allow["source"] == "preferred_seed" else "planner-role allow"
        record.update(listed=True, matched=f"{allow.get('rule')} ({where})")
        return record
    record["reason"] = f"{canonical}@{effort} is not in the accepted planner list for gear {gear}"
    return record


def describe(record: dict | None) -> str | None:
    """One line for `office inspect run`."""
    if not record:
        return None
    if not record.get("declared"):
        return "planner eligibility: no --orchestrator declared (not checked)"
    line = (f"planner eligibility: orchestrator {record['orchestrator']} "
            f"({record.get('canonical_model') or 'unknown model'}@{record['effort']}) | listed: "
            + ("yes, " + str(record["matched"]) if record["listed"] else "no, " + str(record["reason"])))
    if record.get("quote"):
        line += f" | user said: \"{record['quote'][:120]}\" -> {record.get('planner')}"
    return line


def resolve(record: dict, planner: str | None, quote: str | None, *, preset_dedicated: bool = False
            ) -> tuple[str, list[str]]:
    """The run's planner mode and notices, or a refusal. Runs before anything is written."""
    quote = (quote or "").strip() or None
    notices: list[str] = []
    if planner is None and quote:
        raise Usage("quote-without-planner", "--quote records the user's answer to the planner question, so it "
                    "needs --planner inline|dedicated", next_step='office start ... --planner inline|dedicated --quote "<words>"')
    if record["declared"] and record["listed"]:
        if planner == "dedicated":
            raise Refused("planner-listed", f"the orchestrator {record['orchestrator']} is already an accepted planner "
                          f"({record['matched']}), so it plans; no dedicated planner is queued",
                          next_step="drop --planner dedicated; the orchestrator writes the plan")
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
    if planner is None and preset_dedicated:
        notices.append("the gear preset's dedicated_planner is ignored: the orchestrator plans unless "
                       "--planner dedicated --quote is given (#1420)")
    return planner or "inline", notices
