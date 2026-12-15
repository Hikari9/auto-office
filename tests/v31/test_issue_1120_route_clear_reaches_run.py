"""#1120: `office route clear` reaches a run that pinned the rule at start.

Routing reads the user and repo policy live; the run's pinned `routing.user_policy` is never merged in
beside it. A rule cleared after `office start` therefore stops applying at the run's next decision,
whether the rule was an allow or a deny. Unit tier: the World fixture's isolated home, a real runs.db."""

from test_route_discovery_consumer_contract import World, world  # noqa: F401 (world is a fixture)

from office import candidates, route_policy, route_probe, routecmd

SOL_MEDIUM = "codex/gpt-6.1-sol@medium"  # neutral: only a user deny blocks it


def _cand(spec):
    return route_probe.candidate_from_spec(spec)


def _role_denied(decision):
    return {r["candidate"] for r in decision["rejected"] if r.get("category") == "role-deny"}


def test_a_standing_deny_still_blocks_a_route_for_a_pinned_run(world):
    routecmd.change("deny", role="executor", route=SOL_MEDIUM)
    assert world.sol["medium"] in _role_denied(world.decide(exact=world.sol["medium"], config=world.config))


def test_a_standing_deny_still_refuses_the_probe_of_a_pinned_run(world):
    routecmd.change("deny", role="executor", route=SOL_MEDIUM)
    assert route_probe._denial(_cand(SOL_MEDIUM), world.run, world.config)[0] == "route-denied"
