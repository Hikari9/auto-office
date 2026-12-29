"""#1533: a lane whose accepted tasks do not compose names steps that can be taken."""
import subprocess

from conftest import GOOD_ADD, GOOD_MUL, PLAN_TWO, start_inline
from test_convergence_contract import APPROVED, _run_row, _start

PLAN = PLAN_TWO.replace("scope: calc.py", "scope: calc.py, +registry.txt").replace("scope: mul.py", "scope: mul.py, +registry.txt")


def _conflict(env):
    (env.repo / "registry.txt").write_text("one\ntwo\n")
    for cmd in (["add", "-A"], ["commit", "-qm", "registry"]):
        subprocess.run(["git", "-C", str(env.repo), *cmd], check=True, capture_output=True)
    _start(env, plan=PLAN, convergence_reviewer=[{"reply": APPROVED}],
           executor=[{"write": {"calc.py": GOOD_ADD, "registry.txt": "one\ntwo\nadd\n"}, "submit": True},
                     {"write": {"mul.py": GOOD_MUL, "registry.txt": "ONE\ntwo\n"}, "submit": True}])
    env.office("dispatch", "T1", "T2", "--parallel", check=0)
    lanes = _run_row(env)["landing"]["convergence"]
    return next(k for k, v in lanes.items() if v["status"] == "conflict")


STEP = "office amend <task> --set depends=<other task>"


def test_1533_a_conflict_lane_names_the_same_working_step_everywhere(env):
    sid = _conflict(env)
    out = env.office("status", check=0)[1]
    nxt = out[out.index("\nnext: "):]
    assert STEP in nxt and "office approve waive" not in nxt, out
    for cmd in (["approve", "waive", f"{sid}:convergence", "--quote", "waive it"], ["decide", sid, "waive", "--quote", "waive it"],
                ["decide", sid, "review", "--quote", "review it"]):
        code, out = env.office(*cmd)
        assert code == 4 and STEP in out, out
        assert "office decide" not in out and "stale-composition" not in out and "next: office status" not in out, out
    assert not env.con().execute("SELECT COUNT(*) FROM authorizations WHERE target LIKE ?", (sid + ":%",)).fetchone()[0]
    assert _run_row(env)["landing"]["convergence"][sid]["status"] == "conflict"


def test_1533_the_named_step_leads_out_of_the_conflict(env):
    _conflict(env)
    env.office("amend", "T2", "--set", "depends=T1", "--", "serialize after T1", check=0)
    env.office("rerun", "T2", "--fresh", check=0)
    out = env.office("status", check=0)[1]
    assert "integration verified" in out and "CONFLICT" not in out, out


def test_1533_serializing_a_task_whose_contract_mentions_email_is_an_ordinary_amendment(env):
    env.trust()
    env.script(executor=[{}])
    start_inline(env, plan=PLAN_TWO.replace("- mul.mul(2, 3) == 6", "- mul.mul(2, 3) == 6\n- the job may send email to a user"))
    env.office("approve", "plan", "--quote", "approved", check=0)
    code, out = env.office("amend", "T2", "--set", "depends=T1", "--", "serialize after T1")
    assert code == 0 and "T2 off base -> stacked on T1" in out, out
