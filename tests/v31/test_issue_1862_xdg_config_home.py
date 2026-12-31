"""#1862: XDG_CONFIG_HOME moves the user settings file. An older ~/.config file is named, never moved or copied."""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from office import adapters, cli_runtimes, configcmd, dispatch, doctor, gc_schedule, paths, route_override, routecmd
from office import user_catalog


@dataclass
class Layout:
    home: Path      # HOME, holding the older ~/.config settings file
    old: Path       # ~/.config/auto-office/config.yaml
    new: Path       # $XDG_CONFIG_HOME/auto-office/config.yaml, not written yet
    env: dict       # the environment a child process gets: only these variables
    work: Path      # a folder that is not a repository


@pytest.fixture
def layout(tmp_path, monkeypatch) -> Layout:
    home = tmp_path / "home"
    old = home / ".config" / "auto-office" / "config.yaml"
    old.parent.mkdir(parents=True)
    old.write_text("cost_policy:\n  default: balanced\n", encoding="utf-8")
    xdg = tmp_path / "xdg"
    env = {"HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(xdg),
           "XDG_STATE_HOME": str(tmp_path / "state"), "XDG_DATA_HOME": str(tmp_path / "data")}
    monkeypatch.delenv("OFFICE_USER_CONFIG", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return Layout(home, old, xdg / "auto-office" / "config.yaml", env, work)


# The source tree this test process imports. A child must import the same tree, not the editable install in the venv.
SRC = str(Path(paths.__file__).resolve().parents[1])


def _office(layout: Layout, *args: str) -> subprocess.CompletedProcess:
    """The real CLI in a child that sees only the variables the layout names, and the source tree under test."""
    env = {"PATH": os.environ.get("PATH", ""), **layout.env, "PYTHONPATH": SRC}
    return subprocess.run([sys.executable, "-m", "office", *args], cwd=layout.work, env=env,
                          capture_output=True, text=True, timeout=300)


def test_settings_path_is_the_override_then_xdg_then_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    default = home / ".config" / "auto-office" / "config.yaml"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OFFICE_USER_CONFIG", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert paths.user_config_path() == default, "unset: the home default"
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert paths.user_config_path() == default, "an empty XDG_CONFIG_HOME counts as unset"
    xdg_file = tmp_path / "xdg" / "auto-office" / "config.yaml"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert paths.user_config_path() == xdg_file, "XDG_CONFIG_HOME beats the home default"
    monkeypatch.setenv("OFFICE_USER_CONFIG", "")
    assert paths.user_config_path() == xdg_file, "an empty OFFICE_USER_CONFIG counts as unset"
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(tmp_path / "pinned.yaml"))
    assert paths.user_config_path() == tmp_path / "pinned.yaml", "OFFICE_USER_CONFIG beats XDG_CONFIG_HOME"


def test_the_files_beside_the_settings_file_follow_it(layout):
    folder = layout.new.parent
    assert user_catalog.path().parent == folder
    assert cli_runtimes.location().parent == folder
    assert adapters.user_adapter_dir().parent == folder
    route_override._key()
    assert (folder / "override.key").is_file(), "the override key is written beside the settings file"


def test_the_older_file_is_named_once_and_never_moved(layout, monkeypatch):
    before = layout.old.read_bytes()
    notes = paths.stranded_user_config_notes()
    assert len(notes) == 1 and "\n" not in notes[0]
    assert str(layout.new) in notes[0] and str(layout.old) in notes[0]
    assert f"OFFICE_USER_CONFIG={layout.old}" in notes[0], "names how to keep the old file in use"
    assert layout.old.read_bytes() == before and not layout.new.exists(), "nothing copied or moved"

    layout.new.parent.mkdir(parents=True)
    layout.new.write_text("{}\n", encoding="utf-8")
    assert paths.stranded_user_config_notes() == [], "a settings file exists there"
    layout.new.unlink()

    monkeypatch.setenv("OFFICE_USER_CONFIG", str(layout.home / "pinned.yaml"))
    assert paths.stranded_user_config_notes() == [], "OFFICE_USER_CONFIG keeps its own file"
    monkeypatch.delenv("OFFICE_USER_CONFIG")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(layout.home / ".config"))
    assert paths.stranded_user_config_notes() == [], "XDG_CONFIG_HOME is the old folder itself"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(layout.new.parents[1]))
    layout.old.unlink()
    assert paths.stranded_user_config_notes() == [], "there is no older file to name"


