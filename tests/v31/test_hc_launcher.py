"""herdr-core (hc) launcher backend: detection, the terminal a launch opens, fallback, cleanup and doctor.

Every test drives a scripted fake `hc` on PATH; nothing here calls a real hc core or a model."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from test_herdr_agent_launch import _fake, _live_dispatch

FAKE_HC = '''#!{python}
import json, os, sys
state = os.environ["FAKE_HC_STATE"]
data = json.load(open(state))
args = sys.argv[1:]
data["calls"].append(args)


def save():
    json.dump(data, open(state, "w"))


def flag(name):
    return args[args.index(name) + 1] if name in args else None


cmd = args[0] if args else ""
out = None
code = 0
if cmd == "--version":
    print("hc 0.1.22")
elif cmd == "run":
    if os.environ.get("FAKE_HC_RUN_FAIL"):
        save()
        sys.stderr.write("spawn_failed\\n")
        sys.exit(1)
    labels = {{}}
    i = 1
    while i < len(args) and args[i] != "--":
        if args[i] == "--label":
            k, v = args[i + 1].split("=", 1)
            labels[k] = v
            i += 2
        elif args[i] in ("--name", "--cwd"):
            i += 2
        else:
            i += 1
    data["n"] = data.get("n", 10) + 1
    addr = "t%d" % data["n"]
    exited = bool(os.environ.get("FAKE_HC_RUN_EXIT"))  # the shell line dies at once
    data["terminals"][addr] = {{"address": addr, "name": flag("--name"), "labels": labels,
                               "state": "finished" if exited else "live", "exit_code": 97 if exited else None,
                               "argv": args[i + 1:]}}
    out = {{"address": addr, "agent": "env", "state": "live"}}
elif cmd == "get":
    t = data["terminals"].get(args[1])
    if t is None:
        code = 1
    else:
        out = t
elif cmd == "ls":
    want = [a.split("=", 1) for i, a in enumerate(args) if i and args[i - 1] == "--label"]
    rows = [{{"address": t["address"], "name": t.get("name"), "state": t["state"]}} for t in data["terminals"].values()
            if ("--all" in args or t["state"] == "live") and all(t["labels"].get(k) == v for k, v in want)]
    out = {{"terminals": rows, "hidden_finished": 0}}
elif cmd == "kill":
    data["terminals"][args[1]]["state"] = "finished"
    out = {{"killed": args[1]}}
elif cmd == "rm":
    if data["terminals"][args[1]]["state"] == "live":
        code = 1
    else:
        del data["terminals"][args[1]]
        out = {{"removed": args[1]}}
elif cmd == "server":
    if os.environ.get("FAKE_HC_DOWN"):
        code = 1
    else:
        out = {{"pid": 21402, "live": 1, "version": "0.1.22"}}
elif cmd == "exec":
    sys.stdout.write(os.environ.get("FAKE_HC_CORE_PATH", "/usr/bin:/bin:/usr/sbin:/sbin"))
save()
if out is not None:
    print(json.dumps(out))
sys.exit(code)
'''

@pytest.fixture(autouse=True)
def _no_ambient_hc(monkeypatch):
    """A suite run inside an hc terminal must not leak its own terminal id or launcher choice into these tests."""
    for key in [k for k in os.environ if k.startswith(("HC_", "FAKE_HC_"))]:
        monkeypatch.delenv(key, raising=False)


ORCH = "t3"
SPACE = "spc-orchestrator"


def install_hc(env, monkeypatch, terminals=None) -> "os.PathLike":
    hc = env.bin / "hc"
    hc.write_text(FAKE_HC.format(python=sys.executable))
    hc.chmod(0o755)
    state = env.tmp / "hc-state.json"
    base = {ORCH: {"address": ORCH, "name": None, "labels": {"herdr.space": SPACE}, "state": "live"}}
    state.write_text(json.dumps({"calls": [], "n": 10, "terminals": {**base, **(terminals or {})}}))
    monkeypatch.setenv("FAKE_HC_STATE", str(state))
    if not (env.bin / "herdr-app").exists():
        install_herdr_app(env)  # no window to ask unless a test lists one
    return state


def install_herdr_app(env, listing: "dict | str | None" = None) -> None:
    """A fake herdr-app whose `ls` prints `listing`, or fails like a closed window when there is none."""
    app = env.bin / "herdr-app"
    text = listing if isinstance(listing, str) else json.dumps(listing)
    body = f"print({json.dumps(text)})" if listing is not None else "sys.exit(1)"
    app.write_text(f"#!{sys.executable}\nimport sys\n{body}\n")
    app.chmod(0o755)


def hc_calls(state) -> list:
    return json.loads(state.read_text())["calls"]


def hc_terminals(state) -> dict:
    return json.loads(state.read_text())["terminals"]


def run_call(state) -> list:
    return next(c for c in hc_calls(state) if c[0] == "run")


@pytest.mark.parametrize("mode,terminal,binary,expected", [
    ("auto", "t3", True, True),
    ("auto", None, True, False),       # hc installed but this is not an hc terminal
    ("hc", None, True, True),          # forced
    ("hc", "t3", False, False),        # no binary
    ("auto", "t3", False, False),
    ("herdr", "t3", True, False),      # forced to the other backend
    ("sync", "t3", True, False),
    ("process", "t3", True, False),
])
def test_hc_usable_truth_table(env, monkeypatch, mode, terminal, binary, expected):
    from office import dispatch
    if binary:
        install_hc(env, monkeypatch)
    monkeypatch.setenv("OFFICE_LAUNCHER", mode)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    if terminal:
        monkeypatch.setenv("HC_TERMINAL_ID", terminal)
    assert dispatch.hc_usable() is expected


def test_pane_backend_prefers_herdr_and_honours_forcing(env, monkeypatch):
    from office import dispatch
    install_hc(env, monkeypatch)
    herdr = env.bin / "herdr"
    herdr.write_text("#!/bin/sh\nexit 0\n")
    herdr.chmod(0o755)
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.setenv("HC_TERMINAL_ID", ORCH)
    assert dispatch.pane_backend() == "hc"
    monkeypatch.setenv("HERDR_ENV", "1")
    assert dispatch.pane_backend() == "herdr"  # a herdr session behaves as before
    monkeypatch.setenv("OFFICE_LAUNCHER", "hc")
    assert dispatch.pane_backend() == "herdr"  # the orchestrator's own terminal first, the override second
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    assert dispatch.pane_backend() == "herdr"
    monkeypatch.delenv("HERDR_ENV")
    assert dispatch.pane_backend() == "hc"  # an hc terminal is still an hc terminal under OFFICE_LAUNCHER=herdr
    monkeypatch.delenv("HC_TERMINAL_ID")
    monkeypatch.setenv("OFFICE_LAUNCHER", "hc")
    assert dispatch.pane_backend() == "hc"  # no terminal names one: the override applies
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    assert dispatch.pane_backend() is None  # herdr still needs a herdr session
    monkeypatch.setenv("OFFICE_LAUNCHER", "sync")
    monkeypatch.setenv("HERDR_ENV", "1")
    assert dispatch.pane_backend() is None


def launch_in_hc(env, monkeypatch, *, settings=None, terminals=None, **launch_kwargs):
    """Launch the approved run's T1 worker dispatch from inside the fake hc terminal t3."""
    state = install_hc(env, monkeypatch, terminals)
    run, d = _live_dispatch(env, monkeypatch)
    for key, value in {"HC_TERMINAL_ID": ORCH, "OFFICE_LAUNCHER": "auto", "OFFICE_HC_START_WAIT": "0",
                       **(settings or {})}.items():  # wait 0: the handshake is off unless a test turns it on
        monkeypatch.setenv(key, value)
    from office import dispatch, paths
    monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {"PYTHONPATH": "/office/src"}))
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "brief.md").write_text("ROLE executor\n")
    res = dispatch.launch(run, d, "worker", ddir, cwd=env.repo, **launch_kwargs)
    return state, run, d, ddir, res


