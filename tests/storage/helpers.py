"""Shared by the `office db` tests: a seeded database, the command line, and a move cut off at a chosen step."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from office import cli, db, version

SRC = Path(__file__).resolve().parents[2] / "src"
NOW = "2026-01-01T00:00:00+00:00"
LINE = version.release_line(version.current())


def home() -> Path:
    """The runs.db path of this test's data home."""
    path = Path(os.environ["OFFICE_DATA_HOME"]) / "runs.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def target(cluster, path: Path, database: str | None = None) -> dict:
    """Record a new database as `office db setup` would."""
    config = cluster.config(database or cluster.create_database())
    path.with_name("storage-postgres.json").write_text(json.dumps(config), encoding="utf-8")
    return config


def add_run(con, run_id: str, *, version_: str = LINE, phase: str = "closed") -> None:
    con.execute("INSERT INTO runs(id, office_version, phase, goal) VALUES(?,?,?,?)", (run_id, version_, phase, "g"))


def add_event(con, run_id: str, summary: str) -> None:
    con.execute("INSERT INTO events(run_id, kind, audience, summary, office_version, created_at) VALUES(?,?,?,?,?,?)",
                (run_id, "k", "a", summary, LINE, NOW))


def seed(path: Path) -> None:
    """Rows in the shapes a copy can get wrong: gaps in rowids, a sequence past its last row, append-only tables,
    rows a trigger would refuse today, NULLs, floats, large integers, non-ASCII text, a table of its own."""
    from office.storage import transfer
    con = db.connect(path)
    transfer.create_all(con)
    with db.transaction(con):
        add_run(con, "run-closed", version_="2.9")
        add_run(con, "run-live", phase="executing")
        for n in range(6):
            add_event(con, "run-live", f"event {n} é 漢 'quoted' 100%\n\\.")
        con.execute("DELETE FROM events WHERE seq IN (2, 6)")  # the sequence is now past the last row
        con.execute("INSERT INTO findings(id, run_id, dispatch_id, summary) VALUES('f1', NULL, 'gone', NULL)")
        con.execute("INSERT INTO route_cooldowns VALUES('a', '1', '2'), ('b', '3', '4'), ('c', '5', '6')")
        con.execute("DELETE FROM route_cooldowns WHERE route='b'")
        con.execute("INSERT INTO hydrogen_trial_opportunities(id, run_id, task_id, selected_route, experimental, "
                    "created_at) VALUES('h1', 'run-live', 'T1', 'r', 1, ?)", (NOW,))
        con.execute("INSERT INTO usage_events(harness, session_id, turn_id, event_id, source, cost_usd, cost_kind, "
                    "input_tokens, ledger_version, recorded_at) VALUES('h','s','t','e','x', 1.25, 'actual', ?, 1, ?)",
                    (2 ** 62, NOW))
        con.execute("CREATE TABLE stray_notes(id INTEGER PRIMARY KEY, body TEXT, data BLOB, weight REAL)")
        con.execute("INSERT INTO stray_notes VALUES(7, 'x', ?, 2)", (b"\x00\xff",))
    con.close()


def snapshot(path: Path) -> dict:
    """The manifest of the active database, whichever engine holds it."""
    from office.storage import transfer
    con = db.connect(path)
    try:
        with db.transaction(con):
            side = transfer.PgSide(con) if con.backend.name == "postgres" else transfer.SqliteSide(con)
            return transfer.manifest(side)
    finally:
        con.close()


def office(*argv: str, capsys) -> tuple[int, str]:
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def backend(path: Path) -> str:
    config = path.with_name("storage.json")
    return json.loads(config.read_text())["backend"] if config.is_file() else "sqlite"


_CUT = """
import os, signal, sys
from office.storage import move
path, to, step, how = sys.argv[1:5]
def reached(name):
    if name != step:
        return
    if how == "fail":
        raise RuntimeError("failed at " + name)
    if os.name == "nt":
        os._exit(9)
    os.kill(os.getpid(), signal.SIGKILL)
move.reached = reached
move.move(path, to)
"""


def child_env() -> dict:
    return {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC), str(SRC.parent)])}


def cut_move(path: Path, to: str, step: str, how: str) -> subprocess.CompletedProcess:
    """Run a move in another process and fail or kill it on reaching `step`."""
    return subprocess.run([sys.executable, "-c", _CUT, str(path), to, step, how], env=child_env(),
                          capture_output=True, text=True, timeout=120)


def move_to(path: Path, to: str) -> dict:
    from office.storage import move
    return move.move(path, to)
