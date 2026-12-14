"""office wait: an orchestrator's watcher keys on the exit code, not status text.

Run b90bbb5b: watch loops grepped `office status` for a few phrases and stayed
silent through an amendment deadlock and a stalled gate that printed none of them.
"""
from __future__ import annotations

import re
import time

import pytest
from pathlib import Path

from conftest import GOOD_ADD, approved_run

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}


class _VirtualWaitClock:
    """Poll-only clock; subprocesses, OS clocks and lifecycle remain real."""

    def __init__(self):
        self.tick = 100.0
        self.sleeps = []
        self.on_sleep = None

    def now(self):
        return self.tick

    def sleep(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.tick += seconds
        if self.on_sleep:
            self.on_sleep()


@pytest.fixture
def virtual_wait_clock(monkeypatch):
    """Virtualize only Office wait's deadline and poll; never globally patch time."""
    from office import guide

    clock = _VirtualWaitClock()
    monkeypatch.setattr(guide, "_wait_clock", lambda: (clock.now, clock.sleep))
    return clock


def _go(env):
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": False}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    env.office("status", check=0)  # consume the dispatch events


def test_wait_uses_monotonic_production_clock_not_wall_time():
    """Pin the default clock source, independently of the virtual-test seam."""
    from office import guide

    now, sleep = guide._wait_clock()
    assert now is time.monotonic
    assert sleep is time.sleep


@pytest.mark.approved
@pytest.mark.parametrize("jump_seconds", [-3600, 3600], ids=["backward", "forward"])
def test_wait_deadline_ignores_wall_clock_jump(env, virtual_wait_clock, monkeypatch, jump_seconds):
    """Wall jumps may alter timestamps but must not change the wait deadline."""
    _go(env)
    clock = virtual_wait_clock
    wall = [time.time()]

    def jump_after_poll():
        wall[0] += jump_seconds
        # A wall-clock deadline would loop indefinitely after the backward jump.
        assert len(clock.sleeps) <= 5, "monotonic deadline did not expire"

    clock.on_sleep = jump_after_poll
    # Scope the wall-time disturbance to this invocation, not to the suite,
    # subprocess workers, or the OS/process lifecycle tests.
    with monkeypatch.context() as scoped:
        scoped.setattr(time, "time", lambda: wall[0])
        code, out = env.office("wait", "--timeout", "0.7", "--poll", "0.3", env=EXTERNAL)
    assert code == 124 and "nothing new" in out, out
    assert clock.sleeps == [0.3, 0.3, 0.3]


@pytest.mark.approved
def test_wait_zero_timeout_checks_once_without_sleep(env, virtual_wait_clock):
    _go(env)
    code, out = env.office("wait", "--timeout", "0", "--poll", "0.7", env=EXTERNAL)
    assert code == 124 and "nothing new" in out, out
    assert virtual_wait_clock.sleeps == []


@pytest.mark.approved
def test_wait_nondivisible_poll_expires_at_or_after_deadline(env, virtual_wait_clock):
    _go(env)
    code, out = env.office("wait", "--timeout", "0.7", "--poll", "0.3", env=EXTERNAL)
    assert code == 124 and "nothing new" in out, out
    assert virtual_wait_clock.sleeps == [0.3, 0.3, 0.3]
    assert virtual_wait_clock.now() == pytest.approx(100.9)


@pytest.mark.approved
def test_wait_action_arriving_during_poll_wakes_without_waiting_for_timeout(env, virtual_wait_clock):
    """An urgent orchestrator event emitted between polls still exits 0."""
    from office import state

    _go(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])

    def deliver_urgent_event():
        if len(virtual_wait_clock.sleeps) == 1:
            with con:
                state.emit(con, run, "pr.error", "T1 PR refused while watching",
                           task_id="T1", audience="orchestrator")

    virtual_wait_clock.on_sleep = deliver_urgent_event
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    assert code == 0 and "T1 PR refused while watching" in out, out
    assert virtual_wait_clock.sleeps == [0.2]