def _dispatch_row(env, did):
    con = env.con()
    try:
        return dict(con.execute("SELECT * FROM dispatches WHERE id=?", (did,)).fetchone())
    finally:
        con.close()


@pytest.mark.approved
def test_launch_in_hc_hosts_the_supervisor_in_a_labelled_terminal(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    assert res == {"launcher": "hc", "pane": "t11", "supervisor": "pane"}
    row = _dispatch_row(env, d["id"])
    assert row["launcher"] == "hc" and row["pane_id"] == "t11" and row["status"] == "running"
    argv = run_call(state)
    assert argv[:2] == ["run", "--bg"] and "--no-parent" in argv
    assert argv[argv.index("--name") + 1] == f"ao-{d['id'][:8].lower()}-worker"
    assert argv[argv.index("--cwd") + 1] == str(env.repo)
    labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]
    assert f"herdr.space={SPACE}" in labels  # the orchestrator's own space
    assert f"office.run={run['id']}" in labels and f"office.dispatch={d['id']}" in labels
    assert any(label.startswith("herdr.title=") for label in labels)
    program = argv[argv.index("--") + 1:]
    assert program[0] == "/usr/bin/env" and program[1] == f"PATH={os.environ['PATH']}"  # the core's PATH is minimal
    assert "PYTHONPATH=/office/src" in program
    assert program[-3:-1] == ["/bin/sh", "-c"]
    line = program[-1]
    assert str(ddir / "agent.env") in line and "_supervise " + d["id"] in line and "tail -n +1 -f" in line
    assert str(ddir / "output.log") in line and "exit $rc" in line
    spec = json.loads((ddir / "launch.json").read_text())
    assert spec["supervisor"] == "pane" and spec["hc_terminal"] == "t11"
    assert spec["rendered_launches"]["hc"]["prompt_transport"] == "hc terminal"


@pytest.mark.approved
def test_launch_in_hc_without_an_orchestrator_space_omits_the_label(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, settings={"HC_TERMINAL_ID": "t4"},
                                            terminals={"t4": {"address": "t4", "name": None, "labels": {}, "state": "live"}})
    assert res["launcher"] == "hc"
    assert not any(a.startswith("herdr.space=") for a in run_call(state))


@pytest.mark.approved
def test_hc_run_failure_falls_back_to_a_detached_process_with_a_notice(env, monkeypatch):
    monkeypatch.setenv("FAKE_HC_RUN_FAIL", "1")
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    assert res["launcher"] == "process-fallback"
    assert _dispatch_row(env, d["id"])["launcher"] == "process-fallback"
    spec = json.loads((ddir / "launch.json").read_text())
    assert spec["fallback_reason"] == "no hc terminal could be opened" and "supervisor" not in spec
    from test_herdr_agent_launch import _launch_events
    assert any("no hc terminal could be opened" in e for e in _launch_events(env, run))


@pytest.mark.approved
def test_herdr_is_preferred_when_herdr_env_is_set(env, monkeypatch):
    from test_herdr_agent_launch import launch_in_herdr
    install_hc(env, monkeypatch)
    monkeypatch.setenv("HC_TERMINAL_ID", ORCH)
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, settings={"OFFICE_LAUNCHER": "auto"})
    assert res["launcher"] == "herdr"
    assert hc_calls(env.tmp / "hc-state.json") == []  # hc never touched


@pytest.mark.approved
def test_cli_under_hc_stays_external_and_names_herdr(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, cli="claude --model x")
    assert res["launcher"] == "external"
    from test_herdr_agent_launch import _launch_events
    assert any("--cli needs a herdr session" in e for e in _launch_events(env, run))
    assert not any(c[0] == "run" for c in hc_calls(state))


def _set_pid(env, did, pid):
    con = env.con()
    try:
        con.execute("UPDATE dispatches SET pid=? WHERE id=?", (pid, did))
        con.commit()
    finally:
        con.close()


HANDSHAKE = {"OFFICE_HC_START_WAIT": "0.4", "OFFICE_HC_START_POLL": "0.05"}


@pytest.mark.approved
def test_a_terminal_that_ends_before_the_supervisor_starts_falls_back_and_is_removed(env, monkeypatch):
    monkeypatch.setenv("FAKE_HC_RUN_EXIT", "1")  # hc run answers with an address, then the shell line dies
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, settings=HANDSHAKE)
    assert res["launcher"] == "process-fallback"
    assert _dispatch_row(env, d["id"])["launcher"] == "process-fallback"
    assert "t11" not in hc_terminals(state)  # killed if live, then removed
    spec = json.loads((ddir / "launch.json").read_text())
    assert "ended (exit 97) before the supervisor started" in spec["fallback_reason"]
    assert "supervisor" not in spec and "hc_terminal" not in spec
    from test_herdr_agent_launch import _launch_events
    assert any("before the supervisor started" in e and "running headless instead" in e for e in _launch_events(env, run))


@pytest.mark.approved
def test_a_live_terminal_whose_supervisor_never_starts_times_out_and_falls_back(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, settings=HANDSHAKE)
    assert res["launcher"] == "process-fallback"
    calls = hc_calls(state)
    assert ["kill", "t11"] in calls and ["rm", "t11"] in calls and "t11" not in hc_terminals(state)
    assert "did not start in hc terminal t11 within 0.4s" in json.loads((ddir / "launch.json").read_text())["fallback_reason"]


