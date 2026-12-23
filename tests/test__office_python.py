"""scripts/_office_python.py: a report script finds the Python that has Auto Office, as on a uv tool install."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from office import db  # noqa: E402


@pytest.fixture(autouse=True)
def _homes(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("AUTO_OFFICE_RUNS_DB", raising=False)


_REPORTS = ("review_no_verdict_rate.py", "routing_evidence_report.py", "issue809_rollout_report.py")


def _without_checkout(tmp_path: Path, script: str) -> Path:
    """The script as plugin-dist ships it: beside its helper, with no src/ next to it."""
    folder = tmp_path / "dist" / "scripts"
    folder.mkdir(parents=True, exist_ok=True)
    for name in (script, "_office_python.py"):
        source = ROOT / "scripts" / name
        if source.exists():
            (folder / name).write_bytes(source.read_bytes())
    return folder / script


def _command(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_isolated(script: Path, db_path: Path, bin_dir: Path):
    flag = "--runs-db" if script.name.startswith("issue809") else "--db"
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OFFICE_SCRIPT_RERUN")}
    # -S: no site-packages, as for a system python3 beside a uv tool install
    return subprocess.run([sys.executable, "-S", str(script), flag, str(db_path)],
                          env={**env, "PATH": str(bin_dir)}, capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(sys.platform == "win32", reason="a shebang office command")
@pytest.mark.parametrize("script", _REPORTS)
def test_a_report_script_reruns_under_the_interpreter_of_the_office_command(tmp_path, script):
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()
    bin_dir = tmp_path / "bin"
    _command(bin_dir / "office", f"#!{sys.executable}\n")
    proc = _run_isolated(_without_checkout(tmp_path, script), path, bin_dir)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip()


@pytest.mark.skipif(sys.platform == "win32", reason="a shebang office command")
@pytest.mark.parametrize("office", [None, "stuck"])
def test_a_report_script_with_no_usable_office_says_so_once(tmp_path, office):
    path = tmp_path / "data" / "runs.db"
    db.connect(path).close()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if office:  # an interpreter that cannot import office either: one rerun, no loop
        python = _command(bin_dir / "python-stuck", f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
        _command(bin_dir / "office", f"#!{python}\n")
    proc = _run_isolated(_without_checkout(tmp_path, "review_no_verdict_rate.py"), path, bin_dir)
    assert proc.returncode == 2
    assert proc.stderr.count("cannot import Auto Office") == 1 and "Traceback" not in proc.stderr, proc.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="shebang and launcher office commands")
def test_the_interpreter_behind_every_kind_of_office_command_is_found(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    finder = importlib.import_module("_office_python")
    python = _command(tmp_path / "tool env" / "bin" / "python", "#!/bin/sh\n")
    plain = _command(tmp_path / "plain" / "office", f"#!{sys.executable}\nimport sys\n")
    spaced = _command(tmp_path / "tool env" / "bin" / "office",
                      f"#!/bin/sh\n'''exec' \"{python}\" \"$0\" \"$@\"\n' '''\n")
    launcher = _command(tmp_path / "launcher" / "office",
                        f'#!/bin/sh\n# auto-office launcher\n# target: {plain}\nexec {plain} "$@"\n')
    link = tmp_path / "link" / "office"
    link.parent.mkdir()
    link.symlink_to(spaced)
    for command, expected in ((plain, sys.executable), (spaced, str(python)), (launcher, sys.executable),
                              (link, str(python))):
        monkeypatch.setenv("PATH", str(command.parent))
        assert finder.office_python() == expected, command
    _command(tmp_path / "other" / "office", "#!/bin/bash\necho no\n")
    monkeypatch.setenv("PATH", str(tmp_path / "other"))
    assert finder.office_python() is None
