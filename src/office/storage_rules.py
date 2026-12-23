"""The cross-run rules a write transaction may name: `db.transaction(con, run_id, rules=(...))`.

A rule covers a check that reads other runs' rows and then writes. The tuple `ORDER` is the one order the locks
are taken in, always after the run lock, so two transactions cannot deadlock. SQLite has one writer and ignores
all of this. The names live outside `office.storage` so callers and backends can share them.
"""
from __future__ import annotations

ROUTE_COOLDOWNS = "route-cooldowns"          # X1: route cooldowns and resets
ROUTE_CONCURRENCY = "route-concurrency"      # X2: route concurrency count and daily budget, checked then launched
ROUTE_PROBES = "route-probes"                # X3: one probe in flight per key
TRIAL_LIMITS = "trial-limits"                # X4: Hydrogen and Helium trial and canary limits
SESSION_BINDING = "session-binding"          # X5: a session or pane belongs to one run; root wake binding
OVERRIDE_RECEIPTS = "override-receipts"      # X6: override receipt used once
ROUTE_LEARNING = "route-learning"            # X7: audit compaction, eligibility, attributions, trial events
QUEUE = "queue"                              # X8: queue-wide state and issue items
REPOSITORY = "repository"                    # X9: runs that share one repository: start, settle, land, close, prune
CAPABILITY_TRUST = "capability-trust"        # X10: capability proofs and trust acts
WEB_COMMANDS = "web-commands"                # X11: web command receipts
SCHEMA_AND_MOVE = "schema-and-move"          # X12: schema migration and backend move (machine lock exclusive)

ORDER = (ROUTE_COOLDOWNS, ROUTE_CONCURRENCY, ROUTE_PROBES, TRIAL_LIMITS, SESSION_BINDING, OVERRIDE_RECEIPTS,
         ROUTE_LEARNING, QUEUE, REPOSITORY, CAPABILITY_TRUST, WEB_COMMANDS, SCHEMA_AND_MOVE)


# The sets a transaction names when it does more than one of these at once.
# It may pick a route and record a dispatch, or record the harness session of one.
DISPATCHING = (ROUTE_COOLDOWNS, ROUTE_CONCURRENCY, TRIAL_LIMITS, SESSION_BINDING, OVERRIDE_RECEIPTS, ROUTE_LEARNING)
# It moves a launch trial on and appends its trial event.
TRIAL_EVENTS = (TRIAL_LIMITS, ROUTE_LEARNING)
# It ends a run: trial outcomes and learned routing, session bindings, and the repository the run used.
RUN_END = (TRIAL_LIMITS, SESSION_BINDING, ROUTE_LEARNING, REPOSITORY)


def ordered(rules) -> tuple[str, ...]:
    """`rules` without repeats, in lock order. An unknown name raises ValueError."""
    named = set(rules)
    if unknown := named - set(ORDER):
        raise ValueError(f"unknown storage rule(s): {', '.join(sorted(unknown))}")
    return tuple(rule for rule in ORDER if rule in named)
