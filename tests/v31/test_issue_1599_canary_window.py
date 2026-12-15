"""The reviewer first-ack window is pinned, load-aware and bounded (#1599)."""

import pytest

from office import config, gates
from test_reviewer_async_launch import scratch  # noqa: F401


@pytest.fixture(autouse=True)
def no_override(monkeypatch):
    monkeypatch.delenv("OFFICE_REVIEW_CANARY_SECONDS", raising=False)
    monkeypatch.delenv("OFFICE_REVIEW_CANARY_READONLY_SECONDS", raising=False)


def run_config(canary):
    return {"policy": {"review": {"canary": canary}}}


@pytest.mark.parametrize("dispatch,load,cores,expected", [
    ({"harness": "codex"}, 21, 18, (300, 21 / 18, 350)),
    ({"harness": "codex"}, 85, 100, (300, 0.85, 300)),
    ({"harness": "codex"}, 86, 100, (300, 0.86, 345)),
    ({"harness": "codex"}, 110, 100, (300, 1.10, 345)),
    ({"harness": "claude"}, 86, 100, (180, 0.86, 180)),
    ({"harness": "pi"}, 1, 18, (180, 1 / 18, 180)),
    ({"harness": "claude"}, 0, 18, (180, 0, 180)),
    ({"harness": "codex"}, 100, 1, (300, 100, 900)),
    ({"adapter_id": "codex", "harness": "claude"}, 0, 18, (300, 0, 300)),
    ({"harness": "codex"}, None, 18, (300, None, 300)),
    ({"harness": "codex"}, 21, None, (300, None, 300)),
])
def test_default_window(dispatch, load, cores, expected):
    base, per_cpu, window = gates.canary_window({}, dispatch, load, cores)
    assert base == expected[0]
    assert per_cpu == pytest.approx(expected[1]) if expected[1] is not None else per_cpu is None
    assert window == pytest.approx(expected[2])


def test_pinned_config_and_override_precedence(monkeypatch):
    run = {**run_config({"base_seconds": 20, "base_seconds_by_harness": {"codex": 40}, "max_seconds": 100}),
           "gates": {"review_canary_seconds": 7}}
    dispatch = {"harness": "codex"}
    assert gates.canary_window(run, dispatch, 30, 1)[2] == 7
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "3")
    assert gates.canary_window(run, dispatch, 30, 1)[2] == 3
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0")
    assert gates.canary_window(run, dispatch, 30, 1)[2] == 0
    monkeypatch.delenv("OFFICE_REVIEW_CANARY_SECONDS")
    del run["gates"]
    assert gates.canary_window(run, dispatch, 0, 1)[2] == 40
    assert gates.canary_window(run, dispatch, 2, 1)[2] == 80
    assert gates.canary_window(run, {"harness": "pi"}, 0, 1)[2] == 20
    assert gates.canary_window(run, dispatch, 30, 1)[2] == 100


@pytest.mark.parametrize("bad", [
    {"base_seconds": "bad"}, {"base_seconds": -1}, {"max_seconds": -1},
    {"base_seconds_by_harness": {"codex": -1}},
    {"base_seconds_by_harness": {"codex": "bad"}},
    {"base_seconds": 901}, {"max_seconds": 299},
])
def test_invalid_config_falls_back_and_is_reported(bad):
    assert gates.canary_window(run_config(bad), {"harness": "codex"}, 21, 18)[2] == pytest.approx(350)
    # Use validation's normal resolved-config path; string shape mismatches are
    # ignored by merge, so exercise the validator directly for those values.
    effective = config.load_yaml(config.default_config_path())
    effective["review"]["canary"].update(bad)
    assert config._canary_problems(effective["review"]["canary"])


def test_read_only_deadline_keeps_its_bound(tmp_path, monkeypatch):
    from office import adapters
    monkeypatch.setattr(adapters, "load_all", lambda: {"ro": {"office_profiles": {"reviewer": {"argv": []}}}})
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "4000")
    dispatch = {"harness": "ro", "launcher": "process"}
    assert gates.canary_deadline_seconds({}, dispatch, tmp_path) == 4000
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_READONLY_SECONDS", "5000")
    assert gates.canary_deadline_seconds({}, dispatch, tmp_path) == 5000
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "0")
    assert gates.canary_deadline_seconds({}, dispatch, tmp_path) == 0


def test_bad_value_is_reported_by_normal_config_resolution():
    with pytest.raises(ValueError, match="review.canary"):
        config.resolve(None, sets=["review.canary.max_seconds=10"], files={})


def test_read_only_profile_timeout_never_shortens_window(tmp_path, monkeypatch):
    from office import adapters
    monkeypatch.setattr(adapters, "load_all", lambda: {
        "ro": {"office_profiles": {"reviewer": {"argv": [], "max_minutes": 1}}}
    })
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", "400")
    assert gates.canary_deadline_seconds({}, {"harness": "ro", "launcher": "process"}, tmp_path) == 400


