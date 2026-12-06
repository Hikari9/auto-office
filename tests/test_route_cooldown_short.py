"""Route cooldowns are short, repeat on a repeat hit and can be cleared (#1501 addendum).

Rico 2026-12-06: "The cool down should just take 10mins and should be revokable." A usage-limit wall that names the
provider's reset (16:00 UTC) used to bench the route until then, long after an account switch restored headroom.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from office import cooldowns, db as office_db, dispatch, routecmd
from office.state import OfficeError

NOW = datetime(2026, 12, 6, 3, 53, tzinfo=timezone.utc)
LIMIT_LOG = "Claude usage limit reached. hit your session limit · resets 12am (UTC)\n"
SONNET = "claude/claude-sonnet-5-5@high"


@pytest.fixture
def con(tmp_path, monkeypatch):
    db_path = tmp_path / "runs.db"
    real_connect = office_db.connect
    monkeypatch.setattr(office_db, "connect", lambda *a, **k: real_connect(db_path))
    c = real_connect(db_path)
    c.execute("INSERT INTO runs(id, phase, status, policy_json) VALUES ('r', 'executing', 'running', '{}')")
    c.commit()
    yield c
    c.close()


def _walled(con, tmp_path, did="D1"):
    log = tmp_path / f"{did}.log"
    log.write_text(LIMIT_LOG, encoding="utf-8")
    con.execute("INSERT INTO dispatches(id, run_id, role, kind, status, triple, harness, invocation_model_id, effort, "
                "log_path) VALUES (?, 'r', 'executor', 'executor', 'running', 'claude@2/claude-sonnet-5-5@high', "
                "'claude', 'claude-sonnet-5-5', 'high', ?)", (did, str(log)))
    con.commit()
    return con.execute("SELECT * FROM dispatches WHERE id=?", (did,)).fetchone()


def _run(con):
    return dict(con.execute("SELECT * FROM runs WHERE id='r'").fetchone())


def test_the_cooldown_is_ten_minutes_by_default_and_configurable():
    assert cooldowns.ttl(None) == timedelta(minutes=10)
    assert cooldowns.ttl({"quota": {"cooldown_minutes": 3}}) == timedelta(minutes=3)
    assert cooldowns.ttl({"quota": {"cooldown_minutes": "junk"}}) == timedelta(minutes=10)
    assert cooldowns.ttl({"quota": {"cooldown_minutes": 0}}) == timedelta(minutes=10)


def test_a_usage_limit_cools_for_ten_minutes_not_until_the_providers_reset(con, tmp_path):
    d = dict(_walled(con, tmp_path))
    dispatch._record_route_cooldown(con, _run(con), d, now=NOW)
    [row] = con.execute("SELECT route, expires_at FROM route_cooldowns").fetchall()
    assert datetime.fromisoformat(row["expires_at"]) == NOW + timedelta(minutes=10), row["expires_at"]
    assert [r["route"] for r in cooldowns.active(con, NOW + timedelta(minutes=9))] == [row["route"]]
    assert cooldowns.active(con, NOW + timedelta(minutes=10, seconds=1)) == []  # the next dispatch may try it


def test_a_repeat_hit_after_expiry_cools_the_route_again_for_ten_minutes(con, tmp_path):
    d = dict(_walled(con, tmp_path))
    dispatch._record_route_cooldown(con, _run(con), d, now=NOW)
    later = NOW + timedelta(minutes=11)
    assert cooldowns.active(con, later) == []
    dispatch._record_route_cooldown(con, _run(con), d, now=later)
    [row] = cooldowns.active(con, later)
    assert datetime.fromisoformat(row["expires_at"]) == later + timedelta(minutes=10)


def _cool(con, route, until):
    con.execute("INSERT INTO route_cooldowns(route, expires_at, updated_at) VALUES(?,?,?)",
                (route, until.isoformat(), NOW.isoformat()))
    con.commit()


def test_cooldown_list_and_clear_record_each_clear_in_route_audit(con):
    future = datetime.now(timezone.utc) + timedelta(hours=12)
    _cool(con, SONNET, future)
    _cool(con, "codex/gpt-6-luna@high", future)
    listed = routecmd.cooldown("list", None)
    assert {r["route"] for r in listed.data["cooldowns"]} == {SONNET, "codex/gpt-6-luna@high"}
    with pytest.raises(OfficeError):
        routecmd.cooldown("clear", SONNET)  # no quote
    with pytest.raises(OfficeError):
        routecmd.cooldown("clear", None, quote="x")  # neither a route nor --all
    cleared = routecmd.cooldown("clear", SONNET, quote="clear the stale Sonnet cooldown")
    assert [r["route"] for r in cleared.data["cleared"]] == [SONNET]
    assert {r["route"] for r in cooldowns.active(con)} == {"codex/gpt-6-luna@high"}
    [audit] = con.execute("SELECT phase, primary_route, disclosure_json FROM route_audit "
                          "WHERE phase='cooldown_clear'").fetchall()
    body = json.loads(audit["disclosure_json"])
    assert audit["primary_route"] == SONNET and body["quote"] == "clear the stale Sonnet cooldown"
    assert body["expires_at"] == future.isoformat()
    routecmd.cooldown("clear", None, all_=True, quote="clear them all")
    assert cooldowns.active(con) == []


def test_clear_by_route_also_ends_its_per_invocation_and_other_effort_keys(con):
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    for key in ("claude/claude-sonnet-5-5", "claude/claude-sonnet-5-5@medium", "claude/claude-opus-5-5@high"):
        _cool(con, key, future)
    cleared = routecmd.cooldown("clear", "claude/claude-sonnet-5-5", quote="x")
    assert {r["route"] for r in cleared.data["cleared"]} == {"claude/claude-sonnet-5-5", "claude/claude-sonnet-5-5@medium"}
    assert {r["route"] for r in cooldowns.active(con)} == {"claude/claude-opus-5-5@high"}