def test_the_writers_name_the_file_they_wrote_and_the_older_file(layout):
    note = paths.stranded_user_config_notes()
    res = routecmd.change("deny", role="executor", route="claude/opus@low")
    assert f"wrote {layout.new}" in res.lines
    assert res.notices == note
    assert layout.new.is_file() and layout.old.read_text(encoding="utf-8").startswith("cost_policy")

    res = configcmd.config(key="cost_policy.default", value="quota_saver", tier=None, cwd=layout.work)
    assert f"wrote {layout.new}" in res.lines
    assert res.notices == [], "the settings file now exists, so the older one is no longer named"


def test_a_repo_write_names_the_repo_file(layout, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    res = configcmd.config(key="worktree.setup", value="pnpm install", tier="repo", cwd=repo)
    path = Path(res.data["path"])
    assert path.name == "config.yaml" and path.parent.name == ".auto-office"
    assert f"wrote {path}" in res.lines
    assert str(layout.new) not in " ".join(res.lines)


def test_doctor_names_the_older_file(layout, monkeypatch):
    monkeypatch.setattr(doctor, "_visual_capture_status", lambda: ("visual capture: stubbed", False))
    monkeypatch.setattr(doctor, "_effective_config", lambda: None)
    res = doctor.doctor()
    notes = [line for line in res.lines if line.startswith("note: settings are read from")]
    assert len(notes) == 1 and str(layout.new) in notes[0] and str(layout.old) in notes[0], res.lines


def test_the_real_cli_writes_under_xdg_and_the_home_file_stays_byte_identical(layout):
    before = layout.old.read_bytes()
    first = _office(layout, "route", "deny", "claude/opus@low", "--role", "executor")
    assert first.returncode == 0, first.stdout + first.stderr
    assert f"wrote {layout.new}" in first.stdout.splitlines(), first.stdout
    assert f"note: settings are read from {layout.new}" in first.stdout, first.stdout

    second = _office(layout, "config", "cost_policy.default", "quota_saver")
    assert second.returncode == 0, second.stdout + second.stderr
    assert f"wrote {layout.new}" in second.stdout.splitlines(), second.stdout
    assert "note: settings are read" not in second.stdout, "no older-file note once the settings file exists"

    written = yaml.safe_load(layout.new.read_text(encoding="utf-8"))
    assert written["cost_policy"]["default"] == "quota_saver"
    assert written["routing"]["user_policy"]["role_rules"][0]["state"] == "deny"
    assert layout.old.read_bytes() == before, "the file under HOME is byte-identical"


def test_the_gc_job_reads_the_settings_file_the_command_read(layout):
    gc_env = gc_schedule.environment()
    assert gc_env.get("XDG_CONFIG_HOME") == layout.env["XDG_CONFIG_HOME"]
    seen = subprocess.run([sys.executable, "-c", "from office import paths; print(paths.user_config_path())"],
                          env={**gc_env, "PYTHONPATH": SRC}, capture_output=True, text=True, timeout=300)
    assert seen.stdout.strip() == str(layout.new), seen.stderr


@pytest.mark.skipif(os.name == "nt", reason="agent.env is a POSIX shell file")
def test_an_agent_sources_the_settings_file_the_command_read(layout, tmp_path):
    ddir = tmp_path / "dispatch"
    ddir.mkdir()
    agent_env = dispatch.write_agent_env({"id": "run-1862"}, {"id": "d-1862", "task_id": "T1", "role": "executor"}, ddir)
    assert "export XDG_CONFIG_HOME=" in agent_env.read_text(encoding="utf-8")
    seen = subprocess.run(["/bin/sh", "-c", '. "$1" && exec "$2" -c "$3"', "sh", str(agent_env), sys.executable,
                           "from office import paths; print(paths.user_config_path())"],
                          env={"PATH": os.environ.get("PATH", "")}, capture_output=True, text=True, timeout=300)
    assert seen.stdout.strip() == str(layout.new), seen.stderr


def test_an_onboarding_write_names_the_settings_file_it_changed(layout):
    from office import onboarding
    note = paths.stranded_user_config_notes()
    res = onboarding.apply({"planner": "office"}, cwd=layout.work)
    written = [line for line in res.lines if line.startswith("wrote ") and line.endswith(f" to {layout.new}")]
    assert written, res.lines
    assert note and all(n in res.notices for n in note), res.notices
    assert layout.new.is_file()
