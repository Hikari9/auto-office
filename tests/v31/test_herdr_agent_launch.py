"""Herdr dispatch starts the real agent: `herdr agent start` + `agent prompt`, never `sh launch.sh`."""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from conftest import approved_run
from host_tools import write_launcher  # noqa: E402

FAKE_HERDR = r'''#!{python}
import json, os, shlex, sys
state = os.environ["FAKE_HERDR_STATE"]
data = json.load(open(state)) if os.path.exists(state) else {{"calls": [], "n": 0, "get": []}}
args = sys.argv[1:]
data["calls"].append(args)
result = {{}}
code = 0
if args[:2] == ["pane", "split"]:
    data["n"] += 1
    result = {{"pane": {{"pane_id": "w1:p%d" % (100 + data["n"]), "tab_id": "w1:t1"}}}}
elif args[:2] == ["pane", "run"] and " && touch " in args[3]:
    # The shell runs Office's setup line, except the first FAKE_HERDR_SHELL_DROP
    # sent before it was ready (a fresh pane); "deaf" never runs it.
    data["shell_runs"] = data.get("shell_runs", 0) + 1
    drop = os.environ.get("FAKE_HERDR_SHELL_DROP", "0")
    if drop != "deaf" and data["shell_runs"] > int(drop):
        open(shlex.split(args[3])[-1], "w").close()
        data.setdefault("pane_lines", []).append("$ " + args[3])
elif args[:2] == ["agent", "start"] and os.environ.get("FAKE_HERDR_TRUST_DIALOG"):
    # Claude on a folder it does not trust yet: herdr registers the agent, sees it
    # blocked and gives up; the dialog preselects "No, exit".
    code = 1
    result = {{"error": {{"code": "agent_not_ready", "message": "agent is blocked during startup"}}}}
    data.setdefault("pane_agents", {{}})[args[args.index("--pane") + 1]] = args[2]
    data.setdefault("pane_kinds", {{}})[args[args.index("--pane") + 1]] = args[args.index("--kind") + 1]
    data["dialog"], data["cursor"] = True, 0
elif args[:2] == ["pane", "read"] and data.get("dialog"):
    rows = ["No, exit", "Yes, I trust this folder"]
    print("Accessing workspace:\n Quick safety check: Is this a project you created or one you trust?\n"
          + "\n".join(("❯ " if i == data["cursor"] else "  ") + r for i, r in enumerate(rows))
          + "\n Enter to confirm · Esc to cancel")
    json.dump(data, open(state, "w"))
    sys.exit(0)
elif args[:2] == ["pane", "send-keys"] and data.get("dialog"):
    key = args[3]
    if key == "down":
        data["cursor"] = 1
    elif key == "up":
        data["cursor"] = 0
    elif key == "Enter":
        data["dialog"] = False
        data["answer"] = ["no", "yes"][data["cursor"]]
elif args[:2] == ["agent", "get"] and data.get("dialog"):
    result = {{"agent": {{"name": args[2], "agent_status": "blocked"}}}}
elif args[:2] == ["agent", "start"] and os.environ.get("FAKE_HERDR_START_FAIL"):
    code = 1
    result = {{"error": {{"code": "invalid_agent_name"}}}}
elif args[:2] == ["agent", "start"] and not os.environ.get("FAKE_HERDR_NO_AGENT"):
    # herdr sees the agent in its pane once it has started.
    data.setdefault("pane_agents", {{}})[args[args.index("--pane") + 1]] = args[2]
    data.setdefault("pane_kinds", {{}})[args[args.index("--pane") + 1]] = args[args.index("--kind") + 1]
elif args[:2] == ["pane", "close"]:
    data.setdefault("closed", []).append(args[2])
elif args[:2] == ["pane", "get"] and args[2] in data.get("closed", []):
    json.dump(data, open(state, "w"))
    print(json.dumps({{"error": {{"code": "pane_not_found"}}}}))
    sys.exit(1)
elif args[:2] == ["pane", "get"]:
    # Real `herdr pane get`: the agent KIND ("claude"), never the Office agent name, and agent_session.value.
    kind = data.get("pane_kinds", {{}}).get(args[2])
    result = {{"pane": {{"pane_id": args[2], "agent": kind}}}}
    if kind and data.get("session"):
        result["pane"]["agent_session"] = {{"agent": kind, "kind": "id", "source": "herdr:" + kind, "value": data["session"]}}
elif args[:2] == ["agent", "list"]:
    # Real `herdr agent list`: one entry per agent with its Office name, kind and pane.
    result = {{"agents": [{{"name": name, "agent": data.get("pane_kinds", {{}}).get(pane), "pane_id": pane}}
                         for pane, name in data.get("pane_agents", {{}}).items()]}}
elif args[:2] == ["pane", "read"] and ("FAKE_HERDR_PANE_READ" in os.environ or "content" in data):
    print(os.environ.get("FAKE_HERDR_PANE_READ", data.get("content", "")))
    json.dump(data, open(state, "w"))
    sys.exit(0)
elif args[:2] == ["agent", "get"]:
    seq = data["get"]
    # An agent the fake started is up (idle) unless the test scripted its statuses.
    status = seq.pop(0) if len(seq) > 1 else (seq[0] if seq else ("idle" if args[2] in data.get("pane_agents", {{}}).values() else "gone"))
    if status == "gone":
        code = 1
    else:
        result = {{"agent": {{"name": args[2], "status": status}}}}
        # Real `herdr agent get <name>`: the same entry `agent list` gives, with its pane, kind and session.
        for pane, name in data.get("pane_agents", {{}}).items():
            kind = data.get("pane_kinds", {{}}).get(pane)
            if name == args[2]:
                result["agent"].update({{"pane_id": pane, "agent": kind}})
                if kind and data.get("session"):
                    result["agent"]["agent_session"] = {{"agent": kind, "kind": "id", "source": "herdr:" + kind,
                                                        "value": data["session"]}}
elif args[:2] == ["pane", "read"]:
    # The pane's screen: what was there before (FAKE_HERDR_PRELUDE), the shell lines
    # Office ran, then what the agent drew at startup (FAKE_HERDR_BANNER).
    print("\n".join([os.environ.get("FAKE_HERDR_PRELUDE", ""), *data.get("pane_lines", []),
                     os.environ.get("FAKE_HERDR_BANNER", "")]))
    json.dump(data, open(state, "w"))
    sys.exit(0)
elif args[:2] == ["agent", "read"] and os.environ.get("FAKE_HERDR_READ_FAIL"):
    json.dump(data, open(state, "w"))
    sys.exit(1)
elif args[:2] == ["agent", "read"]:
    reads = data.setdefault("reads", [])
    print(reads.pop(0) if len(reads) > 1 else (reads[0] if reads else data.get("content", "")))
    json.dump(data, open(state, "w"))
    sys.exit(0)
json.dump(data, open(state, "w"))
print(json.dumps({{"result": result}}))
sys.exit(code)
'''