@pytest.mark.approved
def test_wait_real_monotonic_clock_still_observes_elapsed_time(env):
    """Real-clock contract: do not virtualize all waiting or process tests."""
    _go(env)
    before = time.monotonic()
    code, out = env.office("wait", "--timeout", "0.15", "--poll", "0.05", env=EXTERNAL)
    elapsed = time.monotonic() - before
    assert code == 124 and "nothing new" in out, out
    assert 0.14 <= elapsed < 15, elapsed


@pytest.mark.approved
def test_wait_times_out_with_124_when_nothing_changes(env, virtual_wait_clock):
    _go(env)
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code == 124 and "nothing new" in out, out


@pytest.mark.approved
def test_wait_reports_a_gate_nothing_can_advance_as_a_stall(env):
    _go(env)
    con = env.con()
    con.execute("INSERT INTO gates(id, run_id, subject, task_id, kind, input_key, status, created_at) "
                "SELECT 'Gstuck', run_id, 'task', 'T1', 'checks', 'stuck', 'running', '2026-01-01' FROM tasks WHERE id='T1'")
    con.execute("UPDATE outbox SET status='done' WHERE status IN ('queued','claimed')")
    con.commit()
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    assert code == 3 and "stall:" in out and "Gstuck" in out, out


@pytest.mark.approved
def test_wait_returns_0_at_once_when_a_task_already_needs_the_orchestrator(env):
    _go(env)
    # A blocker already present when wait starts ends it at once.
    env.office("revoke", "T1", check=0)
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    assert code == 0 and "blocker:" in out, out


@pytest.mark.approved
def test_an_informative_event_does_not_wake_wait_into_exit_0(env, virtual_wait_clock):
    """#296: a pure lifecycle event that an old cursor carries (a launch.session or a
    setup.done) has no next step, so it must not turn a wait that would otherwise time
    out into an unattended exit 0, which an orchestrator reads as 'act now' and
    busy-loops on. An actionable event (a stall, a blocker) still wakes."""
    from office import state
    _go(env)
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code == 124 and "nothing new" in out, out
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    with con:
        state.emit(con, run, "launch.session", "agent started", task_id="T1", audience="orchestrator")
        state.emit(con, run, "setup.done", "worktree is ready", task_id="T1", audience="orchestrator")
        con.commit()
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code == 124 and "nothing new" in out, out


@pytest.mark.approved
def test_an_urgent_event_wakes_wait_into_exit_0(env):
    """#296 positive twin: a fresh urgent orchestrator event alone wakes `wait`
    into exit 0, even when no task/phase/gate state changed. This pins the
    `news` wake path so the #296 filter never collapses urgent events too."""
    from office import state
    _go(env)
    env.office("status", check=0)  # drain the dispatch/lifecycle events behind the cursor
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    with con:
        state.emit(con, run, "pr.error", f"T1 PR {run['id']}: refused", task_id="T1", audience="orchestrator")
        con.commit()
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    assert code == 0 and "nothing new" not in out, out


@pytest.mark.approved
def test_an_urgent_event_behind_a_full_window_of_other_events_still_wakes_wait(env):
    """#296 regression for the limit truncation: many older informational events
    must not hide a newer urgent one. A late pr.error behind 64 launch notes must
    still wake exit 0 (unread_events is scanned untruncated, not prefix-capped)."""
    from office import state
    _go(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    with con:
        for i in range(64):
            state.emit(con, run, "note", f"earlier orchestrator event {i}", task_id="T1",
                       audience="orchestrator")
        state.emit(con, run, "pr.error", "T1 PR refused", task_id="T1", audience="orchestrator")
        con.commit()
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    assert code == 0 and "nothing new" not in out, out


# ---- a worker stopped on something only the orchestrator resolves

def _executor(env):
    from conftest import task_row
    d = dict(env.con().execute("SELECT * FROM dispatches WHERE id=?", (task_row(env)["current_dispatch_id"],)).fetchone())
    return {"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"], "OFFICE_TASK_ID": "T1",
            "OFFICE_ROLE": "executor", "OFFICE_JOBS": "manual"}, Path(d["worktree"]), d


