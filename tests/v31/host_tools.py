"""Directories a test PATH must keep so git and the OS shell still resolve (Windows has no /usr/bin)."""
from __future__ import annotations

import os
import shutil
import sys


def host_tool_dirs() -> list[str]:
    if sys.platform != "win32":
        return []
    root = os.environ.get("SystemRoot", r"C:\Windows")
    dirs = [os.path.join(root, "System32"), root]
    git = shutil.which("git")
    from tests import _win_shebang  # the `python3` that forwards to the interpreter running the tests
    return (dirs + ([os.path.dirname(git)] if git else []) + ([_win_shebang.PYTHON3_DIR] if _win_shebang.PYTHON3_DIR else [])
            + _win_shebang.unix_tool_dirs())


def write_launcher(path, text: str, encoding: str | None = None):
    """Write a fake harness whose `text` starts with a `#!` line, executable. POSIX runs the shebang. On Windows
    the tests' `chmod` also writes a console launcher `<name>.exe` beside it (tests/_win_shebang.py), which
    `which` finds through PATHEXT and which runs the script with its arguments intact. Returns `path`."""
    from pathlib import Path
    path = Path(path)
    path.write_text(text, encoding=encoding or "utf-8")
    path.chmod(0o755)
    return path


def read_launcher(path) -> str:
    """The script text `write_launcher` wrote for `path`."""
    from pathlib import Path
    return Path(path).read_text(encoding="utf-8")


def remove_launcher(path) -> None:
    """Delete a fake harness `write_launcher` wrote (on Windows its launcher goes with it)."""
    from pathlib import Path
    Path(path).unlink(missing_ok=True)