@pytest.mark.approved
def test_a_supervisor_that_recorded_its_pid_is_a_started_launch(env, monkeypatch):
    from office import dispatch
    state = install_hc(env, monkeypatch)
    run, d = _live_dispatch(env, monkeypatch)
    _set_pid(env, d["id"], os.getpid())  # what the supervisor's own mark records
    for key, value in {"HC_TERMINAL_ID": ORCH, "OFFICE_LAUNCHER": "auto", **HANDSHAKE}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {}))
    from office import paths
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "brief.md").write_text("ROLE executor\n")
    res = dispatch.launch(run, d, "worker", ddir, cwd=env.repo)
    assert res["launcher"] == "hc" and "t11" in hc_terminals(state)
    assert not any(c[0] in ("kill", "rm") for c in hc_calls(state))


def test_a_stale_terminal_is_removed_only_when_it_is_labelled_for_the_dispatch(env, monkeypatch):
    from office import hc
    state = install_hc(env, monkeypatch, {"t20": {**_terminal("ao-a", "RUN-A", "live", dispatch="d1"), "address": "t20"}})
    assert hc.remove_dispatch_terminal("t20", "other") is False and "t20" in hc_terminals(state)
    assert hc.remove_dispatch_terminal("t20", "d1") is True and "t20" not in hc_terminals(state)


def test_hc_line_missing_env_file_exits_without_starting_the_supervisor(tmp_path):
    from office import dispatch
    marker = tmp_path / "ran"
    sup = [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]
    line = dispatch._hc_line(tmp_path / "missing.env", tmp_path, sup, str(tmp_path / "output.log"))
    proc = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0 and not marker.exists()  # POSIX sh exits on a failed dot


def _terminal(name, run, state="finished", dispatch="d1"):
    labels = {"office.run": run, "office.dispatch": dispatch} if run else {}
    return {"address": name, "name": name, "labels": labels, "state": state}


@pytest.mark.approved
def test_close_removes_only_terminals_labelled_for_the_run(env, monkeypatch):
    from office import dispatch
    terminals = {
        "t20": {**_terminal("ao-done", "RUN-A"), "address": "t20"},
        "t21": {**_terminal("ao-live", "RUN-A", "live"), "address": "t21"},
        "t22": {**_terminal("ao-other", "RUN-B"), "address": "t22"},
        "t23": {**_terminal("ao-unlabelled", None), "address": "t23"},
        "t24": {**_terminal("review", None, "live"), "address": "t24"},
    }
    state = install_hc(env, monkeypatch, terminals)
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.setenv("HC_TERMINAL_ID", ORCH)
    removed = dispatch.close_hc_terminals({"id": "RUN-A"})
    assert sorted(removed) == ["t20", "t21"]
    left = hc_terminals(state)
    assert set(left) == {ORCH, "t22", "t23", "t24"} and left["t24"]["state"] == "live"
    touched = {c[1] for c in hc_calls(state) if c[0] in ("kill", "rm")}
    assert touched == {"t20", "t21"}


@pytest.mark.approved
def test_close_keeps_terminals_of_kept_dispatches(env, monkeypatch):
    from office import hc
    terminals = {"t20": {**_terminal("ao-a", "RUN-A", dispatch="keepme"), "address": "t20"},
                 "t21": {**_terminal("ao-b", "RUN-A", dispatch="gone"), "address": "t21"}}
    state = install_hc(env, monkeypatch, terminals)
    assert hc.remove_run_terminals("RUN-A", keep_dispatches={"keepme"}) == ["t21"]
    assert "t20" in hc_terminals(state)


@pytest.mark.approved
def test_close_without_hc_or_hc_use_does_nothing(env, monkeypatch):
    from office import dispatch
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    assert dispatch.close_hc_terminals({"id": "RUN-A"}) == []  # no hc binary
    state = install_hc(env, monkeypatch, {"t20": {**_terminal("ao-a", "RUN-A"), "address": "t20"}})
    assert dispatch.close_hc_terminals({"id": "RUN-A"}) == []  # not an hc session and no hc dispatch recorded
    assert not any(c[0] in ("kill", "rm") for c in hc_calls(state))


def test_stopping_a_dispatch_kills_only_its_own_terminal(env, monkeypatch):
    from office import hc
    terminals = {"t20": {**_terminal("ao-a", "RUN-A", "live", dispatch="d1"), "address": "t20"},
                 "t21": {**_terminal("ao-b", "RUN-A", "live", dispatch="d2"), "address": "t21"}}
    state = install_hc(env, monkeypatch, terminals)
    assert hc.kill_dispatch_terminal("t20", "d1") is True
    assert hc.kill_dispatch_terminal("t21", "d1") is False  # labelled for another dispatch
    left = hc_terminals(state)
    assert left["t20"]["state"] == "finished" and left["t21"]["state"] == "live"


def test_doctor_lines_with_hc_absent_are_one_calm_line(env, monkeypatch):
    from office import hc
    monkeypatch.setenv("PATH", str(env.tmp / "empty"))
    assert hc.doctor_lines() == ["hc: not installed (optional: herdr-core launcher backend)"]


def test_doctor_lines_report_version_core_and_a_minimal_core_path(env, monkeypatch):
    from office import hc
    install_hc(env, monkeypatch)
    monkeypatch.setenv("PATH", f"{env.bin}:/opt/homebrew/bin:/usr/bin:/bin")
    lines = hc.doctor_lines()
    text = "\n".join(lines)
    assert "hc 0.1.22" in text and "hc core: reachable" in text
    assert "hc core PATH is minimal" in text and "hc server restart --fresh" in text
    monkeypatch.setenv("FAKE_HC_CORE_PATH", "/opt/homebrew/bin:/usr/bin:/bin")
    assert "minimal" not in "\n".join(hc.doctor_lines())
    monkeypatch.setenv("FAKE_HC_DOWN", "1")
    assert any("not reachable" in line for line in hc.doctor_lines())


DEAD_PID = 2 ** 22 + 12345
LONG_AGO = "2026-01-01T00:00:00+00:00"