def _signals(env):
    return [dict(r) for r in env.con().execute("SELECT * FROM events WHERE kind='worker.signal' ORDER BY seq")]


@pytest.mark.approved
def test_a_preflight_stop_wakes_wait_as_a_stall_at_once(env):
    import time
    _go(env)
    wenv, wt, d = _executor(env)
    env.office("revoke", "T1", check=0)
    env.office("status", check=0)  # consume the revoke events: only the worker's own signal is left
    code, out = env.office("preflight", cwd=wt, env=wenv)
    assert code == 4 and "stop: lease-lost" in out, out
    started = time.time()
    code, out = env.office("wait", "--timeout", "30", "--poll", "0.2", env=EXTERNAL)
    assert time.time() - started < 10, "wait must not sit out the 60s idle stall"
    assert code == 3 and "stall:" in out, out
    line = next(l for l in out.splitlines() if l.startswith("stall:"))
    assert "T1" in line and d["id"] in line and "lease-lost" in line and "next: office status; then office rerun T1" in line, line
    # Reported once: the revoked task still needs the orchestrator (exit 0), but the signal is not a stall again.
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code != 3 and "stall:" not in out, out


@pytest.mark.approved
def test_repeating_the_same_preflight_stop_records_one_event(env):
    _go(env)
    wenv, wt, d = _executor(env)
    env.office("revoke", "T1", check=0)
    for _ in range(3):
        env.office("preflight", cwd=wt, env=wenv, check=4)
    events = _signals(env)
    assert events and all(e["audience"] == "orchestrator" and e["task_id"] == "T1" and e["dispatch_id"] == d["id"]
                          for e in events), events
    assert len({e["summary"] for e in events}) == len(events), "one event per distinct reason"
    assert any("lease-lost" in e["summary"] for e in events), events
    # A different reason is a different signal, recorded once however often it repeats.
    con = env.con()
    con.execute("UPDATE tasks SET status='blocked', pause_reason='worker ended (crash) without submitting' WHERE id='T1'")
    con.commit()
    env.office("preflight", cwd=wt, env=wenv, check=4)
    env.office("preflight", cwd=wt, env=wenv, check=4)
    after = _signals(env)
    assert len(after) == len(events) + 1 and "worker ended (crash)" in after[-1]["summary"], [e["summary"] for e in after]


@pytest.mark.approved
def test_the_same_reason_is_news_again_once_read_and_old_enough(env):
    _go(env)
    wenv, wt, d = _executor(env)
    env.office("revoke", "T1", check=0)
    env.office("preflight", cwd=wt, env=wenv, check=4)
    n = len(_signals(env))
    env.office("status", check=0)  # the orchestrator reads them
    env.office("preflight", cwd=wt, env=wenv, check=4)
    assert len(_signals(env)) == n, "read but recent: still the same news"
    con = env.con()
    con.execute("UPDATE events SET created_at='2000-01-01T00:00:00+00:00' WHERE kind='worker.signal'")
    con.commit()
    env.office("preflight", cwd=wt, env=wenv, check=4)
    assert len(_signals(env)) == 2 * n, [e["summary"] for e in _signals(env)]


@pytest.mark.approved
def test_a_new_distinct_reason_is_recorded_however_many_came_before(env):
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    run = state.get_run(con, d["run_id"])
    for i in range(30):
        with con:
            state.signal_orchestrator(con, run, source="preflight stop", task_id="T1", dispatch_id=d["id"],
                                      reason=f"reason {i}", next_step="office status")
    with con:
        state.signal_orchestrator(con, run, source="preflight stop", task_id="T1", dispatch_id=d["id"],
                                  reason="reason 0", next_step="office status")  # a repeat: not recorded
    assert len(_signals(env)) == 30 and "reason 29" in _signals(env)[-1]["summary"]
    with con:
        state.signal_orchestrator(con, run, source="submit refused", task_id="T1", dispatch_id=d["id"],
                                  reason="a later, different refusal", next_step="office status")
    assert len(_signals(env)) == 31 and "a later, different refusal" in _signals(env)[-1]["summary"]


