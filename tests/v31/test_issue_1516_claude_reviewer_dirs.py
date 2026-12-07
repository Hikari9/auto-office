"""#1516/#1499: Claude Code 2.1.337 opens an "Adding a new directory: <path>" dialog (preselected "No, start
without it") for `--add-dir` in an interactive launch, and swallows text typed while it is up. The reviewer and
vision profiles therefore grant their dispatch dir and read roots through `--settings`
permissions.additionalDirectories, which shows no dialog. The write fence is unchanged."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from conftest import SRC  # noqa: F401  (puts src on sys.path via the env fixture)


@pytest.fixture
def shell(env, monkeypatch):
    monkeypatch.setenv("HOME", str(env.home))
    for d in (".claude/rules", ".claude/skills"):
        (env.home / d).mkdir(parents=True, exist_ok=True)
    from office import adapters
    from office import read_scope
    from office import review_submit  # one name per import: the PR selector reads single-name forms (#1119)
    monkeypatch.setattr(read_scope, "claude_sandbox_available", lambda: True)
    out = env.state / "runs" / "R1" / "dispatches" / "D1" / "reply.txt"
    out.parent.mkdir(parents=True)
    return env, adapters, read_scope, review_submit, out


def _argv(adapters, env, out, kind, pane):
    build = adapters.interactive_argv if pane else adapters.build_argv
    include = env.tmp / "include"
    include.mkdir(exist_ok=True)
    argv, _ = build(adapters.load_all()["claude"], kind, model="m", effort="high", cwd=env.repo,
                    include_dirs=[env.repo, include], output=out)
    return argv, include


@pytest.mark.parametrize("kind", ["reviewer", "vision"])
@pytest.mark.parametrize("pane", [False, True])
def test_reviewer_dirs_travel_in_settings_not_add_dir(shell, kind, pane):
    env, adapters, read_scope, review_submit, out = shell
    argv, include = _argv(adapters, env, out, kind, pane)
    assert not any(a == "--add-dir" or a.startswith("--add-dir=") for a in argv), argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    granted = settings["permissions"]["additionalDirectories"]
    assert str(out.parent) in granted and str(include) in granted and str(env.repo) in granted
    for d in read_scope.add_dirs(out):
        assert str(d) in granted, d
    assert len(granted) == len(set(granted))
    # The write fence is unchanged.
    sb = settings["sandbox"]
    assert sb["enabled"] and sb["failIfUnavailable"] and sb["allowUnsandboxedCommands"] is False
    assert str(env.repo) in sb["filesystem"]["denyWrite"] and str(include) in sb["filesystem"]["denyWrite"]
    assert str(out.parent) not in sb["filesystem"]["denyWrite"]
    assert sb["filesystem"]["allowWrite"] == [str(out.parent)]
    assert sb["excludedCommands"] == [review_submit.submit_command(out)]
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert f"Edit(/{out.parent}/**)" in allowed


def test_no_sandbox_host_still_grants_the_dirs(shell, monkeypatch):
    env, adapters, read_scope, _, out = shell
    monkeypatch.setattr(read_scope, "claude_sandbox_available", lambda: False)
    argv, include = _argv(adapters, env, out, "reviewer", pane=True)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert "sandbox" not in settings
    assert {str(out.parent), str(include)} <= set(settings["permissions"]["additionalDirectories"])
    assert "--add-dir" not in argv


def test_worker_profile_is_unchanged(shell):
    env, adapters, _, _, _ = shell
    argv, _ = adapters.interactive_argv(adapters.load_all()["claude"], "worker", model="m", effort="high",
                                        cwd=env.repo)
    assert argv[argv.index("--add-dir") + 1] == str(env.repo) and "--settings" not in argv


@pytest.mark.skipif(os.environ.get("OFFICE_LIVE_CLAUDE") != "1" or not shutil.which("claude"),
                    reason="live Claude Code check: set OFFICE_LIVE_CLAUDE=1 with claude on PATH")
def test_live_claude_reads_brief_and_writes_reply_in_the_dispatch_dir(tmp_path):
    """The rendered reviewer argv (headless shape of the interactive launch), run for real: no --add-dir, yet the
    session reads a nonce from brief.md and writes reply.txt in the dispatch dir."""
    from office import adapters
    cwd = tmp_path / "repo"
    cwd.mkdir()
    out = tmp_path / "dispatch" / "reply.txt"
    out.parent.mkdir()
    nonce = uuid.uuid4().hex
    (out.parent / "brief.md").write_text(f"The nonce is {nonce}\n")
    argv, _ = adapters.build_argv(adapters.load_all()["claude"], "reviewer", model="claude-haiku-5-5",
                                  effort="low", cwd=cwd, output=out)
    assert "--add-dir" not in argv
    prompt = (f"Read {out.parent / 'brief.md'} with the Read tool, then use the Write tool to write exactly the "
              f"nonce it contains (nothing else) to {out}. Then say done.")
    proc = subprocess.run(argv, input=prompt, cwd=cwd, capture_output=True, text=True, timeout=300)
    assert out.exists(), (proc.stdout[-2000:], proc.stderr[-2000:])
    assert nonce in out.read_text()
