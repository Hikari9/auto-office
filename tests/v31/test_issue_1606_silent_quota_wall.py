"""#1606: a reviewer or worker that fails silently (a canary it never acknowledged, an empty reply, a nonzero exit with no
reply) on a harness whose quota probe reads OUT, or whose log or pane tail holds a quota line, hit a quota wall. Its
failure reason carries [quota] and rules out the harness, its route is cooled until the probe's reset time (else the
cooldown ttl), and the pane tail is kept before the pane goes. Scripted probe readings; no real model or live probe.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from office import candidates, contract, cooldowns, db, discovery, dispatch, gates, state  # noqa: F401  (discovery binds state.get_run at import: import it before any patch)
from tests import portable_db  # noqa: E402

NOW = datetime(2026, 12, 13, 3, 0, tzinfo=timezone.utc)
KEY = "codex/luna"
TRIPLE = "codex@1/luna@high"
WALL_LINE = "You've hit your usage limit. Try again at 9:00 PM."


class _Parsed:
    valid, errors, verdict, coverage_only = False, ["no reply file"], None, False


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OFFICE_QUOTA_PROBE", "off")  # an unscripted harness reads unknown

    def live(*_a, **_k):
        raise AssertionError("a live quota probe ran")
    monkeypatch.setattr(candidates, "_run_probe", live)


def _probe(monkeypatch, mode, reset=None):
    """Script codex's quota reading: 'out' (0%), 'ok' (40%), or 'unknown'. `reset` adds the probe's reset_time."""
    if mode == "unknown":
        return
    percent = {"out": 0, "ok": 40}[mode]
    if reset is None:
        monkeypatch.setenv("OFFICE_QUOTA_FIXTURE", json.dumps({"codex": percent}))
        return
    monkeypatch.setattr(candidates, "probe_quota", lambda adapter: {"status": "ok", "tightest_remaining_percent": percent,
                                                                    "reset_time": reset})


@pytest.fixture
def settle(tmp_path, monkeypatch):
    """_settle_review for one ended reviewer with no reply, every outside effect recorded."""
    con = db.connect(tmp_path / "runs.db")
    portable_db.foreign_keys_off(con)
    ddir = tmp_path / "D1"
    ddir.mkdir()
    log = tmp_path / "D1.log"
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) VALUES('G1','R1','lane',"
                "'convergence_review','k','running','2026-01-01')")
    run = {"id": "R1", "office_version": "3.1", "repo_root": str(tmp_path), "policy_json": "{}"}
    seen = {"reclaimed": [], "tail_at_reclaim": []}

    def reclaim(run_, did, **kw):
        seen["reclaimed"].append(did)
        seen["tail_at_reclaim"].append((ddir / gates.CANARY_TAIL).is_file())
        return "closed"
    monkeypatch.setattr(contract, "is_convergence", lambda run_: True)
    monkeypatch.setattr(dispatch, "reclaim_pane", reclaim)
    monkeypatch.setattr(dispatch, "backfill_session", lambda *a, **k: None)
    monkeypatch.setattr(dispatch, "was_revoked", lambda *a, **k: False)
    monkeypatch.setattr(gates, "_note_headless_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_reviewer_pane_terminal_without_reply", lambda *a, **k: None)
    monkeypatch.setattr(gates, "_pane_quota_wall", lambda *a, **k: None)
    monkeypatch.setattr(state, "get_run", lambda con_, rid: run)
    monkeypatch.setattr(dispatch, "_pane_snapshot", lambda *a, **k: "")  # never a real herdr

    def go(*, classification="success", exit_code=0, log_text="", launched=True, canary=None, tail=None, deferred=False):
        con.execute("DELETE FROM dispatches")
        con.execute("DELETE FROM route_cooldowns")
        for name in (gates.CANARY_FAILED, gates.CANARY_TAIL):
            (ddir / name).unlink(missing_ok=True)
        con.execute("INSERT INTO dispatches(id, run_id, gate_id, kind, role, triple, harness, invocation_model_id, "
                    "launcher, pane_id, status, terminal_classification, exit_code, ended_at, route_json, "
                    "started_at, launched_at, log_path) VALUES('D1','R1','G1','reviewer','code_reviewer',?,'codex','luna','herdr','w1:p1',"
                    "'exited',?,?,'2026-01-01','{}','2026-01-01',?,?)",
                    (TRIPLE, classification, exit_code, "2026-01-01" if launched else None, str(log)))
        log.write_text(log_text, encoding="utf-8")
        if canary:
            (ddir / gates.CANARY_FAILED).write_text(canary)
        if tail:
            (ddir / gates.CANARY_TAIL).write_text(tail)
        a = gates._Attempt(run=run, gate={"id": "G1", "task_id": None, "scope": "L-T1"}, role="code_reviewer",
                           plan_review=False, visual=False, profile_kind="reviewer", screenshots=[], triple=TRIPLE,
                           dispatch_id="D1", pinned=False, cooled_pin=None, failures=[], attempts=[], producer=None,
                           ddir=ddir, drop_cwd=tmp_path)
        outcome, step = gates._settle_review(con, a, guard=None, before=None, snapshot=None)
        if deferred:
            assert step is None, "no automatic fallback for host-busy timeout"
            return outcome, [dict(r) for r in cooldowns.active(con)]
        assert outcome is None and step and step["dispatch_id"] == "D1", "the next route runs"
        failure = json.loads(con.execute("SELECT route_json FROM dispatches WHERE id='D1'").fetchone()[0])[
            "review_attempt"]["failure"]
        return failure, [dict(r) for r in cooldowns.active(con)]
    yield go, con, ddir, seen
    con.close()


CANARY = f"{TRIPLE}: canary: reviewer never acknowledged its brief (no nonce in ack.txt within 90s of launch)"
FAILURES = {
    "canary": dict(classification="canary", canary=CANARY),
    "empty": dict(),
    "nonzero": dict(classification="nonzero", exit_code=1),
}


@pytest.mark.parametrize("kind", FAILURES)
def test_a_silent_failure_with_the_probe_out_is_a_harness_wide_quota_wall_with_a_cooldown(settle, monkeypatch, kind):
    go, con, ddir, seen = settle
    _probe(monkeypatch, "out")
    failure, cooled = go(**FAILURES[kind])
    assert "[quota: probe OUT]" in failure["reason"], failure
    assert failure["harness_wide"] is True
    assert failure["class"] == ("wall" if kind != "empty" else "silent")
    assert [c["route"] for c in cooled] == [KEY], "the invocation key is benched for every run"
    assert gates.route_exclusions([{"triple": TRIPLE, "harness": "codex", "failure": failure}]) >= {TRIPLE, "harness:codex"}


@pytest.mark.parametrize("probe", ["ok", "unknown"])
@pytest.mark.parametrize("kind", FAILURES)
def test_a_silent_failure_with_the_probe_ok_or_unknown_and_no_signature_keeps_its_plain_reason(settle, monkeypatch,
                                                                                               kind, probe):
    go, con, ddir, seen = settle
    _probe(monkeypatch, probe)
    failure, cooled = go(log_text="thinking\nworking\n", **FAILURES[kind])
    assert "[quota" not in failure["reason"] and not failure.get("harness_wide")
    assert not cooled, "no cooldown without evidence of a wall"
    assert failure["class"] == {"canary": "launch", "empty": "silent", "nonzero": "launch"}[kind]


def test_the_plain_reasons_are_unchanged(settle, monkeypatch):
    go, *_ = settle
    assert go(**FAILURES["canary"])[0]["reason"] == CANARY
    assert go()[0]["reason"] == f"{TRIPLE}: no reply, the session ended with an empty reply and was not re-prompted"
    assert go(classification="nonzero", exit_code=1)[0]["reason"] == f"{TRIPLE}: exit 1 (nonzero) with no reply"


@pytest.mark.parametrize("kind", ["empty", "nonzero"])
def test_a_quota_line_in_the_log_tail_is_a_wall_whatever_the_probe_reads(settle, monkeypatch, kind):
    go, con, ddir, seen = settle
    _probe(monkeypatch, "ok")
    failure, cooled = go(log_text=f"starting\n{WALL_LINE}\n", **FAILURES[kind])
    assert "[quota" in failure["reason"] and failure["harness_wide"] is True
    assert [c["route"] for c in cooled] == [KEY]
    expires = datetime.fromisoformat(cooled[0]["expires_at"])
    assert timedelta(minutes=9) < expires - datetime.now(timezone.utc) <= timedelta(minutes=10), "the ttl, not a reset"


def test_a_quota_line_in_the_saved_canary_tail_is_a_wall(settle, monkeypatch):
    go, con, ddir, seen = settle
    _probe(monkeypatch, "unknown")
    failure, cooled = go(tail="› working\n" + WALL_LINE + "\n› ", **FAILURES["canary"])
    assert f"[quota: {WALL_LINE}]" in failure["reason"] and failure["harness_wide"] is True
    assert [c["route"] for c in cooled] == [KEY]


def test_host_busy_timeout_holds_review_without_route_failure_or_cooldown(settle, monkeypatch):
    go, con, ddir, _ = settle
    _probe(monkeypatch, "ok")
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({
        "sample": {"busy_at_timeout": True, "timeout_load_per_cpu": 0.95}
    }))
    outcome, cooled = go(deferred=True, **FAILURES["canary"])
    from office import convergence

    assert outcome["status"] == contract.DEFERRED and outcome["verdict"] is None
    assert outcome["status"] not in convergence.FALLBACK_STATUSES and not outcome.get("exhausted")
    assert "office resume" in outcome["summary"]
    assert "no route cooldown or fallback" in outcome["summary"]
    assert outcome["env_failures"] == 0 and not cooled
    assert con.execute("SELECT env_failures FROM gates WHERE id='G1'").fetchone()[0] == 0
    assert not con.execute("SELECT attribution FROM dispatches WHERE id='D1'").fetchone()[0]
    assert con.execute("SELECT kind FROM events WHERE kind='review.canary_deferred'").fetchone()


def test_host_busy_does_not_grant_legacy_orchestrator_fallback(settle, monkeypatch):
    go, con, ddir, _ = settle
    monkeypatch.setattr(contract, "is_convergence", lambda run_: False)
    _probe(monkeypatch, "ok")
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({
        "sample": {"busy_at_timeout": True, "timeout_load_per_cpu": 0.95}
    }))
    failure, cooled = go(**FAILURES["canary"])
    assert failure["class"] == "launch" and not cooled
    assert not con.execute("SELECT 1 FROM events WHERE kind='review.canary_deferred'").fetchone()


def test_host_busy_does_not_hide_verified_quota_wall(settle, monkeypatch):
    go, _, ddir, _ = settle
    _probe(monkeypatch, "out")
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({
        "sample": {"busy_at_timeout": True, "timeout_load_per_cpu": 0.95}
    }))
    failure, cooled = go(**FAILURES["canary"])
    assert failure["class"] == "wall" and failure["harness_wide"]
    assert "[quota: probe OUT]" in failure["reason"]
    assert [c["route"] for c in cooled] == [KEY]


def test_narration_above_the_tail_never_reads_as_a_wall(tmp_path, monkeypatch):
    log = tmp_path / "D1.log"
    d = {"id": "D1", "terminal_classification": "nonzero", "log_path": str(log)}
    run = {"id": "R1"}
    log.write_text("I reviewed the quota and rate limit handling\n" + "".join(f"step {i}\n" for i in range(8)))
    assert dispatch._quota_wall(run, d) is None
    log.write_text("I reviewed the quota and rate limit handling\n" + "".join(f"step {i}\n" for i in range(4)) + WALL_LINE)
    assert dispatch._quota_wall(run, d) == WALL_LINE
    assert dispatch._quota_wall(run, {**d, "terminal_classification": "success"}) is None
    log.write_text("step\n" * 8)
    assert dispatch._quota_wall(run, {**d, "terminal_classification": "success"}, silent=True, tail=WALL_LINE) == WALL_LINE


def test_a_dispatch_that_never_launched_is_not_probed_or_cooled(settle, monkeypatch):
    go, con, ddir, seen = settle
    _probe(monkeypatch, "out")
    failure, cooled = go(launched=False)
    assert "quota" not in failure["reason"] and not cooled


def test_the_failure_is_the_same_under_the_pinned_v31_contract(settle, monkeypatch):
    go, con, ddir, seen = settle
    monkeypatch.setattr(contract, "is_convergence", lambda run_: False)
    _probe(monkeypatch, "out")
    failure, cooled = go(**FAILURES["canary"])
    assert "[quota: probe OUT]" in failure["reason"] and failure["harness_wide"] and [c["route"] for c in cooled] == [KEY]


# ------------------------------------------------------------------ the canary tail

def test_await_canary_keeps_the_bounded_tail_before_the_pane_is_reclaimed_and_the_event_points_at_it(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "runs.db")
    portable_db.foreign_keys_off(con)
    ddir = tmp_path / "D1"
    ddir.mkdir()
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "N0NCE", "launched_at": 0,
                                                        "sample": {"window": 0.05, "first_ack_window": 0.05}}))
    log = tmp_path / "D1.log"
    log.write_text("\n".join(f"line {i} " + "x" * 400 for i in range(200)) + "\n\n" + WALL_LINE + "\n")
    con.execute("INSERT INTO dispatches(id, run_id, gate_id, kind, role, triple, harness, launcher, status, started_at, "
                "launched_at, log_path) VALUES('D1','R1','G1','reviewer','code_reviewer',?,'codex','sync','running',"
                "'2026-01-01','2026-01-01',?)", (TRIPLE, str(log)))
    run = {"id": "R1", "office_version": "3.1", "repo_root": str(tmp_path), "policy_json": "{}"}
    order = []
    monkeypatch.setattr(dispatch, "stop_dispatch", lambda *a, **k: order.append("stop"))
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda *a, **k: order.append(("reclaim", (ddir / gates.CANARY_TAIL).is_file())))
    monkeypatch.setattr(gates, "canary_window", lambda *a, **k: (0.05, 0.0, 0.05))
    monkeypatch.setattr(gates, "canary_deadline_seconds", lambda *a, **k: 0.05)
    monkeypatch.setattr(gates, "_canary_start", lambda d, rec: 0.0)
    events = []
    monkeypatch.setattr(state, "emit", lambda con_, run_, kind, summary, **kw: events.append((kind, kw.get("payload"))))
    reason = gates.await_canary(con, run, "D1", ddir)
    assert reason and "never acknowledged" in reason
    tail = (ddir / gates.CANARY_TAIL).read_text()
    assert len(tail.encode()) <= gates.CANARY_TAIL_BYTES + 1 and tail.rstrip().endswith(WALL_LINE)
    assert len([ln for ln in tail.splitlines() if ln.strip()]) <= gates.CANARY_TAIL_LINES
    assert ("reclaim", True) in order, "the tail was written before the pane was reclaimed"
    (payload,) = [p for k, p in events if k == "review.canary_failed"]
    assert payload["tail"] == str(ddir / gates.CANARY_TAIL)
    con.close()


# ------------------------------------------------------------------ expiry, re-probe, success

@pytest.fixture
def walled(tmp_path, monkeypatch):
    real_connect = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(tmp_path / "runs.db"))
    con = real_connect(tmp_path / "runs.db")
    con.execute("INSERT INTO runs(id, phase, status, policy_json) VALUES ('r', 'executing', 'running', '{}')")
    con.execute("INSERT INTO dispatches(id, run_id, role, kind, status, triple, harness, invocation_model_id, effort, "
                "launched_at, started_at) VALUES ('D1', 'r', 'code_reviewer', 'reviewer', 'running', ?, 'codex', 'luna', "
                "'high', '2026-01-01', '2026-01-01')", (TRIPLE,))
    con.commit()
    yield con, dict(con.execute("SELECT * FROM runs WHERE id='r'").fetchone()), dict(con.execute(
        "SELECT * FROM dispatches WHERE id='D1'").fetchone())
    con.close()


def _expiry(con):
    return datetime.fromisoformat(con.execute("SELECT expires_at FROM route_cooldowns WHERE route=?", (KEY,)).fetchone()[0])


def test_a_wall_lasts_until_the_probes_future_reset_while_it_reads_out_else_the_ttl(walled):
    con, run, d = walled
    now = datetime.now(timezone.utc)
    reset = now + timedelta(hours=3)
    dispatch._record_route_cooldown(con, run, d, now=now, reset=reset)
    assert _expiry(con) == reset.astimezone(timezone.utc)
    for missing in (None, now - timedelta(minutes=1)):
        dispatch._record_route_cooldown(con, run, d, now=now, reset=missing)
        assert _expiry(con) == now + cooldowns.ttl(None), "no usable reset: the ttl"
    assert cooldowns.parse_reset("not a time") is None and cooldowns.parse_reset("") is None
    assert cooldowns.parse_reset((now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")) is not None
    assert cooldowns.parse_reset((now - timedelta(hours=1)).isoformat()) is None


def test_the_wall_reads_the_probes_reset_time_only_while_it_is_out(walled, monkeypatch):
    con, run, d = walled
    reset = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
    _probe(monkeypatch, "out", reset=reset.isoformat())
    assert dispatch._wall_reset(d) == reset
    assert dispatch._quota_wall(run, {**d, "terminal_classification": "nonzero"}).startswith("probe OUT, resets ")
    _probe(monkeypatch, "ok", reset=reset.isoformat())
    assert dispatch._wall_reset(d) is None and dispatch._quota_wall(run, {**d, "terminal_classification": "nonzero"}) is None


def test_a_re_probe_that_no_longer_reads_out_releases_an_until_reset_cooldown(walled, monkeypatch):
    con, run, d = walled
    now = datetime.now(timezone.utc)
    dispatch._record_route_cooldown(con, run, d, now=now, reset=now + timedelta(hours=3))
    con.commit()
    _probe(monkeypatch, "out")
    assert dispatch.release_recovered_cooldowns(con) == [] and cooldowns.active(con), "still out: stays benched"
    monkeypatch.delenv("OFFICE_QUOTA_FIXTURE")  # back to the hermetic, disabled probe: unknown
    _probe(monkeypatch, "unknown")
    assert dispatch.release_recovered_cooldowns(con) == [] and cooldowns.active(con), "unreadable: stays benched"
    _probe(monkeypatch, "ok")
    assert dispatch.release_recovered_cooldowns(con) == [KEY]
    assert cooldowns.active(con) == [] and cooldowns.until_reset_routes(con) == []


def test_a_ttl_cooldown_is_not_released_by_a_re_probe(walled, monkeypatch):
    con, run, d = walled
    dispatch._record_route_cooldown(con, run, d)
    con.commit()
    _probe(monkeypatch, "ok")
    assert dispatch.release_recovered_cooldowns(con) == [] and [c["route"] for c in cooldowns.active(con)] == [KEY]


def test_a_later_ttl_wall_on_the_route_drops_its_until_reset_mark(walled, monkeypatch):
    con, run, d = walled
    now = datetime.now(timezone.utc)
    dispatch._record_route_cooldown(con, run, d, now=now, reset=now + timedelta(hours=3))
    dispatch._record_route_cooldown(con, run, d, now=now)
    assert cooldowns.until_reset_routes(con) == []


def test_a_success_and_office_route_cooldown_clear_both_release_it(walled, monkeypatch):
    con, run, d = walled
    now = datetime.now(timezone.utc)
    dispatch._record_route_cooldown(con, run, d, now=now, reset=now + timedelta(hours=3))
    con.commit()
    dispatch._finish("D1", 0, None, "success", 1.0)
    assert cooldowns.active(con) == []
    dispatch._record_route_cooldown(con, run, d, now=now, reset=now + timedelta(hours=3))
    con.commit()
    assert [r["route"] for r in cooldowns.clear(con, KEY, all_=False, quote="q")] == [KEY]
    assert cooldowns.active(con) == [] and cooldowns.until_reset_routes(con) == []


def test_a_worker_that_ends_nonzero_with_the_probe_out_takes_the_quota_wall_path(walled, monkeypatch):
    con, run, d = walled
    reset = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
    _probe(monkeypatch, "out", reset=reset.isoformat())
    dispatch._finish("D1", 1, None, "nonzero", 7.5)
    assert _expiry(con) == reset and cooldowns.until_reset_routes(con) == [KEY]
    assert con.execute("SELECT wall_clock_seconds FROM dispatches WHERE id='D1'").fetchone()[0] == 7.5


def test_a_worker_that_ends_nonzero_with_the_probe_ok_is_not_cooled(walled, monkeypatch):
    con, run, d = walled
    _probe(monkeypatch, "ok")
    dispatch._finish("D1", 1, None, "nonzero", 1.0)
    assert cooldowns.active(con) == []


FIXED = "2030-06-01T12:00:00+00:00"
NEXT = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)  # not a parametrize value: ids stay stable


@pytest.mark.parametrize("data,expected", [
    ({"tightest_remaining_percent": 0, "session_resets_at": FIXED}, FIXED),  # claude-usage.py
    ({"tightest_remaining_percent": 0, "session_reset_at": 1_900_000_000}, 1_900_000_000),  # codex-usage.py
    ({"tightest_remaining_percent": 0, "reset_time": "2030-01-01T00:00:00Z", "session_resets_at": "x"}, "2030-01-01T00:00:00Z"),
    ({"tightest_remaining_percent": 0, "window_reset_at": "2030-01-01T00:00:00Z"}, "2030-01-01T00:00:00Z"),
    # the window with the least left governs; a tie goes to the weekly window
    ({"tightest_remaining_percent": 0, "session_remaining_percent": 40, "session_resets_at": "S",
      "weekly_remaining_percent": 0, "weekly_resets_at": "W"}, "W"),
    ({"tightest_remaining_percent": 0, "session_remaining_percent": 0, "session_resets_at": "S",
      "weekly_remaining_percent": 55, "weekly_resets_at": "W"}, "S"),
    ({"tightest_remaining_percent": 0, "session_remaining_percent": 0, "session_resets_at": "S",
      "weekly_remaining_percent": 0, "weekly_resets_at": "W"}, "W"),
    ({"tightest_remaining_percent": 0, "weekly_resets_at": "W"}, "W"),
    ({"tightest_remaining_percent": 0}, None),
    ({"tightest_remaining_percent": 0, "session_resets_at": "  ", "reset_time": True}, None),
])
def test_the_probe_normaliser_carries_the_tightest_windows_reset_time(data, expected):
    result = candidates._normalize_probe_result(data, lambda cause: {"status": "unknown", "cause": cause})
    assert result.get("reset_time") == expected
    assert result["status"] == "ok" and result["tightest_remaining_percent"] == 0


def test_an_unknown_reading_carries_no_reset_time():
    result = candidates._normalize_probe_result({"tightest_remaining_percent": None, "session_resets_at": "S"},
                                                lambda cause: {"status": "unknown", "cause": cause})
    assert "reset_time" not in result


def test_a_probe_reporting_codex_and_claude_windows_benches_the_route_until_that_reset(settle, monkeypatch):
    go, con, ddir, seen = settle
    for field in ("session_resets_at", "session_reset_at"):
        monkeypatch.setenv("OFFICE_QUOTA_FIXTURE", json.dumps({"codex": {"tightest_remaining_percent": 0,
                                                                         field: NEXT.isoformat()}}))
        failure, cooled = go(**FAILURES["canary"])
        assert f"[quota: probe OUT, resets {NEXT:%Y-%m-%dT%H:%MZ}]" in failure["reason"], failure
        assert [datetime.fromisoformat(c["expires_at"]) for c in cooled] == [NEXT]
        assert cooldowns.until_reset_routes(con) == [KEY]


class _Stop(Exception):
    pass


def test_routing_releases_recovered_cooldowns_before_it_picks_a_route(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "runs.db")
    calls = []

    def spy(con_):
        calls.append(1)
        raise _Stop
    monkeypatch.setattr(dispatch, "release_recovered_cooldowns", spy)
    with pytest.raises(_Stop):
        gates._review_attempt(con, {"id": "R1"}, {"id": "G1"}, "code_reviewer", "brief", cwd=tmp_path, plan_review=False,
                              visual=False, images=None, include_dirs=None, exclude=None, kind=None, resume_from=None,
                              prefer_not=None, epoch=0)
    with pytest.raises(_Stop):
        dispatch.planned_route(con, {"id": "R1"}, {"id": "T1"})
    assert len(calls) == 2
    # a read-only status never writes: it reaches the slate without releasing anything
    try:
        dispatch.planned_route(con, {"id": "R1"}, {"id": "T1"}, observe=True)
    except _Stop:
        raise
    except Exception:
        pass  # whatever the bare run row cannot route; only the release matters
    assert len(calls) == 2
    con.close()


# ------------------------------------------------------------------ the cooldown rules, pure


@pytest.mark.parametrize("reading,out", [
    ({"status": "ok", "tightest_remaining_percent": 0}, True),
    ({"status": "ok", "tightest_remaining_percent": 0.0}, True),
    ({"status": "ok", "tightest_remaining_percent": -3}, True),
    ({"status": "out"}, True),
    ({"status": "Exhausted"}, True),
    ({"status": "ok", "tightest_remaining_percent": 0.5}, False),
    ({"status": "ok", "tightest_remaining_percent": 100}, False),
    ({"status": "unknown", "tightest_remaining_percent": None}, False),
    ({"status": "unknown", "tightest_remaining_percent": 0}, False),
    ({"status": "unavailable"}, False),
    ({"status": "ok", "tightest_remaining_percent": False}, False),
    ({}, False),
    (None, False),
])
def test_only_a_readable_zero_or_an_out_status_reads_out(reading, out):
    assert cooldowns.quota_out(reading) is out


def test_a_reset_time_must_parse_and_lie_in_the_future():
    later = NOW + timedelta(hours=2)
    assert cooldowns.parse_reset(later.isoformat(), NOW) == later
    assert cooldowns.parse_reset("2026-12-13T05:00:00Z", NOW) == later
    assert cooldowns.parse_reset("2026-12-13T05:00:00", NOW) == later, "no zone reads as UTC"
    assert cooldowns.parse_reset(later.timestamp(), NOW) == later
    for bad in (None, "", "soon", True, NOW.isoformat(), (NOW - timedelta(hours=1)).isoformat(), float("inf")):
        assert cooldowns.parse_reset(bad, NOW) is None, bad


def test_expiry_is_the_future_reset_else_the_ttl():
    later = NOW + timedelta(hours=2)
    assert cooldowns.expiry(None, later, NOW) == later
    assert cooldowns.expiry(None, None, NOW) == NOW + timedelta(minutes=10)
    assert cooldowns.expiry({"quota": {"cooldown_minutes": 3}}, None, NOW) == NOW + timedelta(minutes=3)
    assert cooldowns.expiry(None, NOW - timedelta(minutes=1), NOW) == NOW + timedelta(minutes=10)


def test_bench_marks_an_until_reset_cooldown_and_a_later_ttl_bench_or_release_drops_the_mark(tmp_path):
    con = db.connect(tmp_path / "runs.db")
    assert cooldowns.until_reset_routes(con, NOW) == [], "no mark table yet"
    cooldowns.bench(con, "codex/luna", NOW + timedelta(hours=2), NOW, until_reset=True)
    cooldowns.bench(con, "claude/sonnet", NOW + timedelta(minutes=10), NOW)
    assert cooldowns.until_reset_routes(con, NOW) == ["codex/luna"]
    assert cooldowns.until_reset_routes(con, NOW + timedelta(hours=3)) == [], "an expired cooldown is not live"
    cooldowns.bench(con, "codex/luna", NOW + timedelta(minutes=10), NOW)
    assert cooldowns.until_reset_routes(con, NOW) == []
    cooldowns.bench(con, "codex/luna", NOW + timedelta(hours=2), NOW, until_reset=True)
    cooldowns.release(con, ["codex/luna"])
    assert [r["route"] for r in cooldowns.active(con, NOW)] == ["claude/sonnet"]
    assert cooldowns.until_reset_routes(con, NOW) == []
    con.close()