@pytest.mark.approved
@pytest.mark.parametrize("first", ["status", "wait"])
def test_a_signal_behind_a_full_window_of_other_events_still_wakes_wait(env, first):
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    run = state.get_run(con, d["run_id"])
    with con:
        for i in range(20):  # far more than the 4 a command and the 6 a status show
            state.emit(con, run, "note", f"earlier orchestrator event {i}", task_id="T1")
    env.office("revoke", "T1", check=0)
    env.office("preflight", cwd=wt, env=wenv, check=4)
    if first == "status":
        env.office("status", check=0)  # consumes the first six unread events only
    code, out = env.office("wait", "--timeout", "30", "--poll", "0.2", env=EXTERNAL)
    assert code == 3 and "stall: T1" in out and "preflight stop:" in out and "next: office status; then office rerun T1" in out, out
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert "stall: T1" not in out, out  # reported once


@pytest.mark.approved
def test_a_signal_already_shown_by_status_is_not_a_stall_again(env):
    _go(env)
    wenv, wt, d = _executor(env)
    env.office("revoke", "T1", check=0)
    env.office("preflight", cwd=wt, env=wenv, check=4)
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    assert code == 3, out  # reported: the signal cursor now exists
    n = len(_signals(env))
    con = env.con()
    con.execute("UPDATE tasks SET status='blocked', pause_reason='worker ended (crash) without submitting' WHERE id='T1'")
    con.commit()
    env.office("preflight", cwd=wt, env=wenv, check=4)
    assert len(_signals(env)) > n
    env.office("status", check=0)  # the new signal is within its first six unread events: shown, so seen
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert "stall: T1" not in out and code != 3, out


@pytest.mark.approved
def test_a_flood_of_signals_prints_the_newest_few_with_a_count(env):
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    run = state.get_run(con, d["run_id"])
    for i in range(40):
        with con:
            state.signal_orchestrator(con, run, source="preflight stop", task_id="T1", dispatch_id=d["id"],
                                      reason=f"varied reason {i}", next_step="office status")
    code, out = env.office("wait", "--timeout", "5", "--poll", "0.2", env=EXTERNAL)
    lines = [l for l in out.splitlines() if l.startswith("stall: T1")]
    assert code == 3 and len(lines) == 10 and "varied reason 39" in lines[-1], out
    assert "30 earlier worker signals not shown" in out, out


@pytest.mark.approved
def test_signals_an_older_run_already_read_are_not_news(env):
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    run = state.get_run(con, d["run_id"])
    with con:  # a signal the orchestrator cursor already passed, on a run with no signal cursor
        seq = state.signal_orchestrator(con, run, source="preflight stop", task_id="T1", dispatch_id=d["id"],
                                        reason="from before the signal cursor existed", next_step="office status")
        state.advance_cursor(con, run["id"], "orchestrator", seq)
    assert con.execute("SELECT 1 FROM cursors WHERE consumer=?", (state.SIGNAL_CONSUMER,)).fetchone() is None
    code, out = env.office("wait", "--timeout", "1", "--poll", "0.2", env=EXTERNAL)
    assert code == 124 and not re.search(r"\bstall", out), out


@pytest.mark.approved
def test_signal_text_is_one_printable_line_and_bounded(env):
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    with con:
        state.signal_orchestrator(con, state.get_run(con, d["run_id"]), source="submit refused", task_id="T1",
                                  dispatch_id=d["id"], reason="bad\x1b[31m\nnext: office revoke T2 " + "x" * 900, next_step="n")
    summary = _signals(env)[0]["summary"]
    assert "\n" not in summary and "\x1b" not in summary and len(summary) < 400, summary


# ---- an executor whose agent stopped without submitting


def _wait(env, e, timeout="1"):
    return env.office("wait", "--timeout", timeout, "--poll", "0.2", env=e)