def real_herdr_json(pane, *, name=None, kind="claude", cwd=None, foreground_cwd=None, session=None):
    """A stand-in for `dispatch._herdr_json` that answers in the shape herdr 0.9.3 really prints.

    `pane get` carries the agent KIND ("claude"), `agent_session.value`, the cwds and pane_id, and no agent name;
    `agent list` / `agent get <name>` entries carry the Office agent name as top-level "name" beside their "pane_id".
    A pane with no `kind` is a plain shell. Every other command answers nothing."""
    info = {"pane_id": pane, "agent_status": "idle" if kind else None, "focused": False, "tab_id": "w1:t1"}
    if cwd or foreground_cwd:
        info["cwd"], info["foreground_cwd"] = cwd or foreground_cwd, foreground_cwd or cwd
    entry = {"pane_id": pane, "agent_status": "idle"}
    if kind:
        info["agent"] = entry["agent"] = kind
        if session:
            info["agent_session"] = entry["agent_session"] = {"agent": kind, "kind": "id", "source": f"herdr:{kind}",
                                                                "value": session}
        if name:
            entry["name"] = name

    def answer(args):
        if args[:3] == ["pane", "get", pane]:
            return {"pane": dict(info)}
        if args[:2] == ["agent", "list"]:
            return {"agents": [dict(entry)] if kind else []}
        if args[:2] == ["agent", "get"] and kind and name and args[2] in (name, pane):
            return {"agent": dict(entry)}
        return {}
    return answer


BUSY = "Working (1s \u2022 esc to interrupt)"
EMPTY = "> composer empty"
# Two pane reads precede the prompt: the agent-UI wait and the ctx baseline.
PRE = [EMPTY, EMPTY]


def _idle_before_busy(reads) -> list:
    """A busy footer already on the pre-prompt screen proves nothing landed. A script that is just
    BUSY, or startup screens then BUSY, is the screen after the prompt: the agent's idle composer
    (PRE, the agent-UI wait and the ctx baseline) comes first."""
    from office import dispatch
    reads = list(reads)
    if reads and reads[-1] == BUSY and all(dispatch._startup_screen(r) for r in reads[:-1]):
        return [*reads[:-1], *PRE, BUSY]
    return reads


def _fake(env, monkeypatch, gets=(), reads=(), *, launch=True) -> Path:
    herdr = env.bin / "herdr"
    write_launcher(herdr, FAKE_HERDR.format(python=sys.executable))
    state = env.tmp / "herdr-state.json"
    reads = _idle_before_busy(reads) if launch else list(reads)
    state.write_text(json.dumps({"calls": [], "n": 0, "get": list(gets), "reads": reads}))
    monkeypatch.setenv("FAKE_HERDR_STATE", str(state))
    # No real waiting: the fake answers at once, so session capture and the pause before Enter only cost time.
    monkeypatch.setenv("OFFICE_HERDR_SESSION_WAIT", "0")
    monkeypatch.setenv("OFFICE_HERDR_KEY_DELAY", "0")
    return state


def _calls(state: Path) -> list:
    return json.loads(state.read_text())["calls"]


def _live_dispatch(env, monkeypatch):
    approved_run(env)
    code, out = env.office("dispatch", "T1", env={"OFFICE_WORKER_LAUNCHER": "external"})
    assert code == 0, out
    from office import state
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        d = state.get_dispatch(con, con.execute("SELECT id FROM dispatches WHERE task_id='T1'").fetchone()[0])
    finally:
        con.close()
    return run, d


@pytest.mark.approved
def test_herdr_path_starts_the_agent_and_prompts_it(env, monkeypatch):
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, reads=[BUSY], adapter="claude",
                                                    model="fake-model", effort="high")
    assert res["launcher"] == "herdr" and res["agent"] == f"office-{d['id'].lower()}"
    assert res["prompt_landed"] is True
    calls = _calls(state_file)
    start = next(c for c in calls if c[:2] == ["agent", "start"])
    assert start[start.index("--kind") + 1] == "claude"
    assert start[start.index("--pane") + 1] == res["pane"]
    agent_args = start[start.index("--") + 1:]
    assert agent_args[agent_args.index("--model") + 1] == "fake-model"
    assert agent_args[agent_args.index("--effort") + 1] == "high"
    prompt = next(c for c in calls if c[:2] == ["agent", "prompt"])
    assert prompt[2] == res["agent"] and str(ddir / "brief.md") in prompt[3]
    assert calls.index(start) < calls.index(prompt)
    assert not any("launch.sh" in " ".join(c) or c[-1].startswith("sh ") for c in calls)
    assert not (ddir / "launch.sh").exists()
    spec = json.loads((ddir / "launch.json").read_text())
    assert spec["herdr_agent"] == res["agent"]