def _reviewer(env, monkeypatch, launcher, *, pid=DEAD_PID, age=LONG_AGO):
    """A running reviewer on a running gate whose supervisor process is as given (a dead one, by default)."""
    from conftest import GOOD_ADD, approved_run
    from office import state as office_state
    approved_run(env, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": False}])
    con = env.con()
    run = office_state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    con.execute("INSERT INTO gates(id, run_id, subject, kind, input_key, status, created_at) VALUES(?,?,?,?,?,?,?)",
                ("Ghc", run["id"], "integration", "integration_review", "integration:Iold", "running", age))
    con.execute("INSERT INTO dispatches(id, run_id, role, started_at, launched_at, kind, status, launcher, pane_id, pid, gate_id) "
                "VALUES('Dhc', ?, 'integration_reviewer', ?, ?, 'reviewer', 'running', ?, 't20', ?, 'Ghc')",
                (run["id"], age, age, launcher, pid))
    con.commit()
    return con, run


def _row(con):
    return dict(con.execute("SELECT * FROM dispatches WHERE id='Dhc'").fetchone())


@pytest.mark.approved
@pytest.mark.parametrize("launcher", ["hc", "process", "process-fallback"])
def test_a_reviewer_whose_supervisor_process_died_unrecorded_is_ended_lost_and_its_gate_closed(env, monkeypatch, launcher):
    from office import dispatch
    install_hc(env, monkeypatch, {"t20": {**_terminal("ao-x", "RUN", "live", dispatch="Dhc"), "address": "t20"}})
    con, run = _reviewer(env, monkeypatch, launcher)
    notes = dispatch.reap_orphans(con, run)
    d = _row(con)
    assert notes and d["ended_at"] and d["status"] == "failed" and d["terminal_classification"] == "lost", d
    kinds = [r[0] for r in con.execute("SELECT kind FROM events WHERE dispatch_id='Dhc'")]
    assert "dispatch.ended" in kinds and "dispatch.reaped" in kinds
    gate = con.execute("SELECT status, verdict FROM gates WHERE id='Ghc'").fetchone()
    assert (gate[0], gate[1]) == ("done", "UNAVAILABLE")


@pytest.mark.approved
def test_a_dead_hc_supervisor_leaves_its_terminal_killed(env, monkeypatch):
    from office import dispatch
    state = install_hc(env, monkeypatch, {"t20": {**_terminal("ao-x", "RUN", "live", dispatch="Dhc"), "address": "t20"}})
    con, run = _reviewer(env, monkeypatch, "hc")
    dispatch.reap_orphans(con, run)
    assert hc_terminals(state)["t20"]["state"] == "finished"


@pytest.mark.approved
def test_a_live_or_fresh_or_pidless_supervisor_is_never_settled(env, monkeypatch):
    from office import dispatch
    con, run = _reviewer(env, monkeypatch, "hc", pid=os.getpid())
    assert dispatch.reap_orphans(con, run) == [] and _row(con)["ended_at"] is None  # alive
    con.execute("UPDATE dispatches SET pid=?, launched_at=?, started_at=? WHERE id='Dhc'",
                (DEAD_PID, dispatch.now_iso(), dispatch.now_iso()))
    con.commit()
    assert dispatch.reap_orphans(con, run) == [] and _row(con)["ended_at"] is None  # inside the grace
    con.execute("UPDATE dispatches SET pid=NULL, launched_at=?, started_at=? WHERE id='Dhc'", (LONG_AGO, LONG_AGO))
    con.commit()
    assert dispatch.reap_orphans(con, run) == [] and _row(con)["ended_at"] is None  # supervisor not started: the handshake's


@pytest.mark.approved
def test_wait_settles_a_dead_hc_supervisor_instead_of_waiting_four_hours(env, monkeypatch):
    from office import dispatch
    con, run = _reviewer(env, monkeypatch, "hc")
    con.close()
    out = dispatch._wait_terminal("Dhc", timeout=10)
    assert out["terminal"] == "lost" and out["exit_code"] is None, out


@pytest.mark.approved
def test_a_dead_hc_executor_is_ended_lost_and_blocks_its_task(env, monkeypatch):
    from office import dispatch, state as office_state
    state = install_hc(env, monkeypatch)
    run, d = _live_dispatch(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE dispatches SET launcher='hc', pid=?, launched_at=?, started_at=?, status='running', ended_at=NULL "
                "WHERE id=?", (DEAD_PID, LONG_AGO, LONG_AGO, d["id"]))
    con.commit()
    row = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (d["id"],)).fetchone())
    note = dispatch.settle_dead_process_supervisor(con, run, row)
    assert note and "ended as lost" in note
    done = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (d["id"],)).fetchone())
    assert done["status"] == "failed" and done["terminal_classification"] == "lost" and done["ended_at"]
    task = office_state.get_task(con, run["id"], "T1")
    assert task["status"] != "running"


def _supervise_with_preflight(monkeypatch, seen):
    """Run supervise() in the main thread with a recording preflight that stops the launch before any agent starts."""
    from office import adapters
    monkeypatch.setenv("OFFICE_PREFLIGHT", "on")

    def preflight(adapter, model):
        seen.append("preflight")
        return False, "stopped by the test"
    monkeypatch.setattr(adapters, "run_preflight", preflight)


@pytest.mark.approved
def test_supervise_claims_the_dispatch_before_preflight(env, monkeypatch):
    from office import dispatch
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    assert res["launcher"] == "hc"
    seen = []

    def preflight(adapter, model):
        row = _dispatch_row(env, d["id"])
        seen.append((row["supervisor_claim"], row["pid"]))  # what a launcher's handshake would see
        return False, "stopped by the test"
    from office import adapters
    monkeypatch.setenv("OFFICE_PREFLIGHT", "on")
    monkeypatch.setattr(adapters, "run_preflight", preflight)
    assert dispatch.supervise(d["id"]) == 1
    assert seen == [(str(os.getpid()), os.getpid())]


@pytest.mark.approved
def test_a_slow_start_after_supervisor_entry_does_not_trip_the_handshake(env, monkeypatch):
    """The supervisor claims the dispatch at entry; preflight and agent startup after that can take longer than the wait."""
    import threading
    import time as time_mod
    from office import dispatch, hc
    real_start = hc.start

    def start_then_enter(args):
        address = real_start(args)
        did = next(a.split("=", 1)[1] for a in args if a.startswith("office.dispatch="))
        run_id = next(a.split("=", 1)[1] for a in args if a.startswith("office.run="))
        threading.Timer(0.1, lambda: dispatch._claim_supervisor({"id": run_id}, did)).start()  # entered; still starting
        return address
    monkeypatch.setattr(hc, "start", start_then_enter)
    t0 = time_mod.monotonic()
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, settings={"OFFICE_HC_START_WAIT": "5", "OFFICE_HC_START_POLL": "0.05"})
    assert res["launcher"] == "hc" and time_mod.monotonic() - t0 < 4
    assert "t11" in hc_terminals(state) and not any(c[0] in ("kill", "rm") for c in hc_calls(state))


