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
    data["terminals"][addr] = {{"address": addr, "name": flag("--name"), "labels": labels, "state": "live",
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
    return state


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
    assert dispatch.pane_backend() == "hc"
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    assert dispatch.pane_backend() == "herdr"
    monkeypatch.delenv("HERDR_ENV")
    assert dispatch.pane_backend() is None
    monkeypatch.setenv("OFFICE_LAUNCHER", "sync")
    assert dispatch.pane_backend() is None


def launch_in_hc(env, monkeypatch, *, settings=None, terminals=None, **launch_kwargs):
    """Launch the approved run's T1 worker dispatch from inside the fake hc terminal t3."""
    state = install_hc(env, monkeypatch, terminals)
    run, d = _live_dispatch(env, monkeypatch)
    for key, value in {"HC_TERMINAL_ID": ORCH, "OFFICE_LAUNCHER": "auto", **(settings or {})}.items():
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


def test_hc_line_runs_the_supervisor_tails_its_log_and_exits_with_its_code(tmp_path):
    from office import dispatch
    env_file = tmp_path / "agent.env"
    env_file.write_text("export OFFICE_TEST_MARK=seen\n")
    log = tmp_path / "output.log"
    sup = [sys.executable, "-c", f"import os, sys; open({str(log)!r}, 'a').write('hello from ' + os.environ['OFFICE_TEST_MARK'] + chr(10)); sys.exit(7)"]
    line = dispatch._hc_line(env_file, tmp_path, sup, str(log))
    proc = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 7, proc.stderr
    assert "hello from seen" in proc.stdout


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


def test_office_doctor_includes_the_hc_section_and_does_not_fail_on_it(env, monkeypatch):
    from office import doctor
    monkeypatch.setenv("PATH", f"{env.bin}:{os.environ['PATH']}")
    without = doctor.doctor()
    assert any(line.startswith("hc: ") for line in without.lines)
    install_hc(env, monkeypatch)
    monkeypatch.setenv("FAKE_HC_DOWN", "1")
    broken = doctor.doctor()
    assert any("hc core: not reachable" in line for line in broken.lines)
    assert broken.data["problems"] == without.data["problems"]