def test_model_and_effort_in_interactive_argv_for_each_harness():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from office import adapters
    seeds = adapters.load_all()
    for harness in ("claude", "codex", "agy"):
        got = adapters.interactive_argv(seeds[harness], "worker", model="m-x", effort="medium", cwd=Path("/w"))
        assert got, harness
        args, kind = got
        assert kind == harness
        joined = " ".join(args)
        if harness == "agy":
            # Native Gemini takes the combined slug (gemini-3.8-flash-medium); no --effort.
            assert "m-x" in args and "--effort" not in args, args
        else:
            assert "m-x" in args and "medium" in joined, (harness, args)
        assert args[0] != harness  # the executable comes from --kind, not the args


def _spec(tmp: Path, output: Path | None = None) -> dict:
    return {"herdr_agent": "office-D", "output": str(output) if output else None}


@pytest.mark.approved
def test_single_done_sample_does_not_end_but_repeated_done_does(env, monkeypatch):
    state_file = _fake(env, monkeypatch, gets=["done", "working", "done", "done", "done"])
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    code, cls = dispatch.watch_herdr_agent(d["id"], _spec(env.tmp), poll=0)
    assert (code, cls) == (0, "success")
    gets = [c for c in _calls(state_file) if c[:2] == ["agent", "get"]]
    assert len(gets) == 5  # the lone first `done` was not trusted


@pytest.mark.approved
def test_repeated_idle_ends_and_process_exit_ends(env, monkeypatch):
    _fake(env, monkeypatch, gets=["idle", "idle", "idle"])
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp), poll=0) == (0, "success")
    _fake(env, monkeypatch, gets=["working", "gone"])
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp), poll=0) == (None, "nonzero")


@pytest.mark.approved
def test_output_file_or_submit_ends_the_dispatch(env, monkeypatch):
    state_file = _fake(env, monkeypatch, gets=["working"])
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    out = env.tmp / "reply.txt"
    out.write_text("VERDICT: PASS")
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp, out), poll=0) == (0, "success")
    # Complete means written and stable across two polls (one sample each), no done/idle needed.
    # At least two: under heavy load a fake-herdr call can time out, which is an
    # unknown sample and correctly costs one more poll.
    assert len([c for c in _calls(state_file) if c[:2] == ["agent", "get"]]) >= 2
    monkeypatch.setattr(dispatch, "_submitted", lambda con, disp: True)
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp), poll=0) == (0, "success")


@pytest.mark.approved
def test_no_interactive_profile_stays_headless(env, monkeypatch):
    state_file = _fake(env, monkeypatch)
    run, d = _live_dispatch(env, monkeypatch)
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    from office import dispatch, paths
    monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {}))
    d = {**d, "adapter_id": "gemini", "model": "fake-model", "effort": "high"}
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    res = dispatch.launch(run, d, "worker", ddir, cwd=env.repo)
    assert res["launcher"] == "process"
    assert not any(c[:1] == ["agent"] for c in _calls(state_file))


@pytest.mark.approved
def test_reviewer_dispatch_launches_in_herdr_able_to_write_its_reply(env, monkeypatch):
    state_file = _fake(env, monkeypatch, reads=[BUSY])
    run, d = _live_dispatch(env, monkeypatch)
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:pQ")
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    from office import dispatch, paths, read_scope, review_submit
    monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {}))
    # The shell-granting deny list below is the sandboxed one; a host without Claude's sandbox (Windows, or Linux
    # without bwrap) keeps the submit-only shell (#1186), which test_issue_1186_reviewer_shell.py covers.
    monkeypatch.setattr(read_scope, "claude_sandbox_available", lambda: True)
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "brief.md").write_text("You are a code reviewer\n")
    # The fake pane never shows the prompt land; without this each launch sleeps out the landing deadline (#1302).
    monkeypatch.setattr(dispatch, "_prompt_landed", lambda *a, **kw: "landed")
    out = ddir / "reply.txt"
    for adapter_id, kind in (("claude", "claude"), ("codex", "codex")):
        rd = {**d, "adapter_id": adapter_id, "model": "fake-model", "effort": "high"}
        res = dispatch.launch(run, rd, "reviewer", ddir, cwd=env.repo, output=out, include_dirs=[env.tmp])
        assert res["launcher"] == "herdr", res
        calls = _calls(state_file)
        start = [c for c in calls if c[:2] == ["agent", "start"]][-1]
        assert start[start.index("--kind") + 1] == kind
        args = start[start.index("--") + 1:]
        assert "fake-model" in args and "high" in " ".join(args)
        # R12: a reviewer may write its reply file, and gets that file's directory. Claude gets it through --settings
        # permissions.additionalDirectories, never --add-dir, whose dialog blocks the launch (#1516).
        granted = (json.loads(args[args.index("--settings") + 1])["permissions"]["additionalDirectories"]
                   if kind == "claude" else args)
        assert str(out.parent) in granted, args
        if kind == "claude":
            # #1187: safe read commands such as ls are allowed, so the deny list starts at the mutating ones.
            denied = args[args.index("--disallowedTools") + 1]
            assert denied.startswith("Edit,NotebookEdit,Bash(rm),Bash(rm *),") and "Bash(ls)" not in denied
            # Writes are allowed to the dispatch dir alone; dontAsk denies the rest.
            # #1187: the exact submit comes first; the safe test runners follow (tests/v31/test_issue_1186_reviewer_shell.py).
            runners = ("pytest", "python -m pytest", "python3 -m pytest", ".venv/bin/python -m pytest", ".venv/bin/pytest",
                       "pnpm test", "npm test", "node --test")
            assert args[args.index("--allowedTools") + 1] == ",".join([
                "Read", "Grep", "Glob", f"Edit(/{read_scope.claude_path(out.parent)}/**)",
                f"Bash({review_submit.submit_command(out)})",  # shell-quoted: a Windows path has backslashes
                *(f"Bash({r}{tail})" for r in runners for tail in ("", " *"))])
            assert args[args.index("--permission-mode") + 1] == "dontAsk"
            assert str(env.tmp) in granted and "--add-dir" not in args
        else:
            assert args[args.index("--sandbox") + 1] == "workspace-write"
        prompt = [c for c in calls if c[:2] == ["agent", "prompt"]][-1]
        assert str(out) in prompt[3] and "office submit" not in prompt[3]
        assert not any(c[-1].startswith("sh ") for c in calls)
    env_text = (ddir / "agent.env").read_text(encoding="utf-8")
    assert "OFFICE_ROLE=reviewer" in env_text and "OFFICE_DISPATCH_ID" not in env_text


