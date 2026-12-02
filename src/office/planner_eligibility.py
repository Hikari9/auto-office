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

from office import config as cfg, executor_slates, route_policy, shipped_catalog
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
    return list(shipped_catalog.load().get("models") or [])


def canonical_model(model: str, rows: list[dict] | None = None) -> str | None:
    """The catalog's concrete model id for a route's model, or None when the catalog does not know it.

    A row matches on its `model_id` or its `invocation_model_id`; an alias row (`claude/opus`) resolves to its
    invocation model, so a Hermes, a Claude and an alias route for one model compare equal.
    """
    bare = _bare(model)
    for row in _rows() if rows is None else rows:
        if bare in (_bare(row.get("model_id")), _bare(row.get("invocation_model_id"))):
            return _bare(row.get("invocation_model_id") or row.get("model_id"))
    return None


def _effort_at_least(effort: str, floor: str) -> bool:
    return route_policy.EFFORTS.index(effort) >= route_policy.EFFORTS.index(floor)


def _user_seed(config: dict) -> list[dict]:
    """The user's planner preference: the effective seed unless it is the shipped default."""
    seed = ((config.get("roles") or {}).get("planner") or {}).get("preferred_seed") or []
    default = ((cfg.load_yaml(cfg.default_config_path()) or {}).get("roles") or {}).get("planner") or {}
    return [] if seed == (default.get("preferred_seed") or []) else [e for e in seed if isinstance(e, dict)]


def _accepted(table: list[dict], seed: list[dict], policies: list[dict]) -> list[str]:
    out = [f"{row['model_id']}@{row['effort']} or higher" for row in table]
    out += [f"{e['harness']}/{e['model_id']}@{e['effort']}" for e in seed
            if e.get("harness") and e.get("model_id") and e.get("effort")]
    out += route_policy.allow_specs("planner", policies[1:])
    return list(dict.fromkeys(out))


def undeclared() -> dict:
    return {"declared": False, "listed": None}


def check(config: dict, gear: str, orchestrator: str) -> dict:
    """The eligibility record of a declared orchestrator route on this gear. ValueError on an unparseable route."""
    harness, model, effort = parse_orchestrator(orchestrator)
    rows = _rows()
    canonical = canonical_model(model, rows)
    table_gear = _TABLE_GEAR.get(gear, gear)
    table = executor_slates.planner_seed(table_gear)
    seed = _user_seed(config)
    policies = [route_policy.preferred_seed_policy("planner", seed), route_policy.user_policy(config)]
    record = {"declared": True, "orchestrator": f"{harness}/{model}@{effort}", "harness": harness, "model": model,
              "canonical_model": canonical, "effort": effort, "gear": gear, "table_gear": table_gear,
              "listed": False, "matched": None, "reason": None,
              "accepted": _accepted(table, seed, policies)}
    if canonical is None:
        record["reason"] = f"model {model} is not in the catalog"
        return record
    size = gear if gear in route_policy.SIZES else ("XL" if gear == "greenfield" else None)
    # The harness never counts: judge the model+effort on every harness the catalog has it under.
    # The bare invocation id keeps Hermes' provider-credential probe out of a question about policy.
    cands = [{"harness": row.get("invocation_harness"), "model_id": row.get("model_id"),
              "invocation_model_id": _bare(row.get("invocation_model_id")), "effort": effort}
             for row in rows if canonical_model(row.get("model_id"), rows) == canonical]
    states = [route_policy.effective_role_state(c, "planner", policies, size) for c in cands]
    if deny := next((s for s in states if s["state"] == "deny"), None):
        record["reason"] = ("denied for the planner role by " + str(deny.get("source")) + " policy "
                            + str(deny.get("rule") or deny.get("reason") or ""))
        return record
    for row in table:
        if canonical_model(row["model_id"], rows) == canonical and _effort_at_least(effort, row["effort"]):
            record.update(listed=True, matched=f"{row['model_id']}@{row['effort']} (gear {table_gear} planner table)")
            return record
    if allow := next((s for s in states if s["state"] == "allow" and s.get("source") not in ("shipped", "default")), None):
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