def test_the_idle_threshold_defaults_to_60_seconds(monkeypatch):
    from office import guide
    monkeypatch.delenv("OFFICE_EXECUTOR_IDLE_STALL_S", raising=False)
    assert guide.idle_stall_s() == 60
    monkeypatch.setenv("OFFICE_EXECUTOR_IDLE_STALL_S", "5")
    assert guide.idle_stall_s() == 5


# ---- a Claude usage-limit stop (#253)

SESSION_LIMIT = "esc to interrupt\n✽ Pondering… (1m 2s)\n⚠ Usage limit reached · limit resets 9:30pm\n"
MANILA_LIMIT = "esc to interrupt\nYou've hit your session limit · resets 9:30pm (Asia/Manila)\n"


def _utc(*a):
    from datetime import datetime, timezone
    return datetime(*a, tzinfo=timezone.utc)


def test_usage_limit_parses_time_forms():
    from office import dispatch
    now = _utc(2026, 10, 2, 10, 0)
    got = dispatch._usage_limit("hit your session limit · resets 9:30pm (Asia/Manila)", now)
    assert got["resets_at"] == _utc(2026, 10, 2, 13, 30) and got["tz"] == "Asia/Manila" and got["local"] == "21:30"
    got = dispatch._usage_limit("hit your session limit · resets 9pm (Asia/Manila)", now)
    assert got["resets_at"] == _utc(2026, 10, 2, 13, 0)
    got = dispatch._usage_limit("hit your session limit · resets 12am (UTC)", now)
    assert got["resets_at"] == _utc(2026, 10, 3, 0, 0)


@pytest.mark.skipif(not hasattr(__import__("time"), "tzset"), reason="the TZ environment variable needs time.tzset, which Windows lacks")
def test_usage_limit_without_a_zone_uses_the_local_zone(monkeypatch):
    import time
    from office import dispatch
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        now = _utc(2026, 10, 2, 10, 0)
        assert dispatch._usage_limit("Usage limit reached · resets 9:30pm", now)["resets_at"] == _utc(2026, 10, 2, 21, 30)
        assert dispatch._usage_limit("hit your session limit · resets 9pm", now)["resets_at"] == _utc(2026, 10, 2, 21, 0)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_usage_limit_past_reset_rolls_to_the_next_day():
    from office import dispatch
    now = _utc(2026, 10, 2, 14, 0)  # 22:00 in Manila, after a 9:30pm reset
    got = dispatch._usage_limit("hit your session limit · resets 9:30pm (Asia/Manila)", now)
    assert got["resets_at"] == _utc(2026, 10, 3, 13, 30)


def test_other_claude_limit_wordings_are_usage_limits():
    from office import dispatch
    now = _utc(2026, 10, 2, 10, 0)
    got = dispatch._usage_limit("5-hour limit reached ∙ resets 9pm (Asia/Manila)", now)
    assert got["resets_at"] == _utc(2026, 10, 2, 13, 0) and got["label"] == "9pm (Asia/Manila)", got
    got = dispatch._usage_limit("Claude usage limit reached. Your limit will reset at 9pm (Asia/Manila).", now)
    assert got["resets_at"] == _utc(2026, 10, 2, 13, 0) and got["label"] == "9pm (Asia/Manila)", got
    assert dispatch._usage_limit("● The API said: rate limit reached, retrying") is None


def test_a_weekly_limit_warning_is_not_a_usage_limit():
    from office import dispatch
    assert dispatch._usage_limit("You've used 95% of your weekly limit · resets Oct 5") is None
    assert dispatch._usage_limit("working…") is None and dispatch._usage_limit(None) is None


def test_only_the_last_pane_lines_count():
    from office import dispatch
    old = "You've hit your session limit · resets 9pm\n" + "\n".join(f"line {i}" for i in range(60))
    assert dispatch._usage_limit(old) is None


REAL_LIMIT = """\
● Edited src/office/guide.py (+12 -3)

⚠ Usage limit reached · limit resets 9:30pm
  /upgrade to keep using Claude Code

╭──────────────────────────────────────────────╮
│ >                                            │
╰──────────────────────────────────────────────╯
  ? for shortcuts
"""