def test_reviewer_pane_text_is_never_taken_as_the_reply(env, monkeypatch):
    # R13: the pane shows a verdict but no file was written; nothing is scraped.
    state_file = _fake(env, monkeypatch, gets=["done", "done", "done"])
    data = json.loads(state_file.read_text())
    data["content"] = "VERDICT: PASS"
    state_file.write_text(json.dumps(data))
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    out = env.tmp / "reply.txt"
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp, out), poll=0) == (0, "success")
    assert not out.exists()


def test_agent_names_are_valid_for_herdr():
    import re
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from office import dispatch
    for did in ("Dbd54d9db", "D880825EE", "DXYZ_" + "A" * 40):
        name = dispatch.herdr_agent_name(did)
        assert re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name), name


def launch_in_herdr(env, monkeypatch, *, gets=(), reads=(), adapter="agy", model="gemini-3.8-flash-medium",
                    effort="medium", role="worker", brief="ROLE executor\n", output=False, owned_cwd=False,
                    settings=None, real_watcher=False, **launch_kwargs):
    """Launch the approved run's T1 dispatch through the herdr launcher against the fake herdr.

    `reads` may be a function of the brief path for panes whose content names it.
    `owned_cwd` runs the agent in the dispatch directory (an Office-owned folder) instead of the repo.
    `real_watcher` leaves the detached watcher process real instead of stubbing it.
    Returns state_file, run, d (the dispatch with its route), ddir and the launch result.
    """
    state_file = _fake(env, monkeypatch, gets=gets, reads=() if callable(reads) else reads)
    run, d = _live_dispatch(env, monkeypatch)
    for key, value in {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:pQ", "OFFICE_LAUNCHER": "herdr",
                       "OFFICE_HERDR_LAND_TIMEOUT": "0", "OFFICE_HERDR_KEY_DELAY": "0", **(settings or {})}.items():
        monkeypatch.setenv(key, value)
    from office import db, dispatch, paths
    d = {**d, "adapter_id": adapter, "model": model, "effort": effort, "harness": adapter}
    if real_watcher:  # the watcher is a separate process: it reads the route from the database
        con = env.con()
        try:
            with db.transaction(con):
                con.execute("UPDATE dispatches SET adapter_id=?, model=?, effort=? WHERE id=?", (adapter, model, effort, d["id"]))
        finally:
            con.close()
    else:
        monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {}))
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "brief.md").write_text(brief, encoding="utf-8")
    if callable(reads):
        data = json.loads(state_file.read_text())
        data["reads"] = reads(ddir / "brief.md")
        state_file.write_text(json.dumps(data))
    res = dispatch.launch(run, d, role, ddir, cwd=ddir if owned_cwd else env.repo, output=ddir / "reply.txt" if output else None,
                          **launch_kwargs)
    return state_file, run, d, ddir, res


def spec_pane(ddir):
    return json.loads((ddir / "launch.json").read_text())["failed_herdr_pane"]


def _launch_events(env, run):
    con = env.con()
    try:
        return [r[0] for r in con.execute("SELECT summary FROM events WHERE run_id=? AND kind='launch'", (run["id"],))]
    finally:
        con.close()


@pytest.mark.approved
def test_unlanded_prompt_is_retried_by_typing_it(env, monkeypatch):
    state_file, run, d, _, res = launch_in_herdr(env, monkeypatch, reads=[*PRE, EMPTY, EMPTY, BUSY])
    assert res["launcher"] == "herdr" and res["prompt_landed"] is True
    calls = _calls(state_file)
    assert any(c[:2] == ["pane", "send-text"] and "brief.md" in c[3] for c in calls)
    assert any(c[:2] == ["pane", "send-keys"] and c[-1] == "Enter" for c in calls)
    assert _launch_events(env, run) == []


@pytest.mark.approved
def test_unconfirmed_prompt_on_a_working_agent_is_not_relaunched_or_reported(env, monkeypatch):
    # #583 (#1058): the pointer left the composer and herdr says working, so the agent most likely took the
    # brief. The landing stays unconfirmed (not relaunched) and no did-not-land advice would deliver it twice.
    # An idle agent with an empty composer is still reported (tests/v31/test_herdr_landing.py).
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, gets=["working"], reads=["> composer empty"])
    assert res["launcher"] == "herdr" and res["prompt_landed"] is False
    assert _launch_events(env, run) == []
    assert json.loads((ddir / "launch.json").read_text()).get("landing_unconfirmed_working") is True