@pytest.mark.approved
def test_a_late_second_supervisor_refuses_to_run(env, monkeypatch):
    from office import dispatch
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE dispatches SET supervisor_claim=? WHERE id=?", (str(os.getppid()), d["id"]))  # a live other process
    con.commit()
    con.close()
    seen = []
    _supervise_with_preflight(monkeypatch, seen)
    assert dispatch.supervise(d["id"]) == 0
    row = _dispatch_row(env, d["id"])
    assert seen == [] and row["ended_at"] is None and row["supervisor_claim"] == str(os.getppid())


@pytest.mark.approved
def test_a_supervisor_takes_over_the_claim_of_a_dead_one_and_never_runs_an_ended_dispatch(env, monkeypatch):
    from office import dispatch
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE dispatches SET supervisor_claim=? WHERE id=?", (str(2 ** 22 + 12345), d["id"]))
    con.commit()
    seen = []
    _supervise_with_preflight(monkeypatch, seen)
    assert dispatch.supervise(d["id"]) == 1 and seen == ["preflight"]  # the dead claimant's slot was taken over
    assert _dispatch_row(env, d["id"])["ended_at"]  # the preflight stop recorded its end
    seen.clear()
    assert dispatch.supervise(d["id"]) == 0 and seen == []  # an ended dispatch is never supervised again


@pytest.mark.approved
def test_the_launcher_and_terminal_are_recorded_before_the_handshake_so_a_revoke_finds_them(env, monkeypatch):
    from office import hc
    seen = []
    real = hc.call_json

    def spy(args, timeout=30):
        if args[:1] == ["get"] and args[1] != ORCH:
            row = _dispatch_row(env, _DID[0])
            seen.append((row["launcher"], row["pane_id"]))
        return real(args, timeout)
    _DID = [None]
    monkeypatch.setattr(hc, "call_json", spy)
    state = install_hc(env, monkeypatch)
    run, d = _live_dispatch(env, monkeypatch)
    _DID[0] = d["id"]
    for key, value in {"HC_TERMINAL_ID": ORCH, "OFFICE_LAUNCHER": "auto", **HANDSHAKE}.items():
        monkeypatch.setenv(key, value)
    from office import dispatch, paths
    monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {}))
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "brief.md").write_text("ROLE executor\n")
    dispatch.launch(run, d, "worker", ddir, cwd=env.repo)  # the handshake polls hc get and times out
    assert seen and all(s == ("hc", "t11") for s in seen), seen


def test_a_claimed_dispatch_with_no_launcher_yet_is_stoppable():
    from office import dispatch
    assert dispatch._stoppable({"launcher": None, "supervisor_claim": "123"}) is True
    assert dispatch._stoppable({"launcher": None}) is False
    assert dispatch._stoppable({"launcher": "sync", "supervisor_claim": "123"}) is False
    assert dispatch._stoppable({"launcher": "external", "supervisor_claim": "123"}) is False
    assert dispatch._stoppable({"launcher": "hc"}) is True


@pytest.mark.approved
def test_a_revoked_dispatch_never_starts_its_agent(env, monkeypatch):
    from office import dispatch, adapters
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    spawned = []
    monkeypatch.setattr(dispatch, "_spawn_agent", lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(AssertionError))
    real = adapters.run_preflight

    def preflight_then_revoke(adapter, model):
        con = env.con()
        con.execute("UPDATE dispatches SET status='cancelled', ended_at=? WHERE id=?", (dispatch.now_iso(), d["id"]))
        con.commit()
        con.close()
        return True, ""  # the revoke landed after the claim, during preflight
    monkeypatch.setenv("OFFICE_PREFLIGHT", "on")
    monkeypatch.setattr(adapters, "run_preflight", preflight_then_revoke)
    assert dispatch.supervise(d["id"]) == 0 and spawned == []
    assert _dispatch_row(env, d["id"])["status"] == "cancelled"


@pytest.mark.approved
def test_a_supervisor_that_crashed_after_claiming_while_launching_is_ended_lost(env, monkeypatch):
    from office import dispatch
    install_hc(env, monkeypatch, {"t20": {**_terminal("ao-x", "RUN", "live", dispatch="Dhc"), "address": "t20"}})
    con, run = _reviewer(env, monkeypatch, "hc", pid=None)
    con.execute("UPDATE dispatches SET status='launching', supervisor_claim=? WHERE id='Dhc'", (str(DEAD_PID),))
    con.commit()
    notes = dispatch.reap_orphans(con, run)
    d = _row(con)
    assert notes and d["status"] == "failed" and d["terminal_classification"] == "lost" and d["ended_at"], d
    assert con.execute("SELECT verdict FROM gates WHERE id='Ghc'").fetchone()[0] == "UNAVAILABLE"


@pytest.mark.approved
def test_a_launching_dispatch_with_no_claim_or_a_live_claim_is_left_alone(env, monkeypatch):
    from office import dispatch
    con, run = _reviewer(env, monkeypatch, "hc", pid=None)
    con.execute("UPDATE dispatches SET status='launching' WHERE id='Dhc'")
    con.commit()
    assert dispatch.reap_orphans(con, run) == [] and _row(con)["ended_at"] is None  # no claim yet
    con.execute("UPDATE dispatches SET supervisor_claim=? WHERE id='Dhc'", (str(os.getpid()),))
    con.commit()
    assert dispatch.reap_orphans(con, run) == [] and _row(con)["ended_at"] is None  # a live claim


@pytest.mark.approved
def test_wait_settles_a_launching_dispatch_whose_claimed_supervisor_died(env, monkeypatch):
    from office import dispatch
    con, run = _reviewer(env, monkeypatch, "hc")
    con.execute("UPDATE dispatches SET status='launching', supervisor_claim=? WHERE id='Dhc'", (str(DEAD_PID),))
    con.commit()
    con.close()
    assert dispatch._wait_terminal("Dhc", timeout=10)["terminal"] == "lost"


def _fake_herdr_binary(env):
    herdr = env.bin / "herdr"
    herdr.write_text("#!/bin/sh\nexit 0\n")
    herdr.chmod(0o755)


def _agent_env(monkeypatch, run, did="Dagent0001"):
    """This process is one of the run's own agents (a worker's submit, a supervisor's relaunch)."""
    monkeypatch.setenv("OFFICE_DISPATCH_ID", did)
    monkeypatch.setenv("OFFICE_RUN_ID", run["id"])