def test_a_limit_followed_by_a_continue_and_activity_is_resolved():
    from office import dispatch
    assert dispatch._usage_limit(REAL_LIMIT)["label"] == "9:30pm"  # limit only: a stall
    for later in ("> continue\n", "> continue\n✽ Pondering… (3s)\n", "esc to interrupt\n",
                  "> continue\n\n● Picking the task back up\n", "❯ continue\n"):
        assert dispatch._usage_limit(REAL_LIMIT + later) is None, later
    # The old limit stays in scrollback while the agent works: not a stall.
    assert dispatch._usage_limit(REAL_LIMIT + "> continue\n● Reading files\n" + "  ⎿ Read 40 lines\n") is None


def test_a_new_limit_after_a_continue_is_a_stall_with_the_new_reset():
    from office import dispatch
    again = "> continue\n● Working\n⚠ Usage limit reached · limit resets 2:15am\n"
    got = dispatch._usage_limit(REAL_LIMIT + again)
    assert got is not None and got["label"] == "2:15am"


def test_the_empty_composer_and_a_weekly_warning_are_not_activity_or_limits():
    from office import dispatch
    # Placeholder text inside the composer box starts with a border, not a prompt echo.
    boxed = REAL_LIMIT.replace("│ >                  ", "│ > Try \"fix the bug\"  ")
    assert dispatch._usage_limit(boxed) is not None
    assert dispatch._usage_limit("● Done\nYou've used 95% of your weekly limit\n> ") is None


def test_an_unresolvable_explicit_zone_gives_no_guessed_time():
    from office import dispatch
    got = dispatch._usage_limit("hit your session limit · resets 9:30pm (Mars/Olympus)", _utc(2026, 10, 2, 10, 0))
    assert got["resets_at"] is None and got["label"] == "9:30pm (Mars/Olympus)" and got["tz"] is None, got


# ---- one limit episode is one fingerprint of the screen above the limit line

def test_the_same_label_after_new_context_is_a_new_episode():
    from office import dispatch
    now = _utc(2026, 10, 2, 10, 0)
    first = dispatch._usage_limit(MANILA_LIMIT, now)
    again = dispatch._usage_limit("esc to interrupt\n> continue\n● Picked it back up\n"
                                  "You've hit your session limit · resets 9:30pm (Asia/Manila)\n", now)
    assert first["label"] == again["label"] and first["fingerprint"] != again["fingerprint"]


def test_ticking_spinners_and_timers_keep_the_fingerprint():
    from office import dispatch
    a = dispatch._usage_limit("● Edited calc.py\n✽ Pondering… (1m 2s · ↓ 1.2k tokens)\n" + REAL_LIMIT)
    b = dispatch._usage_limit("● Edited calc.py   \n\n✻ Pondering… (4m 40s · ↓ 3.4k tokens)\n" + REAL_LIMIT)
    c = dispatch._usage_limit("● Edited other.py\n✻ Pondering… (4m 40s)\n" + REAL_LIMIT)
    assert a["fingerprint"] == b["fingerprint"] != c["fingerprint"]


def test_only_the_15_lines_above_the_limit_identify_it():
    from office import dispatch
    context = "\n".join(f"● step {i}" for i in range(15)) + "\n"
    a = dispatch._usage_limit("● older output A\n" + context + REAL_LIMIT)
    b = dispatch._usage_limit("● older output B\n" + context + REAL_LIMIT)
    assert a["fingerprint"] == b["fingerprint"]


# ---- a reset rolled to tomorrow follows tomorrow's DST offset

