"""Route benches: the route_cooldowns rows that keep a route out of routing, and how they end (#1454).

A bench is written when a route hits a usage limit or fails at runtime. It ends at its expiry, when the
provider's own usage probe shows quota again (a usage-limit bench only), or when a person clears it with
`office route health --clear`. The `reason` column says which kind a row is; a row written before the column
existed has none and only expires or is cleared by hand.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone

from office import db, state
from office.state import Refused
from office.util import parse_iso

# A usage limit with no parsed reset is the provider's rolling window, not the rest of the local day.
LIMIT_WINDOW = timedelta(hours=5)
# A bench younger than this is not lifted by a probe reading: the reading may predate the wall, and a route
# lifted at once and walled again within seconds is what the doubling cooldown exists to stop (#860).
LIFT_MIN_AGE = timedelta(minutes=5)
# Only a usage-limit bench is probe-lifted. A plain quota wall (a rate limit) can show headroom on the usage
# windows while still blocking, and an auth failure or credits wall is not about quota headroom at all.
PROBE_LIFTABLE = frozenset({"usage_limit"})
CLEARED_KIND = "route.bench_cleared"
RECOVERED_KIND = "route.recovered"


def record(con: sqlite3.Connection, key: str, expires_at: datetime | str, now: datetime, reason: str) -> None:
    """Write or refresh one bench. The caller holds the transaction."""
    expires = expires_at if isinstance(expires_at, str) else expires_at.isoformat()
    con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at, reason) VALUES(?,?,?,?) "
                "ON CONFLICT(route) DO UPDATE SET expires_at=excluded.expires_at, updated_at=excluded.updated_at, "
                "reason=excluded.reason", (key, expires, now.isoformat(), reason))


def source_of(key: str) -> str:
    """What a bench key names: a whole harness, a shared quota pool, or one route."""
    if key.endswith("/*"):
        return "harness"
    if key.startswith(("pool:", "verified-pool:")):
        return "pool"
    return "route"


def list_benches(con: sqlite3.Connection, now: datetime | None = None) -> list[dict]:
    """Every live bench, soonest expiry first."""
    now = now or datetime.now(timezone.utc)
    rows = con.execute("SELECT route, expires_at, updated_at, reason FROM route_cooldowns WHERE expires_at>? "
                       "ORDER BY expires_at, route", (now.isoformat(),)).fetchall()
    return [{"route": r[0], "reason": r[3] or "unknown", "expires_at": r[1], "updated_at": r[2],
             "source": source_of(r[0])} for r in rows]


def refuse_worker() -> None:
    """Lifting a bench is the orchestrator's call: a dispatched worker cannot (OFFICE_DISPATCH_ID or OFFICE_ROLE)."""
    if os.environ.get("OFFICE_DISPATCH_ID") or os.environ.get("OFFICE_ROLE"):
        raise Refused("worker-cannot-clear-bench", "a worker cannot clear a route bench; the orchestrator does",
                      next_step="stop and tell the orchestrator which route you need")


def _event_runs(con: sqlite3.Connection, run_id: str | None) -> list[dict]:
    """The runs an event about the shared table is written to: the named run, else every run still open."""
    ids = [run_id] if run_id else [r[0] for r in con.execute("SELECT id FROM runs")]
    return [run for run in (state.get_run(con, i) for i in ids) if run is not None and (run_id or not state.is_terminal(run))]


def clear(con: sqlite3.Connection, routes: list[str] | None, *, run_id: str | None = None,
          now: datetime | None = None) -> list[dict]:
    """Delete the named benches, or every bench when `routes` is None. Returns the rows removed and logs one
    `route.bench_cleared` event per row. Refuses a worker caller before reading or writing anything."""
    refuse_worker()
    now = now or datetime.now(timezone.utc)
    removed: list[dict] = []
    with db.transaction(con):
        live = {b["route"]: b for b in list_benches(con, now)}
        wanted = list(live) if routes is None else routes
        missing = [r for r in wanted if r not in live]
        if missing:
            raise Refused("no-such-bench", f"no live bench for {', '.join(missing)}",
                          next_step="office route health lists the live benches")
        runs = _event_runs(con, run_id)
        for key in wanted:
            con.execute("DELETE FROM route_cooldowns WHERE route=?", (key,))
            removed.append(live[key])
            for run in runs:
                state.emit(con, run, CLEARED_KIND, f"route bench {key} cleared by hand ({live[key]['reason']})",
                           payload={"route": key, "reason": live[key]["reason"], "expires_at": live[key]["expires_at"],
                                    "actor": "user"})
    return removed


def _quota_shows_headroom(candidate: dict) -> bool:
    from office import candidates
    quota = candidates.quota_for_candidate(candidate)
    if quota.get("status") != "ok" or quota.get("unlimited"):
        return False  # unknown or unavailable keeps the bench; "unlimited" is a declaration, not a reading
    remaining = quota.get("tightest_remaining_percent")
    return isinstance(remaining, (int, float)) and remaining > 0


def lift_recovered(con: sqlite3.Connection, run: dict, candidates: list[dict], *,
                   now: datetime | None = None) -> list[str]:
    """Lift each usage-limit bench on a candidate's route whose provider probe now shows quota left.

    `candidates` carry the probe reading routing already took (cached per harness, so this costs no extra probe).
    A probe that failed or cannot tell leaves the bench. Logs one `route.recovered` event for the lift."""
    from office import routing
    if not candidates:
        return []
    now = now or datetime.now(timezone.utc)
    by_key: dict[str, list[dict]] = {}
    for c in candidates:
        model = c.get("invocation_model_id") or c.get("model_id")
        for key in (routing.cooldown_key(c.get("harness"), model), *routing._demotion_keys(c)):
            by_key.setdefault(key, []).append(c)
    marks = ",".join("?" for _ in by_key)
    rows = con.execute(f"SELECT route, updated_at, reason FROM route_cooldowns WHERE expires_at>? AND route IN ({marks})",
                       (now.isoformat(), *by_key)).fetchall()
    ripe = {r[0]: r[1] for r in rows if r[2] in PROBE_LIFTABLE and parse_iso(r[1]) <= now - LIFT_MIN_AGE}
    lifted = {key: stamp for key, stamp in ripe.items() if any(_quota_shows_headroom(c) for c in by_key[key])}
    if not lifted:
        return []
    done: list[str] = []
    with db.transaction(con):
        for key, stamp in lifted.items():
            # The stamp guards a bench a concurrent writer refreshed after the read above.
            if con.execute("DELETE FROM route_cooldowns WHERE route=? AND updated_at=?", (key, stamp)).rowcount:
                done.append(key)
        if done and run.get("id"):
            state.emit(con, run, RECOVERED_KIND,
                       f"route bench lifted early ({', '.join(done)}): the usage probe shows quota available",
                       payload={"routes": done, "basis": "usage probe shows quota", "lifted_early": True})
    return done
