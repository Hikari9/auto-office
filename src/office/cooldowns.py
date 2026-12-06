"""Route availability cooldowns: short, repeating and revocable.

A usage-limit, rate-limit or quota wall takes its route out of routing for `quota.cooldown_minutes` (default 10). It
never waits out the provider's whole usage window: after the cooldown the next dispatch tries the route again, and a
repeat hit cools it for another short stretch. A person can list the active cooldowns and clear one with
`office route cooldown list|clear`; each clear is written to `route_audit`. Rico 2026-12-06: "The cool down should just
take 10mins and should be revokable." (a Sonnet wall at 03:53 UTC benched the route until 16:00 UTC after an
account switch had already restored headroom.)
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

DEFAULT_MINUTES = 10.0


def ttl(cfg: dict | None) -> timedelta:
    """How long one wall keeps its route out of routing."""
    raw = ((cfg or {}).get("quota") or {}).get("cooldown_minutes", DEFAULT_MINUTES)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        minutes = DEFAULT_MINUTES
    return timedelta(minutes=minutes if minutes > 0 else DEFAULT_MINUTES)


def active(con, now: datetime | None = None) -> list[dict]:
    """The cooldowns still in force, soonest expiry first."""
    now_s = (now or datetime.now(timezone.utc)).isoformat()
    return [dict(r) for r in con.execute(
        "SELECT route, expires_at, updated_at FROM route_cooldowns WHERE expires_at>? ORDER BY expires_at, route",
        (now_s,))]


def _matches(key: str, ident: str) -> bool:
    """A cooldown key the user named: the exact key, the route without its effort (the per-invocation key), or any
    effort of a route named without one."""
    if key == ident:
        return True
    base = ident.rsplit("@", 1)[0] if "/" in ident and "@" in ident.split("/", 1)[1] else ident
    return key == base or key.startswith(base + "@")


def clear(con, ident: str | None, *, all_: bool, quote: str | None, now: datetime | None = None) -> list[dict]:
    """Remove the matching active cooldowns and record each removal in route_audit. Caller holds the transaction."""
    rows = [r for r in active(con, now) if all_ or _matches(r["route"], ident or "")]
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    from office import route_learning
    from office.util import dumps
    route_learning.ensure_schema(con)
    for r in rows:
        con.execute("DELETE FROM route_cooldowns WHERE route=?", (r["route"],))
        con.execute("INSERT INTO route_audit(id, run_id, task_id, role, phase, plan_version, decision_hash, "
                    "policy_version, learner_version, seed, primary_route, dispatched_route, explored, disclosure_json, "
                    "created_at) VALUES(?,NULL,NULL,NULL,'cooldown_clear',NULL,NULL,NULL,NULL,NULL,?,NULL,0,?,?)",
                    ("RA" + uuid.uuid4().hex[:12], r["route"],
                     dumps({"action": "cooldown_clear", "route": r["route"], "expires_at": r["expires_at"],
                            "set_at": r["updated_at"], "quote": quote, "all": all_}), stamp))
    return rows