@pytest.mark.approved
def test_failed_agent_start_is_disclosed_before_headless_fallback(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_START_FAIL", "1")
    state_file, run, d, _, res = launch_in_herdr(env, monkeypatch, reads=[BUSY])
    assert res["launcher"] == "process-fallback"
    con = env.con()
    try:
        assert con.execute("SELECT launcher FROM dispatches WHERE id=?", (d["id"],)).fetchone()[0] == "process-fallback"
    finally:
        con.close()
    events = _launch_events(env, run)
    assert len(events) == 1 and "herdr agent start failed" in events[0] and "invalid_agent_name" in events[0]
    assert "orchestrator recovery" in events[0] and "instead of abandoning the run" in events[0]


@pytest.mark.approved
def test_failed_start_snapshots_and_names_a_codex_hook_trust_screen(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_START_FAIL", "1")
    monkeypatch.setenv("FAKE_HERDR_PANE_READ", "Hooks need review\n1 hook is new or changed\n2. Trust all and continue")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch)
    assert res["launcher"] == "process-fallback"
    events = _launch_events(env, run)
    assert len(events) == 1
    assert "Codex 'Hooks need review'" in events[0]
    assert "do not auto-approve trust" in events[0]
    # The abandoned pane is closed once its screen is saved; recovery reads the snapshot (D2).
    assert ["pane", "close", spec_pane(ddir)] in _calls(state_file)
    assert "abandoned pane is closed" in events[0] and str(ddir / "pane-tail.txt") in events[0]
    assert "Hooks need review" in (ddir / "pane-tail.txt").read_text()
    spec = json.loads((ddir / "launch.json").read_text())
    assert spec["failed_herdr_screen"] == "Codex 'Hooks need review'"
    assert spec["failed_herdr_pane"] in " ".join(events)
    from office import dispatch
    assert spec["failed_herdr_pane"] in dispatch._busy_panes(run)


def test_busy_pane_never_settles_as_done(env, monkeypatch):
    state_file = _fake(env, monkeypatch, gets=["idle", "idle", "idle", "idle", "gone"])
    data = json.loads(state_file.read_text())
    data["content"] = "Running command...\nesc to cancel    Gemini 3.8 Flash"
    state_file.write_text(json.dumps(data))
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    # agy reads idle mid-turn; the busy footer keeps it live until the agent is gone.
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp), poll=0) == (None, "nonzero")


@pytest.mark.approved
def test_external_dispatch_writes_agent_env_for_a_manual_launch(env, monkeypatch):
    _fake(env, monkeypatch)
    run, d = _live_dispatch(env, monkeypatch)
    from office import paths
    env_text = (paths.run_dir(run["id"]) / "dispatches" / d["id"] / "agent.env").read_text()
    assert f"OFFICE_DISPATCH_ID={d['id']}" in env_text and "OFFICE_ROLE=executor" in env_text


@pytest.mark.approved
def test_stable_output_does_not_settle_while_the_pane_is_busy(env, monkeypatch):
    state_file = _fake(env, monkeypatch, gets=["working", "working", "working", "gone"], reads=[BUSY],
                       launch=False)
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    out = env.tmp / "reply.txt"
    out.write_text("VERDICT: PASS (draft)")
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp, out), poll=0) == (0, "success")
    # It waited through every busy sample and ended only once the agent was gone.
    assert len([c for c in _calls(state_file) if c[:2] == ["agent", "get"]]) == 4


def test_hung_prompt_call_does_not_escape_the_launch(env, monkeypatch):
    import subprocess as sp
    from office import dispatch
    real = sp.run

    def run(args, *a, **k):
        if list(args[:3]) == ["herdr", "agent", "prompt"]:
            raise sp.TimeoutExpired(args, 30)
        return real(args, *a, **k)

    monkeypatch.setattr(dispatch.subprocess, "run", run)
    state_file, run_, d, _, res = launch_in_herdr(env, monkeypatch, reads=[*PRE, EMPTY, EMPTY, BUSY])
    assert res["launcher"] == "herdr" and res["prompt_landed"] is True and res["watcher_pid"]


@pytest.mark.approved
def test_unreadable_pane_never_settles_stable_output_or_idle(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_READ_FAIL", "1")
    state_file = _fake(env, monkeypatch, gets=["idle", "idle", "idle", "idle", "gone"])
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    out = env.tmp / "reply.txt"
    out.write_text("VERDICT: PASS (draft)")
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp, out), poll=0) == (0, "success")
    # Unknown busy state held it open until the agent was gone.
    assert len([c for c in _calls(state_file) if c[:2] == ["agent", "get"]]) == 5


def test_pane_still_holding_a_finished_agent_is_not_reused(env, monkeypatch):
    state_file = _fake(env, monkeypatch)
    data = json.loads(state_file.read_text())
    data["pane_agents"], data["pane_kinds"] = {"w1:p50": "office-dold"}, {"w1:p50": "codex"}  # ended dispatch, session still in the pane
    state_file.write_text(json.dumps(data))
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    tab_file = env.tmp / "herdr-tab.json"
    pane = dispatch._herdr_split_pane(run, env.repo, tab_file, {"mode": "split", "anchor": "w1:pQ", "panes": ["w1:p50"]},
                                      "w1:pQ")
    assert pane != "w1:p50" and pane.startswith("w1:p1")
    assert any(c[:2] == ["pane", "split"] for c in _calls(state_file))
    # A plain shell pane is still reused.
    data = json.loads(state_file.read_text()); data["pane_agents"], data["pane_kinds"] = {}, {}; state_file.write_text(json.dumps(data))
    assert dispatch._herdr_split_pane(run, env.repo, tab_file, {"mode": "split", "anchor": "w1:pQ",
                                                                "panes": ["w1:p50"]}, "w1:pQ") == "w1:p50"


@pytest.mark.approved
def test_persistently_unreadable_pane_is_reported_once(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_READ_FAIL", "1")
    monkeypatch.setenv("OFFICE_HERDR_UNKNOWN_LIMIT", "2")
    _fake(env, monkeypatch, gets=["idle", "idle", "idle", "idle", "gone"])
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp), poll=0) == (None, "nonzero")
    events = _launch_events(env, run)
    assert len(events) == 1 and "unreadable for 2 polls" in events[0]


@pytest.mark.approved
def test_unreadable_pane_past_the_limit_accepts_stable_output(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_READ_FAIL", "1")
    monkeypatch.setenv("OFFICE_HERDR_UNKNOWN_LIMIT", "3")
    state_file = _fake(env, monkeypatch, gets=["idle"])  # never gone
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    out = env.tmp / "reply.txt"
    out.write_text("VERDICT: PASS")
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp, out), poll=0) == (0, "success")
    # The limit is reached on poll 3, which accepts the stable file.
    assert len([c for c in _calls(state_file) if c[:2] == ["agent", "get"]]) == 3
    assert any("unreadable for 3 polls" in e for e in _launch_events(env, run))