@pytest.mark.approved
def test_orchestrator_terminal_is_recorded_and_agents_follow_it_not_their_own(env, monkeypatch):
    """Journey 5703672e: an hc-hosted worker's office command launched the next dispatch in hc while the
    orchestrator sat in a herdr pane. The orchestrator's record decides; the agent's own terminal does not."""
    from office import dispatch, paths
    install_hc(env, monkeypatch)
    _fake_herdr_binary(env)
    run, d = _live_dispatch(env, monkeypatch)
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "wWR:p1")
    (env.tmp / "herdr.sock").write_text("")  # the orchestrator's server: recorded, and still there
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(env.tmp / "herdr.sock"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    assert dispatch.pane_backend(run) == "herdr"
    rec = json.loads((paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).read_text())
    assert rec["backend"] == "herdr" and rec["herdr_pane"] == "wWR:p1"
    # The same run, from inside an hc-hosted agent: no herdr env, an hc terminal of its own.
    monkeypatch.delenv("HERDR_ENV")
    monkeypatch.delenv("HERDR_PANE_ID")
    monkeypatch.setenv("HC_TERMINAL_ID", "t22")
    _agent_env(monkeypatch, run)
    assert dispatch.pane_backend(run) == "herdr"
    assert dispatch._herdr_anchor(run) == "wWR:p1"  # split beside the orchestrator, not the agent
    assert json.loads((paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).read_text()) == rec  # agents never rewrite it
    # Another run's agent is an orchestrator for this one (a nested run starts from inside a worker).
    monkeypatch.setenv("OFFICE_RUN_ID", "other-run")
    assert dispatch.pane_backend(run) == "hc"


@pytest.mark.approved
def test_hc_orchestrator_record_places_agents_in_its_space_and_tab(env, monkeypatch):
    """An hc orchestrator's space and tab are recorded; a launch started from inside a herdr-hosted agent of the
    same run still lands in hc, labelled with that space and tab."""
    from office import dispatch, paths
    state = install_hc(env, monkeypatch, {ORCH: {"address": ORCH, "name": None, "state": "live",
                                                 "labels": {"herdr.space": SPACE, "herdr.tab": "tab-7"}}})
    _fake_herdr_binary(env)
    run, d = _live_dispatch(env, monkeypatch)
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.delenv("HERDR_ENV", raising=False)
    monkeypatch.setenv("HC_TERMINAL_ID", ORCH)
    assert dispatch.pane_backend(run) == "hc"
    rec = json.loads((paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).read_text())
    assert rec == {"backend": "hc", "hc_terminal": ORCH, "hc_space": SPACE, "hc_tab": "tab-7"}
    monkeypatch.delenv("HC_TERMINAL_ID")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:pAgent")
    _agent_env(monkeypatch, run)
    assert dispatch.pane_backend(run) == "hc"
    assert dispatch._hc_placement(run) == {"herdr.space": SPACE, "herdr.tab": "tab-7"}
    gets = [c for c in hc_calls(state) if c[0] == "get"]
    dispatch._hc_placement(run)
    assert [c for c in hc_calls(state) if c[0] == "get"] == gets  # read from the record, no hc lookup


@pytest.mark.approved
def test_launch_in_hc_copies_the_orchestrator_tab_label(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, terminals={
        ORCH: {"address": ORCH, "name": None, "state": "live", "labels": {"herdr.space": SPACE, "herdr.tab": "tab-7"}}})
    assert res["launcher"] == "hc"
    labels = [a for i, a in enumerate(run_call(state)) if i and run_call(state)[i - 1] == "--label"]
    assert f"herdr.space={SPACE}" in labels and "herdr.tab=tab-7" in labels


@pytest.mark.approved
def test_legacy_run_without_a_record_follows_its_herdr_layout(env, monkeypatch):
    """Runs started before the record (Journey 5703672e) are steered by the herdr layout they already have."""
    from office import dispatch, paths
    install_hc(env, monkeypatch)
    _fake_herdr_binary(env)
    run, d = _live_dispatch(env, monkeypatch)
    (paths.run_dir(run["id"]) / "herdr-tab.json").write_text(json.dumps({"anchor": "wWR:p1", "mode": "split", "panes": []}))
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.delenv("HERDR_ENV", raising=False)
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(env.tmp / "herdr.sock"))
    monkeypatch.setenv("HC_TERMINAL_ID", "t22")
    _agent_env(monkeypatch, run)
    assert dispatch.pane_backend(run) == "herdr"
    assert dispatch._herdr_anchor(run) == "wWR:p1"
    assert not (paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).exists()


@pytest.mark.approved
def test_agent_launch_from_an_hc_terminal_splits_beside_the_herdr_orchestrator(env, monkeypatch):
    """End to end through launch(): the relaunch an hc-hosted agent triggers opens a herdr pane split from the
    orchestrator's recorded pane, and hc is never called."""
    from test_herdr_agent_launch import launch_in_herdr
    from office import dispatch
    install_hc(env, monkeypatch)
    monkeypatch.setattr(dispatch, "_agent_process", lambda run: True)
    monkeypatch.setattr(dispatch, "read_launcher_record", lambda run: {"backend": "herdr", "herdr_pane": "w1:pORCH"})
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, settings={
        "OFFICE_LAUNCHER": "auto", "HERDR_ENV": "0", "HERDR_PANE_ID": "w1:pAGENT", "HC_TERMINAL_ID": "t22",
        "HERDR_SOCKET_PATH": str(env.tmp / "herdr.sock")})
    assert res["launcher"] == "herdr"
    assert hc_calls(env.tmp / "hc-state.json") == []
    calls = json.loads(state_file.read_text()).get("calls") or []
    splits = [c for c in calls if c[:2] == ["pane", "split"]]
    assert splits and splits[0][splits[0].index("--pane") + 1] == "w1:pORCH"


@pytest.mark.approved
def test_agent_never_falls_back_to_its_own_terminal_when_the_recorded_backend_is_unreachable(env, monkeypatch):
    """Review R1: a run recorded as herdr whose herdr cannot be reached launches detached, not in the agent's hc."""
    from office import dispatch, paths
    install_hc(env, monkeypatch)
    run, d = _live_dispatch(env, monkeypatch)
    which = dispatch.shutil.which
    monkeypatch.setattr(dispatch.shutil, "which", lambda name, *a, **k: None if name == "herdr" else which(name, *a, **k))
    (paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).write_text(json.dumps({"backend": "herdr", "herdr_pane": "w1:p1"}))
    monkeypatch.setenv("OFFICE_LAUNCHER", "hc")
    monkeypatch.delenv("HERDR_ENV", raising=False)
    monkeypatch.setenv("HC_TERMINAL_ID", "t22")
    _agent_env(monkeypatch, run)
    assert dispatch.pane_backend(run) is None


