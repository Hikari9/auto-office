"""#1425: a run's bound root pane outranks ambient Herdr env for placement (the 9f2d47e3 shape).

A watcher or detached job carries another workspace's HERDR_PANE_ID. Panes must still land beside the
run's bound root, the launcher record must keep naming that root, and panes split in the wrong workspace
earlier are closed with the run rather than orphaned.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from host_tools import write_launcher  # noqa: E402
from office import dispatch

ROOT = "wY4:p1"
WATCHER = "wSD:p5E"

FAKE_HERDR = r'''#!{python}
import json, os, sys
state = os.environ["FAKE_HERDR_STATE"]
data = json.load(open(state)) if os.path.exists(state) else {{"calls": [], "n": 0, "closed": []}}
args = sys.argv[1:]
data["calls"].append(args)
result = {{}}
if args[:2] == ["pane", "split"]:
    data["n"] += 1
    ws = args[args.index("--pane") + 1].split(":")[0]
    result = {{"pane": {{"pane_id": "%s:p%d" % (ws, 100 + data["n"])}}}}
elif args[:2] == ["pane", "get"] and args[2] in data["closed"]:
    json.dump(data, open(state, "w"))
    print(json.dumps({{"error": {{"code": "pane_not_found"}}}}))
    sys.exit(1)
elif args[:2] == ["pane", "get"]:
    result = {{"pane": {{"pane_id": args[2]}}}}
elif args[:2] == ["tab", "create"]:
    result = {{"tab": {{"tab_id": "wY4:t9"}}, "root_pane": {{"pane_id": "wY4:p900"}}}}
json.dump(data, open(state, "w"))
print(json.dumps({{"result": result}}))
'''


def _fake(env, monkeypatch, closed=()) -> Path:
    write_launcher(env.bin / "herdr", FAKE_HERDR.format(python=sys.executable))
    state = env.tmp / "herdr-1425.json"
    state.write_text(json.dumps({"calls": [], "n": 0, "closed": list(closed)}))
    monkeypatch.setenv("FAKE_HERDR_STATE", str(state))
    for var in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "OFFICE_HERDR_ANCHOR", "OFFICE_DISPATCH_ID", "OFFICE_RUN_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    return state


def _calls(state: Path, *prefix: str) -> list:
    calls = json.loads(state.read_text())["calls"]
    return [c for c in calls if c[: len(prefix)] == list(prefix)]


def _run(env, bound: str | None = ROOT) -> dict:
    from office import db, paths
    run = {"id": "r-1425-run"}
    paths.run_dir(run["id"]).mkdir(parents=True, exist_ok=True)
    if bound:
        con = db.connect()
        try:
            con.execute("INSERT INTO session_bindings(harness, session_id, run_id, bound_at, bound_by) "
                        "VALUES('herdr', ?, ?, '2026-12-02T00:00:00Z', 'test')", (bound, run["id"]))
            con.commit()
        finally:
            con.close()
    return run


def _layout_file(run: dict) -> Path:
    from office import paths
    return paths.run_dir(run["id"]) / "herdr-tab.json"


def _store_layout(run: dict, **layout) -> None:
    _layout_file(run).write_text(json.dumps({"mode": "split", **layout}))


def _launcher(run: dict) -> Path:
    from office import paths
    return paths.run_dir(run["id"]) / dispatch.LAUNCHER_RECORD


def _split_target(state: Path) -> str:
    split = _calls(state, "pane", "split")[-1]
    return split[split.index("--pane") + 1]


def test_watcher_env_splits_beside_bound_root_and_keeps_launcher_record(env, monkeypatch, capsys):
    state = _fake(env, monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    run = _run(env)
    _store_layout(run, anchor=WATCHER, panes=["wSD:p77"])
    existing = {"backend": "herdr", "herdr_pane": ROOT, "herdr_workspace": "wY4", "herdr_socket": "/tmp/custom.sock"}
    _launcher(run).write_text(json.dumps(existing))
    assert dispatch.pane_backend(run) == "herdr"
    assert dispatch._record_orchestrator(run, "herdr") == existing
    pane = dispatch._herdr_pane(run, env.repo)
    assert _split_target(state) == ROOT
    assert pane.startswith("wY4:")
    err = capsys.readouterr().err
    assert f"office: HERDR_PANE_ID {WATCHER} is not run r-1425-r's bound root {ROOT}; placing beside {ROOT}\n" in err
    assert json.loads(_launcher(run).read_text()) == existing
    layout = json.loads(_layout_file(run).read_text())
    assert layout["anchor"] == ROOT
    assert layout["panes"] == [pane]
    assert layout["foreign_panes"] == ["wSD:p77"]


def test_watcher_env_without_launcher_record_does_not_record_itself(env, monkeypatch):
    _fake(env, monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    run = _run(env)
    rec = dispatch._record_orchestrator(run, "herdr")
    assert rec["herdr_pane"] == ROOT and rec["herdr_workspace"] == "wY4"
    assert not _launcher(run).exists()


def test_bound_root_itself_is_recorded_normally(env, monkeypatch):
    _fake(env, monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", ROOT)
    run = _run(env)
    assert dispatch._record_orchestrator(run, "herdr")["herdr_pane"] == ROOT
    assert json.loads(_launcher(run).read_text())["herdr_pane"] == ROOT


def test_detached_job_without_pane_env_reanchors_to_bound_root(env, monkeypatch, capsys):
    state = _fake(env, monkeypatch)
    run = _run(env)
    _store_layout(run, anchor=WATCHER, panes=["wSD:p77", "wSD:p78"])
    pane = dispatch._herdr_pane(run, env.repo)
    assert _split_target(state) == ROOT
    layout = json.loads(_layout_file(run).read_text())
    assert layout["anchor"] == ROOT
    assert layout["panes"] == [pane]
    assert layout["foreign_panes"] == ["wSD:p77", "wSD:p78"]
    assert "is not run" not in capsys.readouterr().err
    assert not any(c[2] in ("wSD:p77", "wSD:p78") for c in _calls(state, "pane", "split"))


def test_stored_anchor_in_bound_workspace_is_kept_without_warning(env, monkeypatch, capsys):
    state = _fake(env, monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", ROOT)
    run = _run(env)
    _store_layout(run, anchor="wY4:p9", panes=["wY4:p20"])
    monkeypatch.setattr(dispatch, "_busy_panes", lambda _run: {"wY4:p20"})
    dispatch._herdr_pane(run, env.repo)
    layout = json.loads(_layout_file(run).read_text())
    assert layout["anchor"] == "wY4:p9"
    assert "foreign_panes" not in layout
    assert layout["panes"][0] == "wY4:p20"
    assert _split_target(state) == "wY4:p20"
    assert "is not run" not in capsys.readouterr().err


def test_run_without_binding_keeps_ambient_placement(env, monkeypatch, capsys):
    state = _fake(env, monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    run = _run(env, bound=None)
    assert dispatch._bound_root_pane(run) is None
    _store_layout(run, anchor="wOLD:p1", panes=["wOLD:p2"])
    dispatch._herdr_pane(run, env.repo)
    layout = json.loads(_layout_file(run).read_text())
    assert layout["anchor"] == "wOLD:p1" and "foreign_panes" not in layout
    assert "is not run" not in capsys.readouterr().err
    assert dispatch._herdr_anchor(run) == WATCHER
    assert dispatch.pane_backend(run) == "herdr"
    assert json.loads(_launcher(run).read_text())["herdr_pane"] == WATCHER
    assert not _calls(state, "pane", "split")


def test_office_herdr_anchor_still_wins(env, monkeypatch, capsys):
    state = _fake(env, monkeypatch)
    monkeypatch.setenv("OFFICE_HERDR_ANCHOR", "wZ9:p3")
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    run = _run(env)
    assert dispatch._herdr_anchor(run) == "wZ9:p3"
    dispatch._herdr_pane(run, env.repo)
    assert _split_target(state) == "wZ9:p3"
    assert json.loads(_layout_file(run).read_text())["anchor"] == "wZ9:p3"
    assert "is not run" not in capsys.readouterr().err


def test_gone_bound_root_falls_back_to_todays_logic(env, monkeypatch, capsys):
    state = _fake(env, monkeypatch, closed=[ROOT])
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "wSD")
    run = _run(env)
    assert dispatch._herdr_anchor(run) == WATCHER
    assert dispatch._orchestrator_pane(run) == WATCHER
    dispatch._herdr_pane(run, env.repo)
    assert _split_target(state) == WATCHER
    assert "is not run" not in capsys.readouterr().err
    dispatch._herdr_own_tab_pane(run, env.repo, _layout_file(run), None)
    create = _calls(state, "tab", "create")[-1]
    assert create[create.index("--workspace") + 1] == "wSD"


def test_close_herdr_tab_closes_foreign_panes(env, monkeypatch):
    state = _fake(env, monkeypatch)
    run = _run(env)
    _store_layout(run, anchor=ROOT, panes=["wY4:p101"], foreign_panes=["wSD:p77"])
    dispatch.close_herdr_tab(run)
    closed = [c[2] for c in _calls(state, "pane", "close")]
    assert sorted(closed) == ["wSD:p77", "wY4:p101"]


def test_abandoned_foreign_pane_leaves_the_layout(env, monkeypatch):
    state = _fake(env, monkeypatch)
    run = _run(env)
    _store_layout(run, anchor=ROOT, panes=["wY4:p101"], foreign_panes=["wSD:p77"])
    data = json.loads(state.read_text())
    data["closed"] = ["wSD:p77"]
    state.write_text(json.dumps(data))
    assert dispatch._close_abandoned_pane(run, {"id": "Dx"}, "wSD:p77")
    layout = json.loads(_layout_file(run).read_text())
    assert layout["foreign_panes"] == []
    assert layout["panes"] == ["wY4:p101"]


def test_database_error_never_raises_into_a_launch(env, monkeypatch):
    _fake(env, monkeypatch)
    run = _run(env)
    monkeypatch.setattr(dispatch.db, "connect", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert dispatch._bound_root_pane(run) is None
    assert dispatch._bound_root_pane(None) is None


def test_own_tab_workspace_and_orchestrator_pane_come_from_bound_root(env, monkeypatch):
    from office import paths
    state = _fake(env, monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "wSD")
    run = _run(env)
    assert dispatch._orchestrator_pane(run) == ROOT
    dispatch._pane_ledger(run, {"id": "Dx", "pane_id": "wY4:p101", "role": "executor"}, "wY4:p101")
    ledger_row = json.loads((paths.run_dir(run["id"]) / "panes.jsonl").read_text().splitlines()[-1])
    assert ledger_row["orchestrator_pane_id"] == ROOT
    dispatch._herdr_own_tab_pane(run, env.repo, _layout_file(run), None)
    create = _calls(state, "tab", "create")[-1]
    assert create[create.index("--workspace") + 1] == "wY4"
    monkeypatch.setenv("OFFICE_HERDR_ANCHOR", "wZ9:p3")
    dispatch._herdr_own_tab_pane(run, env.repo, _layout_file(run), None)
    override = _calls(state, "tab", "create")[-1]
    assert override[override.index("--workspace") + 1] == "wZ9"


def test_gone_stored_anchor_in_bound_workspace_is_replaced_and_live_panes_kept(env, monkeypatch):
    state = _fake(env, monkeypatch, closed=["wY4:p9"])
    run = _run(env)
    _store_layout(run, anchor="wY4:p9", panes=["wY4:p20"])
    monkeypatch.setattr(dispatch, "_busy_panes", lambda _run: {"wY4:p20"})
    dispatch._herdr_pane(run, env.repo)
    layout = json.loads(_layout_file(run).read_text())
    assert layout["anchor"] == ROOT
    assert layout["panes"][0] == "wY4:p20" and "foreign_panes" not in layout
    assert _split_target(state) == "wY4:p20"


def test_bound_root_pane_ignores_non_herdr_and_closed_bindings(env, monkeypatch):
    from office import db
    _fake(env, monkeypatch)
    run = _run(env, bound=None)
    con = db.connect()
    try:
        con.execute("INSERT INTO session_bindings(harness, session_id, run_id, bound_at, bound_by) "
                    "VALUES('claude', 'sess-1', ?, '2026-12-02T00:00:00Z', 'test')", (run["id"],))
        con.execute("INSERT INTO session_bindings(harness, session_id, run_id, bound_at, ended_at, bound_by) "
                    "VALUES('herdr', 'wOLD:p9', ?, '2026-12-02T00:00:00Z', '2026-12-02T01:00:00Z', 'test')", (run["id"],))
        con.commit()
    finally:
        con.close()
    assert dispatch._bound_root_pane(run) is None
    con = db.connect()
    try:
        con.execute("INSERT INTO session_bindings(harness, session_id, run_id, bound_at, bound_by) "
                    "VALUES('herdr', ?, ?, '2026-12-02T02:00:00Z', 'test')", (ROOT, run["id"]))
        con.commit()
    finally:
        con.close()
    assert dispatch._bound_root_pane(run) == ROOT


def test_agent_process_suppresses_bound_root_mismatch_warning(env, monkeypatch, capsys):
    _fake(env, monkeypatch)
    run = _run(env)
    monkeypatch.setenv("HERDR_PANE_ID", WATCHER)
    monkeypatch.setenv("OFFICE_DISPATCH_ID", "D1")
    monkeypatch.setenv("OFFICE_RUN_ID", run["id"])
    assert dispatch._herdr_anchor(run) == ROOT
    assert "is not run" not in capsys.readouterr().err


def test_mixed_panes_keep_bound_workspace_and_append_foreign_panes(env, monkeypatch):
    state = _fake(env, monkeypatch)
    run = _run(env)
    _store_layout(run, anchor=WATCHER, panes=["wY4:p20", "wSD:p77"], foreign_panes=["wSD:p70"])
    monkeypatch.setattr(dispatch, "_busy_panes", lambda _run: {"wY4:p20"})
    dispatch._herdr_pane(run, env.repo)
    layout = json.loads(_layout_file(run).read_text())
    assert layout["anchor"] == ROOT
    assert layout["panes"][0] == "wY4:p20"
    assert layout["foreign_panes"] == ["wSD:p70", "wSD:p77"]
    assert _split_target(state) == "wY4:p20"


def test_own_tab_fallback_carries_foreign_panes_and_closes_them(env, monkeypatch):
    state = _fake(env, monkeypatch, closed=[ROOT])
    run = _run(env)
    _store_layout(run, anchor=ROOT, panes=[], foreign_panes=["wSD:p77"])
    pane = dispatch._herdr_pane(run, env.repo)
    assert pane == "wY4:p900"
    layout = json.loads(_layout_file(run).read_text())
    assert layout["mode"] == "tab"
    assert layout["foreign_panes"] == ["wSD:p77"]
    dispatch.close_herdr_tab(run)
    assert [c[2] for c in _calls(state, "pane", "close")] == ["wSD:p77"]
    assert [c[2] for c in _calls(state, "tab", "close")] == ["wY4:t9"]