@pytest.mark.approved
def test_recovered_busy_pane_is_not_settled_by_the_blind_limit(env, monkeypatch):
    monkeypatch.setenv("OFFICE_HERDR_UNKNOWN_LIMIT", "3")
    # Two unreadable samples, then the pane reads busy (resetting the count), then the agent exits.
    state_file = _fake(env, monkeypatch, gets=["working", "working", "working", "gone"], reads=[BUSY],
                       launch=False)
    run, d = _live_dispatch(env, monkeypatch)
    from office import dispatch
    samples = iter([{"status": "unknown", "content_hash": None, "busy": None}] * 2)
    real = dispatch._herdr_agent_sample
    monkeypatch.setattr(dispatch, "_herdr_agent_sample", lambda name: next(samples, None) or real(name))
    out = env.tmp / "reply.txt"
    out.write_text("VERDICT: PASS (draft)")
    assert dispatch.watch_herdr_agent(d["id"], _spec(env.tmp, out), poll=0) == (0, "success")
    # It did not settle on the recovered busy samples; it ended only when the agent was gone.
    assert len([c for c in _calls(state_file) if c[:2] == ["agent", "get"]]) == 4


@pytest.mark.approved
def test_typed_pointer_left_in_the_composer_gets_a_second_enter(env, monkeypatch):
    state_file, run, d, _, res = launch_in_herdr(env, monkeypatch, reads=[*PRE, EMPTY, EMPTY, EMPTY,
                                                                     "> pointer typed, not sent", BUSY])
    assert res["prompt_landed"] is True
    enters = [c for c in _calls(state_file) if c[:2] == ["pane", "send-keys"] and c[-1] == "Enter"]
    assert len(enters) == 2


# A freshly split pane draws its prompt before the shell reads input, and a
# `pane run` sent then is dropped (5 of 5 on zsh with an instant prompt).

@pytest.mark.approved
def test_setup_line_dropped_by_a_fresh_shell_is_cleared_and_sent_again(env, monkeypatch):
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, reads=[BUSY],
                                                    settings={"FAKE_HERDR_SHELL_DROP": "2", "OFFICE_HERDR_SHELL_RETRY": "0"})
    assert res["launcher"] == "herdr", res
    calls = _calls(state_file)
    runs = [i for i, c in enumerate(calls) if c[:2] == ["pane", "run"] and "agent.env" in c[3]]
    assert len(runs) == 3 and (ddir / "shell-ready").exists()
    # The fake reports no process info, so the terminal cannot be inspected: each
    # resend follows a Ctrl-U that clears what the shell left typed (never a SIGINT).
    assert all(calls[i - 1][:2] == ["pane", "send-keys"] and calls[i - 1][-1] == "ctrl+u" for i in runs[1:])
    start = next(i for i, c in enumerate(calls) if c[:2] == ["agent", "start"])
    assert runs[-1] < start


@pytest.mark.approved
def test_shell_that_never_runs_the_setup_line_falls_back_to_headless(env, monkeypatch):
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, reads=[BUSY],
                                                    settings={"FAKE_HERDR_SHELL_DROP": "deaf", "OFFICE_HERDR_SHELL_RETRY": "0",
                                                              "OFFICE_HERDR_SHELL_TIMEOUT": "0.2"})
    assert res["launcher"] == "process-fallback"
    assert not any(c[:2] == ["agent", "start"] for c in _calls(state_file))
    assert any("never ran Office's setup line" in e for e in _launch_events(env, run))


# A shell under load can take longer than the resend interval to finish its rc
# files. Its terminal queues the first setup line meanwhile, and resending then
# queued copies cut apart by Ctrl-U: zsh read them as one broken line with an
# unclosed quote, which swallowed the agent command `herdr agent start` typed
# (startup timeout) and left the pane at `quote>`, where every later dispatch
# reusing it timed out on its setup line.

def _scripted_shell(monkeypatch, editor_states, runs_when=lambda sent: False):
    """Patch the pane probe and herdr input. `editor_states` yields what the
    probe reports per check (the last value repeats); `runs_when(sent)` decides,
    after each `pane run`, whether the shell ran it (touches the marker)."""
    from office import dispatch
    sent, states = [], list(editor_states)

    def quiet(*args):
        sent.append(list(args))
        if args[:2] == ("pane", "run") and runs_when(sent):
            open(shlex.split(args[3])[-1], "w").close()

    def probe(pane):
        return states.pop(0) if len(states) > 1 else states[0]

    monkeypatch.setattr(dispatch, "_herdr_quiet", quiet)
    monkeypatch.setattr(dispatch, "_shell_at_line_editor", probe)
    monkeypatch.setenv("OFFICE_HERDR_SHELL_RETRY", "0")
    return dispatch, sent


def test_setup_line_queued_by_a_starting_shell_is_not_sent_again(tmp_path, monkeypatch):
    marker = tmp_path / "shell-ready"
    checks = []

    def starting(pane):
        # The rc files are still running; on the third check they finish and the queued line runs.
        checks.append(pane)
        if len(checks) == 3:
            marker.touch()
        return False

    dispatch, sent = _scripted_shell(monkeypatch, [False])
    monkeypatch.setattr(dispatch, "_shell_at_line_editor", starting)
    assert dispatch._shell_run("w1:p1", "cd /w", marker, timeout=5) is True
    assert [c[:2] for c in sent] == [["pane", "run"]]  # one line, no keys that would cut it apart


