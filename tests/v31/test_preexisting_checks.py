"""A task check that already fails the same way on the revision's base commit is
pre-existing: it does not cancel or replace independent review (v3.1) and is a
nonblocking note, not a repair loop (convergence-v1). A failure the task
introduced behaves as before on both contracts."""
from __future__ import annotations


import pytest

from conftest import BAD_ADD, GOOD_ADD, PLAN_ONE, start_inline, task_row
from office import gates, state

OLD = "python3 -c \"print('FAILED legacy::test_old'); raise SystemExit(1)\""
OLD_PLAN = PLAN_ONE.replace('checks: python3 -c "import calc; assert calc.add(2, 3) == 5"', f"checks: {OLD}")
MIXED_PLAN = PLAN_ONE.replace('checks: python3 -c "import calc; assert calc.add(2, 3) == 5"',
                              f'checks:\n- {OLD}\n- python3 -c "import calc; assert calc.add(2, 3) == 5"')
APPROVED = "VERDICT: APPROVED\nNEXT proceed"


@pytest.fixture(autouse=True)
def _quiet_host(request, monkeypatch):
    # The `env` fixture drops every OFFICE_* variable, so build it first or this setting is lost
    # and a busy host turns the check's failure into UNAVAILABLE (#1273).
    if "env" in request.fixturenames:
        request.getfixturevalue("env")
    monkeypatch.setenv("OFFICE_CHECK_LOAD_FACTOR", "100000")


def _q(env, sql, args=()):
    con = env.con()
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def _roles(env):
    return [c["role"] for c in env.calls()]


def _start(env, plan, **script):
    env.trust()
    env.script(**script)
    start_inline(env, plan=plan)
    env.office("approve", "plan", "--quote", "approved", check=0)


def _checks_gate(env):
    return _q(env, "SELECT * FROM gates WHERE kind='checks' ORDER BY created_at")[-1]


def _preexisting_events(env):
    return _q(env, "SELECT * FROM events WHERE kind='gate.preexisting'")


def _base_evidence(env):
    return _q(env, "SELECT * FROM evidence WHERE kind='preexisting_check_output'")


WORK = [{"write": {"calc.py": GOOD_ADD}, "submit": True}]


# ------------------------------------------------------------------ signature

def test_failure_signature_ignores_checkout_paths_and_timings():
    a = "FAILED /tmp/a/t.py::test_x - boom (0.31s)\nok 12 ms\n"
    b = "FAILED /var/b/t.py::test_x - boom (1.95s)\nok 3 ms\n"
    assert gates.failure_signature(a, ("/tmp/a",)) == gates.failure_signature(b, ("/var/b",))


def test_failure_signature_differs_when_the_failures_differ():
    base = "FAILED t.py::test_x\n"
    assert gates.failure_signature(base, ()) != gates.failure_signature(base + "FAILED t.py::test_y\n", ())
    assert gates.failure_signature("boom\n", ()) != gates.failure_signature("other\n", ())


LONG_TAIL = "".join(f"step {i} done\n" for i in range(1, 31))


@pytest.mark.parametrize("added", ["error: cannot import name 'frob'", "✖ 1 problem (1 error, 0 warnings)",
                                   "Traceback: ERROR in module x", "unexpected exception while loading"],
                         ids=["lowercase-error", "glyph", "uppercase-marker", "no-marker-at-all"])
def test_failure_signature_sees_a_new_failure_higher_up_in_a_long_output_with_the_same_tail(added):
    base = "".join(f"step {i} done\n" for i in range(1, 6)) + LONG_TAIL
    task = "".join(f"step {i} done\n" for i in range(1, 6)) + added + "\n" + LONG_TAIL
    assert base.splitlines()[-12:] == task.splitlines()[-12:]
    assert gates.failure_signature(base, ()) != gates.failure_signature(task, ())
    assert gates.failure_signature(task, ()) == gates.failure_signature(task, ())


def test_failure_signature_without_failure_markers_compares_the_whole_output_not_its_tail():
    base = "".join(f"step {i}\n" for i in range(1, 40))
    assert gates.failure_signature(base, ()) == gates.failure_signature(base.replace("step 5\n", "step 5 \n"), ())
    assert gates.failure_signature(base, ()) != gates.failure_signature(base.replace("step 5\n", "step five\n"), ())


# ------------------------------------------------------------------ v3.1


# ------------------------------------------------------------------ convergence-v1

def test_convergence_preexisting_failure_is_a_nonblocking_note_and_lane_review_runs(env):
    _start(env, OLD_PLAN, executor=WORK, convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    g = _checks_gate(env)
    assert g["verdict"] == "APPROVED" and "pre-existing" in g["summary"], g
    assert _roles(env).count("convergence_reviewer") == 1, "lane review still runs"
    assert task_row(env)["status"] == "accepted"
    assert not _q(env, "SELECT 1 FROM deliveries"), "no repair round is delivered"
    assert len(_q(env, "SELECT 1 FROM gates WHERE kind='checks'")) == 1, "no checks round loops"
    notes = _q(env, "SELECT state, summary FROM findings WHERE gate_kind='checks'")
    assert len(notes) == 1 and notes[0]["state"] == "minor" and notes[0]["summary"].startswith("pre-existing on base")
    assert not _q(env, "SELECT 1 FROM findings WHERE gate_kind='checks' AND state='open'")
    assert len(_preexisting_events(env)) == 1 and len(_base_evidence(env)) == 1


def test_convergence_failure_introduced_by_the_task_still_loops_repair(env):
    _start(env, PLAN_ONE, executor=[{"write": {"calc.py": BAD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert _checks_gate(env)["verdict"] == "RECHECK"
    assert _q(env, "SELECT state FROM findings WHERE gate_kind='checks'") == [{"state": "open"}]
    assert "convergence_reviewer" not in _roles(env) and task_row(env)["status"] == "changes_required"
    assert not _preexisting_events(env)


def test_convergence_mixed_failures_block_only_on_the_new_one(env):
    _start(env, MIXED_PLAN, executor=[{"write": {"calc.py": BAD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}])
    env.office("dispatch", "T1", check=0)
    assert _checks_gate(env)["verdict"] == "RECHECK"
    rows = {r["code"]: r["state"] for r in _q(env, "SELECT code, state FROM findings WHERE gate_kind='checks'")}
    assert rows == {"C1": "minor", "C2": "open"}
    assert task_row(env)["status"] == "changes_required"


# ------------------------------------------------------------------ office status (#629 note beside acceptance)


