"""Run a report script again with the Python that has Auto Office.

`uv tool install` and `office update` keep the package in its own environment, so the python3 that runs a script
cannot import it. The `office` command on PATH says which interpreter can. Standard library only.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

RERUN_ENV = "OFFICE_SCRIPT_RERUN"
_TARGET = "# target: "  # `office update`'s launcher names the install it runs (office.self_update)
_EXEC = "'''exec' "  # the second line uv and pip write under #!/bin/sh when the interpreter path is too long


def _head(path: Path) -> list[str]:
    try:
        with path.open("rb") as fh:
            return fh.read(4096).decode("utf-8", "replace").splitlines()[:5]
    except OSError:
        return []


def office_python() -> str | None:
    """The interpreter behind the `office` command on PATH, or None."""
    found = shutil.which("office")
    if not found:
        return None
    entry = Path(os.path.realpath(found))
    head = _head(entry)
    if target := next((line[len(_TARGET):].strip() for line in head if line.startswith(_TARGET)), None):
        entry = Path(os.path.realpath(target))
        head = _head(entry)
    if head and head[0].startswith("#!"):
        if head[0].rstrip().endswith("/sh") and len(head) > 1 and head[1].startswith(_EXEC):
            command = head[1][len(_EXEC):]
        else:
            command = head[0][2:]
        try:
            words = shlex.split(command)
        except ValueError:
            return None
        if words and Path(words[0]).name == "env":
            words = words[1:]
        return shutil.which(words[0]) if words and "python" in Path(words[0]).name else None
    # a native launcher (Windows): the environment's interpreter sits beside it
    return next((str(entry.parent / n) for n in ("python.exe", "python3", "python") if (entry.parent / n).is_file()),
                None)


def rerun(script: str, error: ImportError) -> None:
    """Exit with the status of `script` run once under office's interpreter, or with one message and status 2."""
    python = None if os.environ.get(RERUN_ENV) else office_python()
    if python:
        sys.exit(subprocess.run([python, script, *sys.argv[1:]], env={**os.environ, RERUN_ENV: "1"}).returncode)
    print(f"{Path(script).name}: cannot import Auto Office ({error}). Install or update it (office update), "
          "or run this script with the Python that has it.", file=sys.stderr)
    sys.exit(2)