def test_line_left_open_at_the_line_editor_is_cleared_with_ctrl_c(tmp_path, monkeypatch):
    # The editor holds an unclosed quote: only Ctrl-C leaves it, Ctrl-U does not.
    dispatch, sent = _scripted_shell(monkeypatch, [True],
                                     runs_when=lambda sent: any(c[-1] == "ctrl+c" for c in sent[:-1]))
    assert dispatch._shell_run("w1:p1", "cd /w", tmp_path / "shell-ready", timeout=5) is True
    assert sent[-2:] == [["pane", "send-keys", "w1:p1", "ctrl+c"], ["pane", "run", "w1:p1", sent[-1][3]]]
    assert not any(c[-1] == "ctrl+u" for c in sent)


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="needs a POSIX pty")
def test_line_editor_probe_reads_the_pane_terminal_mode(monkeypatch):
    import termios
    from office import dispatch
    master, slave = os.openpty()
    try:
        info = {"shell_pid": 4242, "foreground_process_group_id": 4242}
        monkeypatch.setattr(dispatch, "_herdr_json", lambda args: {"process_info": info})
        monkeypatch.setattr(dispatch, "_pane_tty", lambda pid: os.ttyname(slave))
        attrs = termios.tcgetattr(slave)

        def lflag(on):
            attrs[3] = attrs[3] | termios.ICANON | termios.ECHO if on else attrs[3] & ~(termios.ICANON | termios.ECHO)
            termios.tcsetattr(slave, termios.TCSANOW, attrs)

        lflag(True)   # cooked: rc files still running (an instant prompt keeps echo on)
        assert dispatch._shell_at_line_editor("w1:p1") is False
        lflag(False)  # raw, no echo: zle/readline reading a line
        assert dispatch._shell_at_line_editor("w1:p1") is True
        info["foreground_process_group_id"] = 4343  # a command owns the terminal
        assert dispatch._shell_at_line_editor("w1:p1") is False
        info.clear()  # herdr gave no process info
        assert dispatch._shell_at_line_editor("w1:p1") is None
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.approved
def test_claude_folder_trust_on_an_office_worktree_is_answered_and_the_agent_launches(env, monkeypatch):
    # Run 330605a8: every Claude dispatch stopped on "Quick safety check ... trust this folder",
    # herdr agent start failed with agent_not_ready, and Office fell back to headless.
    monkeypatch.setenv("FAKE_HERDR_TRUST_DIALOG", "1")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, gets=["idle"], reads=[BUSY], adapter="claude",
                                                    model="fake-model", effort="high", owned_cwd=True)
    assert res["launcher"] == "herdr" and res["prompt_landed"] is True, res
    data = json.loads(state_file.read_text())
    assert data["answer"] == "yes", data  # the trust option, never the preselected "No, exit"
    keys = [c[3] for c in data["calls"] if c[:2] == ["pane", "send-keys"]]
    assert keys == ["down", "Enter"], keys
    assert _launch_events(env, run) == []


@pytest.mark.approved
def test_claude_folder_trust_outside_office_dirs_is_not_answered(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_TRUST_DIALOG", "1")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, gets=["idle"], reads=[BUSY], adapter="claude",
                                                    model="fake-model", effort="high")
    assert res["launcher"] == "process-fallback", res
    assert not any(c[:2] == ["pane", "send-keys"] for c in _calls(state_file))
    events = _launch_events(env, run)
    assert len(events) == 1 and "folder-trust" in events[0], events


def test_trust_selection_never_confirms_a_decline():
    from office import dispatch
    assert dispatch._trust_selected("Yes, I trust this folder")
    assert dispatch._trust_selected("Trust and continue")
    assert not dispatch._trust_selected("No, exit")
    assert not dispatch._trust_selected("Continue without trusting (hooks won't run)")
    assert dispatch._selected_option("  Yes, I trust this folder\n❯ No, exit\n Enter to confirm") == "No, exit"


@pytest.mark.approved
def test_an_abandoned_pane_held_by_another_dispatch_is_kept(env, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_START_FAIL", "1")
    monkeypatch.setenv("FAKE_HERDR_PANE_READ", "some screen")
    from office import dispatch
    monkeypatch.setattr(dispatch, "_reserved_panes", lambda run, ids: {"w1:p101"})
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch)
    assert res["launcher"] == "process-fallback"
    assert not any(c[:2] == ["pane", "close"] for c in _calls(state_file))
    assert "herdr pane read" in _launch_events(env, run)[0]


def test_trust_is_confirmed_only_on_a_settled_frame(monkeypatch):
    # Review F3: a frame read before the redraw must not drive Enter.
    from office import dispatch
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "0.3")
    dialog = "Quick safety check: Is this a project you created or one you trust?\n{}\n Enter to confirm"
    no = dialog.format("❯ No, exit\n  Yes, I trust this folder")
    yes = dialog.format("  No, exit\n❯ Yes, I trust this folder")
    frames2 = iter([no, yes, yes])
    sent2 = []
    assert dispatch._confirm_trust("w1:p1", lambda: next(frames2, yes), lambda *a: sent2.append(a[-1]), None)
    assert sent2 == ["down", "Enter"]
    # A single trust frame followed by a different selection is never confirmed.
    frames3 = iter([yes, no, no, no, no, no, no, no, no, no, no, no, no, no])
    sent3 = []
    dispatch._confirm_trust("w1:p1", lambda: next(frames3, no), lambda *a: sent3.append(a[-1]), None)
    assert "Enter" not in sent3, sent3  # review #448 F8: never, not just first


def test_answer_startup_trust_reads_the_screen_and_flat_status(monkeypatch):
    # Review F4 (scrollback keeps the answered dialog) and F5 (a flat `agent get` result).
    from office import dispatch
    old = "Quick safety check: Is this a project you created or one you trust?\n  No, exit\n❯ Yes, I trust this folder"
    monkeypatch.setattr(dispatch, "_pane_read", lambda pane: old + "\n\n> ")  # scrollback still holds it
    screens = iter(["Quick safety check ... one you trust?\n❯ Yes, I trust this folder",
                    "Quick safety check ... one you trust?\n❯ Yes, I trust this folder"])
    monkeypatch.setattr(dispatch, "_pane_visible", lambda pane: next(screens, "> composer"))
    monkeypatch.setattr(dispatch, "_herdr_quiet", lambda *a: None)
    monkeypatch.setattr(dispatch, "_herdr_json", lambda args: {"name": "x", "status": "idle"})
    assert dispatch._answer_startup_trust("w1:p1", "x", timeout=2)


def test_trust_dialog_detection_ignores_styling_and_accepts_yes_options():
    # Review F7 and F6.
    from office import dispatch
    assert dispatch._trust_dialog("Trust\x1b[1m this folder\x1b[0m?")
    assert dispatch._trust_selected("Yes, continue")
    assert not dispatch._trust_selected("Yes, but don't trust")