@pytest.fixture
def new_york(monkeypatch):
    import time
    if not hasattr(time, "tzset"):
        pytest.skip("the TZ environment variable needs time.tzset, which Windows lacks")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_local_reset_rolled_across_spring_forward_uses_the_new_offset(new_york):
    from office import dispatch
    now = _utc(2026, 3, 8, 6, 0)  # 01:00 EST; 00:30 tomorrow is EDT
    got = dispatch._usage_limit("hit your session limit · resets 12:30am", now)
    assert got["resets_at"] == _utc(2026, 3, 9, 4, 30) and got["local"] == "00:30" and got["tz"] == "EDT", got
    got = dispatch._usage_limit("hit your session limit · resets 12:30am (America/New_York)", now)
    assert got["resets_at"] == _utc(2026, 3, 9, 4, 30) and got["local"] == "00:30", got


def test_a_local_reset_rolled_across_fall_back_uses_the_new_offset(new_york):
    from office import dispatch
    now = _utc(2026, 11, 1, 5, 0)  # 01:00 EDT; 00:30 tomorrow is EST
    got = dispatch._usage_limit("hit your session limit · resets 12:30am", now)
    assert got["resets_at"] == _utc(2026, 11, 2, 5, 30) and got["tz"] == "EST", got


def test_a_local_reset_later_today_is_today(new_york):
    from office import dispatch
    got = dispatch._usage_limit("Usage limit reached · resets 9:30pm", _utc(2026, 7, 1, 12, 0))
    assert got["resets_at"] == _utc(2026, 7, 2, 1, 30) and got["local"] == "21:30" and got["tz"] == "EDT", got


@pytest.mark.approved
def test_the_same_pending_action_wakes_only_once_across_wait_invocations(env, virtual_wait_clock):
    """#561: unchanged blocked/rerun guidance is not a new event every second."""
    _go(env)
    env.office("revoke", "T1", check=0)
    code, out = _wait(env, EXTERNAL)
    assert code == 0 and "blocker:" in out, out
    code, out = _wait(env, EXTERNAL)
    assert code == 124 and "nothing new" in out, out