@pytest.mark.approved
def test_agent_uses_the_orchestrators_recorded_herdr_socket(env, monkeypatch):
    """Review R2: an agent whose environment names another herdr server launches through the recorded one."""
    from office import dispatch, paths
    _fake_herdr_binary(env)
    run, d = _live_dispatch(env, monkeypatch)
    sock = env.tmp / "orchestrator.sock"
    sock.write_text("")
    (paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).write_text(json.dumps(
        {"backend": "herdr", "herdr_pane": "w1:p1", "herdr_socket": str(sock)}))
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(env.tmp / "other.sock"))
    _agent_env(monkeypatch, run)
    assert dispatch.pane_backend(run) == "herdr"
    assert os.environ["HERDR_SOCKET_PATH"] == str(sock)
    sock.unlink()  # the recorded server is gone: detached, never the inherited one
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(env.tmp / "other.sock"))
    assert dispatch.pane_backend(run) is None


@pytest.mark.approved
def test_orchestrator_on_herdrs_default_socket_records_it(env, monkeypatch):
    """Review R3: an orchestrator without HERDR_SOCKET_PATH records herdr's default socket, so agents use it."""
    from office import dispatch, paths
    _fake_herdr_binary(env)
    run, d = _live_dispatch(env, monkeypatch)
    default = env.tmp / "default.sock"
    default.write_text("")
    monkeypatch.setattr(dispatch, "_default_herdr_socket", lambda: str(default))
    monkeypatch.setenv("OFFICE_LAUNCHER", "auto")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    assert dispatch.pane_backend(run) == "herdr"
    rec = json.loads((paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD).read_text())
    assert rec["herdr_socket"] == str(default)
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(env.tmp / "agent.sock"))
    _agent_env(monkeypatch, run)
    assert dispatch.pane_backend(run) == "herdr"
    assert os.environ["HERDR_SOCKET_PATH"] == str(default)


@pytest.mark.approved
def test_launch_in_hc_joins_the_tab_the_window_shows_the_orchestrator_in(env, monkeypatch):
    """An orchestrator with a space and no herdr.tab label sits in a tab herdr-app made for it: the dispatch carries
    that tab's id, so it opens as a split beside the orchestrator, not as a new tab."""
    install_hc(env, monkeypatch)
    install_herdr_app(env, {"spaces": [{"id": SPACE, "tabs": [
        {"id": "adopt:tb:t9", "terminals": [{"terminal": "t9"}]},
        {"id": "tb-orch", "terminals": [{"terminal": ORCH}]}]}]})
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, settings={})
    labels = [a for a in run_call(state) if a.startswith("herdr.")]
    assert f"herdr.space={SPACE}" in labels and "herdr.tab=tb-orch" in labels


@pytest.mark.approved
def test_launch_in_hc_with_no_window_uses_the_adopted_tab_id(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    assert f"herdr.tab=adopt:tb:{ORCH}" in run_call(state)


@pytest.mark.approved
def test_launch_in_hc_keeps_the_orchestrators_own_tab_label(env, monkeypatch):
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch, terminals={
        ORCH: {"address": ORCH, "name": None, "labels": {"herdr.space": SPACE, "herdr.tab": "tb-own"}, "state": "live"}})
    argv = run_call(state)
    assert "herdr.tab=tb-own" in argv and not any(a.startswith("herdr.tab=adopt") for a in argv)


def _stale_env(env, monkeypatch, **extra):
    from office import hc
    herdr = env.bin / "herdr"  # the inherited pane counts only where a herdr binary exists; do not depend on the host's
    herdr.write_text("#!/bin/sh\nexit 0\n")
    herdr.chmod(0o755)
    for key, value in {"OFFICE_LAUNCHER": "auto", "HC_TERMINAL_ID": ORCH, "HERDR_ENV": "1", "HERDR_PANE_ID": "wYT:p1",
                       "HERDR_WORKSPACE_ID": "wYT", "HERDR_TAB_ID": "wYT:t1", **extra}.items():
        monkeypatch.setenv(key, value)
    for key in (hc.STALE_HERDR_PANE, hc.HERDR_CHECKED):
        monkeypatch.delenv(key, raising=False)


def _orchestrator(pid, state="live"):
    return {ORCH: {"address": ORCH, "name": None, "labels": {"herdr.space": SPACE}, "state": state, "pid": pid}}


def test_an_hc_terminal_ignores_a_herdr_pane_its_core_passed_on(env, monkeypatch):
    """The hc core was started from a herdr pane, so its terminals inherit HERDR_ENV and that pane's ids, whether or
    not the pane is still open. Inside its own hc terminal Office drops them and is the hc terminal it is."""
    from office import dispatch, hc
    install_hc(env, monkeypatch, _orchestrator(os.getpid()))
    _stale_env(env, monkeypatch)
    assert dispatch.pane_backend() == "herdr"  # before: the inherited pane wins
    assert hc.drop_stale_herdr_env() == "wYT:p1"
    assert not any(os.environ.get(k) for k in hc.HERDR_PANE_VARS)
    assert dispatch.pane_backend() == "hc"
    assert any("HERDR_PANE_ID=wYT:p1" in line for line in hc.doctor_lines())
    calls = len(hc_calls(env.tmp / "hc-state.json"))
    monkeypatch.setenv("HERDR_PANE_ID", "wYT:p1")
    assert hc.drop_stale_herdr_env() is None  # settled once: a child office process does not ask hc again
    assert len(hc_calls(env.tmp / "hc-state.json")) == calls


def test_cli_entry_drops_a_stale_herdr_pane(env, monkeypatch, capsys):
    from office import cli, hc
    install_hc(env, monkeypatch, _orchestrator(os.getpid()))
    _stale_env(env, monkeypatch)
    assert cli.main(["--version"]) == 0
    assert "HERDR_PANE_ID" not in os.environ and "HERDR_ENV" not in os.environ
    assert os.environ[hc.STALE_HERDR_PANE] == "wYT:p1"


@pytest.mark.parametrize("pid,state", [(999_999_999, "live"), (None, "live"), ("own", "finished")])
def test_herdr_identity_is_kept_when_the_hc_terminal_is_not_this_process(env, monkeypatch, pid, state):
    """A herdr pane that only inherited HC_TERMINAL_ID (its hc terminal is not an ancestor), a terminal hc reports
    no pid for, or one that has ended: the herdr identity stays and herdr is used as before."""
    from office import dispatch, hc
    install_hc(env, monkeypatch, _orchestrator(os.getpid() if pid == "own" else pid, state))
    _stale_env(env, monkeypatch)
    assert hc.drop_stale_herdr_env() is None
    assert os.environ["HERDR_PANE_ID"] == "wYT:p1" and dispatch.pane_backend() == "herdr"