@pytest.mark.approved
def test_an_abandoned_pane_is_dropped_from_the_layout(env, monkeypatch):
    # Review F1: a closed pane left in herdr-tab.json is split from later and fails.
    monkeypatch.setenv("FAKE_HERDR_START_FAIL", "1")
    monkeypatch.setenv("FAKE_HERDR_PANE_READ", "some screen")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch)
    from office import paths
    pane = spec_pane(ddir)
    assert ["pane", "close", pane] in _calls(state_file)
    layout = json.loads((paths.run_dir(run["id"]) / "herdr-tab.json").read_text())
    assert pane not in layout["panes"], layout


def test_a_blank_or_failed_frame_never_ends_the_trust_confirmation(monkeypatch):
    # Review #448 F1/F3: a half-redrawn or unreadable frame is read again.
    from office import dispatch
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "1")
    dialog = "Quick safety check: Is this a project you created or one you trust?\n{}\n Enter to confirm"
    no = dialog.format("❯ No, exit\n  Yes, I trust this folder")
    yes = dialog.format("  No, exit\n❯ Yes, I trust this folder")
    frames = iter([no, "", yes, "", yes])
    sent = []
    assert dispatch._confirm_trust("w1:p1", lambda: next(frames, yes), lambda *a: sent.append(a[-1]), None)
    assert sent == ["down", "Enter"], sent


def test_settling_follows_the_key_delay(monkeypatch):
    # Review #448 F7: with OFFICE_HERDR_KEY_DELAY=0 a key that moves nothing costs no wait.
    import time as _t
    from office import dispatch
    monkeypatch.delenv("OFFICE_HERDR_KEY_SETTLE", raising=False)
    monkeypatch.setenv("OFFICE_HERDR_KEY_DELAY", "0")
    frame = "Trust this folder?\n❯ No, exit\n  Yes, I trust this folder"
    start = _t.time()
    dispatch._settled(lambda: frame, "No, exit")
    assert _t.time() - start < 0.5


def test_only_trust_or_plain_proceed_options_are_confirmed_and_osc_is_stripped():
    # Review #448 F4 and F9.
    from office import dispatch
    assert not dispatch._trust_selected("Yes, use this MCP server")
    assert not dispatch._trust_selected("Yes, I accept")
    assert dispatch._trust_selected("Yes, proceed")
    assert dispatch._trust_dialog("\x1b]8;;https://x\x07Trust this folder\x1b]8;;\x07?")


@pytest.mark.approved
def test_closing_an_abandoned_pane_drops_its_reservation(env, monkeypatch):
    # Review #448 F6.
    monkeypatch.setenv("FAKE_HERDR_START_FAIL", "1")
    monkeypatch.setenv("FAKE_HERDR_PANE_READ", "some screen")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch)
    from office import paths
    pane = spec_pane(ddir)
    f = paths.run_dir(run["id"]) / "herdr-reservations.json"
    held = json.loads(f.read_text()) if f.is_file() else {}
    assert pane not in held, held


def test_a_blank_first_frame_does_not_end_confirmation(monkeypatch):
    # R3-11: _answer_startup_trust passes no frame; the first read may be blank or half-drawn.
    from office import dispatch
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "1")
    dialog = "Quick safety check: Is this a project you created or one you trust?\n{}\n Enter to confirm"
    no = dialog.format("❯ No, exit\n  Yes, I trust this folder")
    yes = dialog.format("  No, exit\n❯ Yes, I trust this folder")
    frames = iter(["", "Quick safety check: Is this a project you created or one you trust?", no, yes, yes])
    sent = []
    assert dispatch._confirm_trust("w1:p1", lambda: next(frames, yes), lambda *a: sent.append(a[-1]))
    assert sent == ["down", "Enter"], sent


def test_an_osc_link_before_the_cursor_glyph_is_stripped():
    # R3-14: fails with a CSI-only stripper (the cursor line no longer matches).
    from office import dispatch
    assert dispatch._selected_option("Trust this folder?\n\x1b]8;;u\x07❯ Yes, I trust this folder") == \
        "Yes, I trust this folder"


@pytest.mark.approved
def test_agy_hydrogen_reviewer_launches_in_a_plan_mode_pane_and_falls_back_headless(env, monkeypatch):
    """The route-scoped agy reviewer hosts its plan-mode supervisor in a Herdr pane; no Herdr runs it headless."""
    state_file = _fake(env, monkeypatch, reads=[BUSY])
    run, d = _live_dispatch(env, monkeypatch)
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:pQ")
    monkeypatch.setenv("OFFICE_LAUNCHER", "herdr")
    from office import dispatch, paths
    monkeypatch.setattr(dispatch.frontdoor, "current_argv", lambda: (["true"], {}))
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "brief.md").write_text("You are a code reviewer\n")
    out = ddir / "reply.txt"
    rd = {**d, "adapter_id": "agy", "harness": "agy", "model": "gemini-4-hydrogen-high", "effort": "high"}
    res = dispatch.launch(run, rd, "reviewer", ddir, cwd=env.repo, output=out, include_dirs=[env.tmp])
    assert res["launcher"] == "herdr", res
    calls = _calls(state_file)
    assert not [c for c in calls if c[:2] == ["agent", "start"]]  # no interactive agent session, so no write allowance
    line = [c for c in calls if c[:2] == ["pane", "run"] and "_supervise" in c[-1]][-1][-1]
    assert f"_supervise {d['id']}" in line and "--settings" not in line and "--dangerously-skip-permissions" not in line
    # No Herdr: the headless plan-mode form runs as before.
    monkeypatch.delenv("HERDR_ENV")
    res = dispatch.launch(run, {**rd, "id": d["id"]}, "reviewer", ddir, cwd=env.repo, output=out, include_dirs=[env.tmp])
    assert res["launcher"] == "process", res
