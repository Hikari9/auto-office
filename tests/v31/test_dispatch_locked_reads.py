"""What `office dispatch` does under its locks (#1716): a task row is reused only until a task is written, and the
launch instructions are built once the locks are gone."""
from __future__ import annotations

import os
import re

import pytest

from conftest import PLAN_TWO, approved_run


@pytest.mark.approved
def test_a_task_row_is_read_again_after_a_write_to_a_task(env):
    approved_run(env)
    from office import db, state
    con = env.con()
    run_id = con.execute("SELECT id FROM runs").fetchone()[0]
    with db.transaction(con, run_id):
        rows = state.TaskRows(con, run_id)
        first = rows.get("T1")
        assert rows.get("T1") is first  # no write since: the same row, not read again
        state.update_task(con, run_id, "T1", pause_reason="written by a caller that holds no rows")
        assert rows.get("T1")["pause_reason"] == "written by a caller that holds no rows"
        assert state.read_task(con, run_id, "T1", rows) == state.get_task(con, run_id, "T1")


def test_launch_instructions_are_built_after_the_locks_and_sit_under_their_own_dispatch(env, monkeypatch):
    approved_run(env, plan=PLAN_TWO)
    from office import db, dispatch
    real, built = dispatch.launch_instructions, []

    def unlocked(run, d, **kwargs):
        other = db.connect(busy_timeout=1.0)
        try:
            with db.transaction(other, run["id"]):  # gives up if this run's lock is still held
                built.append(d["id"])
        finally:
            other.close()
        return real(run, d, **kwargs)

    monkeypatch.setattr(dispatch, "launch_instructions", unlocked)
    _, out = env.office("dispatch", "T1", "T2", "--parallel", env={"OFFICE_WORKER_LAUNCHER": "external"}, check=0)
    pairs = re.findall(r"^T\d -> (D\w+) executor/.*\n  brief: (.*)$", out, re.M)
    assert len(pairs) == 2 and len(set(built)) == 2, out
    assert all(os.path.basename(os.path.dirname(brief)) == did for did, brief in pairs), out
