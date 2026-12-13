"""Route availability cooldowns: short, repeating and revocable.

A usage-limit, rate-limit or quota wall takes its route out of routing for `quota.cooldown_minutes` (default 10). It
never waits out the provider's whole usage window on a log signature alone: after the cooldown the next dispatch tries the route again, and a
repeat hit cools it for another short stretch. A person can list the active cooldowns and clear one with
`office route cooldown list|clear`; each clear is written to `route_audit`. Rico 2026-12-06: "The cool down should just
take 10mins and should be revokable." (a Sonnet wall at 03:53 UTC benched the route until 16:00 UTC after an
account switch had already restored headroom.)

One exception (#1606, Rico 2026-12-13): while the harness's quota probe reads OUT and gives a parseable future reset
time, the wall lasts until that reset, because a retry before it only fails again. Such a cooldown is released by any
success on the route, by `office route cooldown clear`, and by a re-probe that no longer reads OUT.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

DEFAULT_MINUTES = 10.0
OUT_STATUSES = frozenset({"out", "exhausted"})


def ttl(cfg: dict | None) -> timedelta:
    """How long one wall keeps its route out of routing."""
    raw = ((cfg or {}).get("quota") or {}).get("cooldown_minutes", DEFAULT_MINUTES)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        minutes = DEFAULT_MINUTES
    return timedelta(minutes=minutes if minutes > 0 else DEFAULT_MINUTES)


def quota_out(quota: dict | None) -> bool:
    """Whether a quota probe reading says the harness has nothing left: an out/exhausted status, or a readable
    percent at or below zero. A missing, unknown or unreadable reading is never OUT."""
    if not isinstance(quota, dict):
        return False
    if str(quota.get("status") or "").lower() in OUT_STATUSES:
        return True
    percent = quota.get("tightest_remaining_percent")
    return (quota.get("status") == "ok" and isinstance(percent, (int, float)) and not isinstance(percent, bool)
            and percent <= 0)


def parse_reset(value, now: datetime | None = None) -> datetime | None:
    """A probe's reset_time as an aware UTC time still in the future (ISO text, or epoch seconds), else None."""
    now = now or datetime.now(timezone.utc)
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            at = datetime.fromtimestamp(value, timezone.utc)
        else:
            at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return at if at > now else None


def bench(con, key: str, expires: datetime, now: datetime, *, until_reset: bool = False) -> None:
    """Set one cooldown row. `until_reset` marks it as lasting until the probe's reset time, so a later re-probe that no
    longer reads OUT can release it (`release_recovered`); any other bench of the key drops that mark."""
    con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(route) DO UPDATE SET expires_at=excluded.expires_at, updated_at=excluded.updated_at",
                (key, expires.astimezone(timezone.utc).isoformat(), now.isoformat()))
    if until_reset:
        con.execute("CREATE TABLE IF NOT EXISTS route_cooldown_resets(route TEXT PRIMARY KEY)")
        con.execute("INSERT OR IGNORE INTO route_cooldown_resets(route) VALUES(?)", (key,))
    elif _has_marks(con):
        con.execute("DELETE FROM route_cooldown_resets WHERE route=?", (key,))


def _has_marks(con) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='route_cooldown_resets'").fetchone())


def until_reset_routes(con, now: datetime | None = None) -> list[str]:
    """The live cooldown keys set to last until a probe's reset time."""
    if not _has_marks(con):
        return []
    return [r[0] for r in con.execute(
        "SELECT c.route FROM route_cooldowns c JOIN route_cooldown_resets m ON m.route=c.route WHERE c.expires_at>? "
        "ORDER BY c.route", ((now or datetime.now(timezone.utc)).isoformat(),))]


def release(con, keys: list[str]) -> None:
    """Drop these cooldowns outright. Caller holds the transaction."""
    marks = _has_marks(con)
    for key in keys:
        con.execute("DELETE FROM route_cooldowns WHERE route=?", (key,))
        if marks:
            con.execute("DELETE FROM route_cooldown_resets WHERE route=?", (key,))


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


def expiry(cfg: dict | None, reset: datetime | None, now: datetime) -> datetime:
    """When a wall benches its route until: the probe's reset time while the probe reads OUT (the caller passes it
    only then), else `ttl` from now. A reset in the past never benches."""
    return reset if reset and reset > now else now + ttl(cfg)


def clear(con, ident: str | None, *, all_: bool, quote: str | None, now: datetime | None = None) -> list[dict]:
    """Remove the matching active cooldowns and record each removal in route_audit. Caller holds the transaction."""
    rows = [r for r in active(con, now) if all_ or _matches(r["route"], ident or "")]
    release(con, [r["route"] for r in rows])
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    from office import route_learning
    from office.util import dumps
    route_learning.ensure_schema(con)
    for r in rows:
        con.execute("INSERT INTO route_audit(id, run_id, task_id, role, phase, plan_version, decision_hash, "
                    "policy_version, learner_version, seed, primary_route, dispatched_route, explored, disclosure_json, "
                    "created_at) VALUES(?,NULL,NULL,NULL,'cooldown_clear',NULL,NULL,NULL,NULL,NULL,?,NULL,0,?,?)",
                    ("RA" + uuid.uuid4().hex[:12], r["route"],
                     dumps({"action": "cooldown_clear", "route": r["route"], "expires_at": r["expires_at"],
                            "set_at": r["updated_at"], "quote": quote, "all": all_}), stamp))
    return rows