def test_failure_records_sample_and_window_without_sleep(scratch, monkeypatch):
    import json
    from office import dispatch, portable
    from test_issue_1516_reviewer_canary import _dispatch

    con, run, tmp = scratch
    ddir = tmp / "D1"
    ddir.mkdir()
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "secret-nonce", "launched_at": 1}))
    _dispatch(con, "D1", harness="codex", launcher="external", ddir=ddir)
    # External starts use the dispatch's timestamp, so use a process launch instead.
    con.execute("UPDATE dispatches SET launcher='process' WHERE id='D1'")
    monkeypatch.setattr(portable, "loadavg", lambda: (21, 0, 0))
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 18)
    monkeypatch.setattr(gates.time, "time", lambda: 1000)
    monkeypatch.setattr(gates.time, "sleep", lambda _: pytest.fail("must not sleep"))
    monkeypatch.setattr(gates, "acks_early", lambda *_: True)
    monkeypatch.setattr(dispatch, "stop_dispatch", lambda *_: True)
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda *_, **__: "closed")
    reason = gates.await_canary(con, run, "D1", ddir)
    assert "base=300.0s" in reason and "first_ack_window=350.0s" in reason
    assert "load_per_cpu=" in reason
    row = con.execute("SELECT payload_json FROM events WHERE kind='review.canary_failed'").fetchone()
    payload = json.loads(row["payload_json"])
    assert payload["base"] == 300
    assert payload["load_per_cpu"] == pytest.approx(21 / 18)
    assert payload["first_ack_window"] == payload["window"] == pytest.approx(350)


@pytest.mark.parametrize("expiry_load,override,deferred", [(86, None, True), (40, None, False), (86, "60", False)])
def test_busy_canary_attribution_uses_expiry_load(scratch, monkeypatch, expiry_load, override, deferred):
    import json
    from office import dispatch, portable
    from test_issue_1516_reviewer_canary import _dispatch

    con, run, tmp = scratch
    ddir = tmp / "D-busy"
    ddir.mkdir()
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "secret", "launched_at": 1}))
    _dispatch(con, "D-busy", harness="codex", launcher="process", ddir=ddir)
    samples = iter([86, expiry_load])
    monkeypatch.setattr(portable, "loadavg", lambda: (next(samples), 0, 0))
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 100)
    monkeypatch.setattr(gates.time, "time", lambda: 1000)
    monkeypatch.setattr(gates.time, "sleep", lambda _: pytest.fail("must not sleep"))
    monkeypatch.setattr(dispatch, "stop_dispatch", lambda *_: True)
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda *_, **__: "closed")
    if override:
        monkeypatch.setenv("OFFICE_REVIEW_CANARY_SECONDS", override)
    assert gates.await_canary(con, run, "D-busy", ddir)
    sample = gates._canary_sample(ddir)
    assert sample.get("busy_at_timeout", False) is deferred
    assert sample["load_per_cpu"] == 0.86
    assert sample["window"] == pytest.approx(60 if override else 345)
    if deferred:
        assert sample["timeout_load_per_cpu"] == pytest.approx(expiry_load / 100)


def test_ended_canary_uses_harness_base_and_saved_sample(scratch, monkeypatch):
    import json
    from office import portable
    from test_issue_1516_reviewer_canary import _dispatch

    con, run, tmp = scratch
    run["policy"] = {"review": {"canary": {"base_seconds": 0, "base_seconds_by_harness": {"codex": 300}}}}
    ddir = tmp / "D2"
    ddir.mkdir()
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "nonce", "launched_at": 1}))
    _dispatch(con, "D2", harness="codex", launcher="external", ddir=ddir)
    con.execute("UPDATE dispatches SET status='exited', ended_at='2026-01-01' WHERE id='D2'")
    monkeypatch.setattr(portable, "loadavg", lambda: (21, 0, 0))
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 18)
    assert gates.await_canary(con, run, "D2", ddir) is None
    d = gates.state.get_dispatch(con, "D2")
    reason = gates.unacked_at_end(run, d, ddir)
    assert "base=300.0s" in reason and "first_ack_window=350.0s" in reason
    assert gates._canary_sample(ddir)["load_per_cpu"] == pytest.approx(21 / 18)


def test_ended_read_only_canary_reports_hard_timeout_window(scratch, monkeypatch):
    import json
    from office import adapters, dispatch, portable
    from test_issue_1516_reviewer_canary import _dispatch

    con, run, tmp = scratch
    # A read-only launch cannot write its ack file, so its window is the profile's 60-minute hard timeout, while the
    # sample still records the 180 s first-ack window. The ended diagnostic must report the window that applies.
    monkeypatch.setattr(adapters, "load_all", lambda: {
        "ro": {"office_profiles": {"reviewer": {"argv": [], "max_minutes": 60}}}})
    clock = {"now": 1000.0}
    monkeypatch.setattr(gates.time, "time", lambda: clock["now"])
    monkeypatch.setattr(gates.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    monkeypatch.setenv("OFFICE_REVIEW_CANARY_POLL", "100000")
    monkeypatch.setattr(portable, "loadavg", lambda: (18, 0, 0))
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 18)
    monkeypatch.setattr(dispatch, "stop_dispatch", lambda *_: True)
    monkeypatch.setattr(dispatch, "reclaim_pane", lambda *_, **__: "closed")
    ddir = tmp / "D3"
    ddir.mkdir()
    (ddir / gates.CANARY_RECORD).write_text(json.dumps({"nonce": "secret-nonce", "launched_at": 1}))
    _dispatch(con, "D3", harness="ro", launcher="process", ddir=ddir)
    assert gates.await_canary(con, run, "D3", ddir)
    ended = gates.unacked_at_end(run, gates.state.get_dispatch(con, "D3"), ddir)
    assert "first_ack_window=180.0s" in ended
    assert "window=3600.0s" in ended