def test_herdr_identity_is_kept_when_hc_cannot_answer(env, monkeypatch):
    from office import hc
    install_hc(env, monkeypatch, _orchestrator(os.getpid()))
    _stale_env(env, monkeypatch, HC_TERMINAL_ID="t99")  # hc get fails: unknown, not stale, and not remembered
    assert hc.drop_stale_herdr_env() is None
    assert os.environ["HERDR_PANE_ID"] == "wYT:p1" and hc.HERDR_CHECKED not in os.environ


@pytest.mark.approved
@pytest.mark.parametrize("listing", [{"spaces": [{"id": SPACE, "tabs": [{"id": "tb-other", "terminals": [{"terminal": "t9"}]}]}]},
                                     "not json", {"spaces": ["x"]}])
def test_launch_in_hc_guesses_no_tab_when_the_window_does_not_list_the_orchestrator(env, monkeypatch, listing):
    """The window answered but does not show the orchestrator (or its answer cannot be read): a guessed tab id would
    open a stray tab, so the dispatch carries the space only."""
    install_hc(env, monkeypatch)
    install_herdr_app(env, listing)
    state, run, d, ddir, res = launch_in_hc(env, monkeypatch)
    assert res["launcher"] == "hc"
    argv = run_call(state)
    assert f"herdr.space={SPACE}" in argv and not any(a.startswith("herdr.tab=") for a in argv)

@pytest.mark.approved
def test_ended_herdr_reviewer_probes_only_when_cache_exists(env, monkeypatch):
    from office import dispatch, paths, rerun
    con, run = _reviewer(env, monkeypatch, 'herdr')
    con.execute("UPDATE dispatches SET ended_at=?, status='failed' WHERE id='Dhc'", (LONG_AGO,))
    calls = []
    original_probe = dispatch._review_process_gone
    monkeypatch.setattr(rerun, 'agent_alive', lambda d: False)
    monkeypatch.setattr(dispatch, '_review_process_gone', lambda run, d: calls.append(d['id']) or original_probe(run, d))
    dispatch.reap_orphans(con, run)
    assert calls == []
    cache = paths.run_dir(run['id']) / 'pycache' / 'Dhc'
    cache.mkdir(parents=True)
    monkeypatch.setattr(dispatch, '_review_process_gone', original_probe)
    monkeypatch.setattr(rerun, 'agent_alive', lambda d: None)
    dispatch.reap_orphans(con, run)
    assert cache.is_dir()
    def unavailable(d):
        raise OSError('unavailable')
    monkeypatch.setattr(rerun, 'agent_alive', unavailable)
    dispatch.reap_orphans(con, run)
    assert cache.is_dir()
    monkeypatch.setattr(rerun, 'agent_alive', lambda d: False)
    monkeypatch.setattr(dispatch, '_review_process_gone', lambda run, d: calls.append(d['id']) or original_probe(run, d))
    dispatch.reap_orphans(con, run)
    assert calls == ['Dhc'] and not cache.exists()


@pytest.mark.approved
def test_dead_reviewer_cache_waits_for_agent_then_reaps(env, monkeypatch):
    from office import dispatch, paths
    install_hc(env, monkeypatch, {"t20": {**_terminal("ao-x", "RUN", "live", dispatch="Dhc"), "address": "t20"}})
    con, run = _reviewer(env, monkeypatch, "process")
    cache = paths.run_dir(run['id']) / 'pycache' / 'Dhc'
    cache.mkdir(parents=True)
    (cache / 'x').write_text('x')
    pgid = dispatch._agent_pgid_file(run, 'Dhc')
    pgid.parent.mkdir(parents=True, exist_ok=True)
    pgid.write_text(str(os.getpid()))
    dispatch.reap_orphans(con, run)
    assert cache.exists()
    pgid.write_text(str(DEAD_PID))
    dispatch.reap_orphans(con, run)
    assert not cache.exists()


@pytest.mark.approved
def test_reviewer_supervisor_launch_failure_cleans_cache(env, monkeypatch):
    from office import dispatch, paths
    _, run, d, _, _ = launch_in_hc(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE dispatches SET kind='reviewer' WHERE id=?", (d['id'],))
    con.commit()
    con.close()
    cache = paths.run_dir(run['id']) / 'pycache' / d['id']
    cache.mkdir(parents=True)
    (cache / 'x').write_text('x')
    seen = []
    _supervise_with_preflight(monkeypatch, seen)
    assert dispatch.supervise(d['id']) == 1
    assert not cache.exists()


def test_reviewer_cache_waits_for_process_group(monkeypatch):
    from office import dispatch
    monkeypatch.setattr(dispatch.portable, 'IS_WINDOWS', False)
    monkeypatch.setattr(dispatch.os, 'killpg', lambda pid, sig: None)
    assert not dispatch._review_group_gone(123)
    def gone(pid, sig):
        raise ProcessLookupError()
    monkeypatch.setattr(dispatch.os, 'killpg', gone)
    assert dispatch._review_group_gone(123)


@pytest.mark.approved
@pytest.mark.parametrize('group_gone', [True, False])
def test_successful_reviewer_cache_follows_process_group(env, monkeypatch, group_gone):
    from office import adapters, dispatch, paths
    _, run, d, _, _ = launch_in_hc(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE dispatches SET kind='reviewer' WHERE id=?", (d['id'],))
    con.commit()
    con.close()
    root = paths.run_dir(run['id']) / 'pycache'
    cache = root / d['id']
    other = root / 'other-review'
    cache.mkdir(parents=True)
    other.mkdir()
    (cache / 'x').write_text('x')
    (other / 'x').write_text('x')
    monkeypatch.setenv('OFFICE_PREFLIGHT', 'off')
    monkeypatch.setattr(adapters, 'build_argv', lambda *a, **kw: ([sys.executable, '-c', 'print("done")'], {'prompt': 'file'}))
    monkeypatch.setattr(dispatch, '_review_group_gone', lambda pid: group_gone)
    released = []
    release_group = dispatch.portable.release_group
    clean_cache = dispatch._clean_review_cache

    def release(pid):
        release_group(pid)
        released.append(pid)

    def clean(run, reviewer):
        assert released, 'the process group must be released before its cache is removed'
        clean_cache(run, reviewer)

    monkeypatch.setattr(dispatch.portable, 'release_group', release)
    monkeypatch.setattr(dispatch, '_clean_review_cache', clean)
    assert dispatch.supervise(d['id']) == 0
    assert cache.exists() is (not group_gone)
    assert (other / 'x').exists()