@pytest.mark.approved
def test_wait_on_an_already_terminal_run_returns_at_once_not_124(env):
    _go(env)
    con = env.con()
    run_id = con.execute("SELECT id FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    con.execute("UPDATE runs SET phase='abandoned' WHERE id=?", (run_id,))
    con.commit()
    started = time.monotonic()
    code, out = env.office("wait", "--run", run_id, "--timeout", "60", "--poll", "0.2", env=EXTERNAL)
    assert time.monotonic() - started < 30, "wait did not wake at once on a terminal run"
    assert code == 0 and "abandoned" in out and "nothing new" not in out, out

# --- #697, #701, #722: independent pending action vs watchdog progress ---

@pytest.mark.approved
def test_723_reported_pending_action_does_not_suppress_new_other_stalls(env, virtual_wait_clock):
    from office import state
    _go(env)
    env.office("revoke", "T1", check=0)
    code, _ = _wait(env, EXTERNAL, timeout="2")
    assert code == 0
    # A second wait is free to monitor other work despite an unchanged blocker.
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs LIMIT 1").fetchone()[0])
    con.execute("INSERT INTO gates(id, run_id, subject, task_id, kind, input_key, status, created_at) "
                "VALUES('G-watch',?, 'task','T1','checks','orphan','running','2026-01-01')", (run["id"],))
    con.commit()
    code, out = _wait(env, EXTERNAL, timeout="2")
    assert code == 3 and "G-watch" in out, out
    code, out = _wait(env, EXTERNAL, timeout="1")
    assert code == 124, out  # unchanged stall is not sent again every second


def test_wall_budget_stall_signature_ignores_the_growing_elapsed_age(env):
    """A reviewer past its wall budget is one stall episode: its elapsed age grows on
    every poll and must not make each `office wait` report the same stall again."""
    from office import db, guide, state
    approved_run(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    line = "T1 reviewer D1: {}s elapsed past review wall budget 3600s; preserve the attempt"
    fresh, sig = guide._fresh_stall(con, run, [line.format(3700)])
    assert fresh and sig
    with db.transaction(con):
        state.emit(con, run, guide.WAIT_STALL_KIND, "stall", audience="runtime", payload={"signature": sig})
    assert guide._fresh_stall(con, run, [line.format(3760)]) == (False, sig)
    assert guide._fresh_stall(con, run, [line.format(3760).replace("D1", "D2")])[0]


@pytest.mark.approved
def test_status_keeps_an_open_executors_stop_signal_as_a_blocker_until_it_resolves(env):
    """#671: a live executor that signalled a stop shows as a blocker on every status, with its next step, and
    next: no longer tells the root to wait on it. It clears once that dispatch submits."""
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    run = state.get_run(con, d["run_id"])
    with con:
        state.signal_orchestrator(con, run, source="preflight stop", task_id="T1", dispatch_id=d["id"],
                                  reason="contract-conflict: line 4 would break ACCEPT 7",
                                  next_step="office amend T1 --contract -- \"<change>\"")
    for _ in range(2):  # the first status reads the event; the blocker stays
        code, out = env.office("status", env=EXTERNAL)
        line = next((l for l in out.splitlines() if l.startswith("blocker: T1")), None)
        assert line and d["id"] in line and "contract-conflict" in line, out
        assert "next: office amend T1 --contract" in out, out
    con.execute("INSERT INTO revisions(id, run_id, task_id, seq, dispatch_id, commit_sha, tree_sha, requirements_version, "
                "plan_version, applied_version, env_fingerprint, operation_id, status, created_at) "
                "VALUES('Rlater', ?, 'T1', 99, ?, 'c', 't', 1, 1, 1, 'f', 'op-later', 'current', '9999-01-01T00:00:00+00:00')",
                (d["run_id"], d["id"]))
    con.commit()
    code, out = env.office("status", env=EXTERNAL)
    assert "contract-conflict" not in out, out


@pytest.mark.approved
def test_status_drops_a_signal_from_a_dispatch_that_ended(env):
    from office import state
    _go(env)
    wenv, wt, d = _executor(env)
    con = env.con()
    run = state.get_run(con, d["run_id"])
    with con:
        state.signal_orchestrator(con, run, source="preflight stop", task_id="T1", dispatch_id=d["id"],
                                  reason="self-review round cap", next_step="office status")
    con.execute("UPDATE dispatches SET ended_at='2026-01-01T00:00:00+00:00', status='exited' WHERE id=?", (d["id"],))
    con.commit()
    code, out = env.office("status", env=EXTERNAL)
    assert not any(l.startswith("blocker: T1") and "round cap" in l for l in out.splitlines()), out


def test_idle_outcome_qa_guidance_keeps_progress_first_and_qa_optional():
    """#904: idle-only outcome QA is guidance; the order (P0 progress, P1 lifecycle, then QA) and its limits are
    pinned so later edits cannot turn it into a gate or let it delay dispatch."""
    root = Path(__file__).resolve().parents[2]
    skill = (root / "SKILL.md").read_text()
    ref = (root / "docs" / "orchestrator-reference.md").read_text()
    bullet = next(line for line in skill.splitlines() if line.startswith("- Idle-only outcome QA"))
    assert "`next:` names no action" in bullet and "always come first" in bullet and "never a gate" in bullet
    section = ref.split("## Idle-only outcome QA (#904)", 1)[1].split("\n## ", 1)[0]
    assert section.index("**P0") < section.index("**P1") < section.index("**P2")
    for phrase in ("a landing gate", "a second code review", "QA is skipped",
                   "preempts QA"):
        assert phrase in section, phrase


def test_ui_lane_walkthrough_guidance_is_parallel_not_a_gate():
    """#1077, Rico 2026-11-04: the orchestrator walks a UI lane while its reviews run and routes both sets of findings."""
    root = Path(__file__).resolve().parents[2]
    bullet = next(l for l in (root / "SKILL.md").read_text().splitlines() if l.startswith("- UI lanes:"))
    assert "at the same time, not before" in bullet and "office inspect evidence <gate>" in bullet
    assert "route your findings and the reviewers' together" in bullet and "start its executor at once" in bullet
    assert "never as a gate before them" in (root / "docs" / "review-convergence.md").read_text()
