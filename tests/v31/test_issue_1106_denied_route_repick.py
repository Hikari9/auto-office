"""#1106 H3: a reused executor route that a user deny now rejects is dropped and the rerun
routes from the approved plan; `amend route --auto` clears a stale reroute on the parent
dispatch; status names the route the next rerun will actually take."""
import json
import re
from datetime import datetime, timezone

from office import amend, candidates, dispatch, routecmd, routing, state
from conftest import start_inline
from test_adaptive_dispatch import EXTERNAL, FB1, PRIMARY as SHARED_PRIMARY, PLANNED as SHARED_PLANNED, _quota

# A primary that has no model-size restriction.
PRIMARY = "claude/claude-sonnet-5-5@high"
PLANNED = SHARED_PLANNED.replace(SHARED_PRIMARY, PRIMARY, 1)


def _denials(env):
    rows = env.con().execute("SELECT payload_json FROM events WHERE kind='route.changed' ORDER BY seq").fetchall()
    return [c for c in (json.loads(r[0]) for r in rows) if c["kind"] == "denied"]


def _triple(env):
    return env.con().execute("SELECT triple FROM dispatches WHERE task_id='T1' ORDER BY started_at DESC").fetchone()[0]


def _route(triple):
    """`harness@major/model@effort` as the `harness/model@effort` form `office route policy` takes."""
    return triple.split("@", 1)[0] + "/" + triple.split("/", 1)[1]


def _end_round(env):
    """The live dispatch ends and the task waits for a rerun, as after a review round."""
    con = env.con()
    con.execute("UPDATE dispatches SET status='ended', ended_at=? WHERE task_id='T1' AND ended_at IS NULL",
                (datetime.now(timezone.utc).isoformat(),))
    con.execute("UPDATE tasks SET status='changes_required' WHERE id='T1'")
    con.commit()


def _orchestrator_reroute(env, gear):
    """The plan primary dispatches, then `--reroute` moves the rerun off claude (spent) onto a codex
    route picked from current evidence. Returns that route's triple; the pick itself varies by run.
    `gear` pins a run-gear-1 run, where size-scoped policy rules apply."""
    env.trust()
    start_inline(env, plan=PLANNED, gear=gear)
    env.office("approve", "plan", "--quote", "approved", check=0)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    code, out = env.office("rerun", "T1", "--fresh", "--reroute", env=_quota(env, claude=1))
    assert code == 0 and not _triple(env).startswith("claude@"), out
    rerouted = _triple(env)
    _end_round(env)
    return rerouted


def test_a_size_scoped_deny_of_the_reused_route_is_seen_by_status_and_the_rerun(env):
    rerouted = _orchestrator_reroute(env, gear="M")
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    # Sized rules apply to the size routing gives the task on this run-gear-1 run.
    size = candidates._effective_task_descriptor(run, state.get_task(con, run["id"], "T1")).get("task_size")
    assert size, size
    routecmd.change("deny", role="executor", route=_route(rerouted), sizes=[size])
    code, out = env.office("status")
    planned = re.search(r"routes: T1 (\S+) \(planned\)", out)
    assert planned and planned.group(1) != rerouted, out
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) == planned.group(1), out
    (change,) = _denials(env)
    assert change["before"] == rerouted, change


def test_a_size_scoped_deny_of_a_quoted_route_with_no_recorded_change_is_dropped_by_a_rerun(env):
    """F4 (#1106): a quoted route with no route.change record is re-qualified with the same user-deny
    check a routed route gets, so a size-scoped deny the declared pin does not see still drops it."""
    env.trust()
    start_inline(env, plan=PLANNED, gear="M")
    env.office("approve", "plan", "--quote", "approved", check=0)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    size = candidates._effective_task_descriptor(run, state.get_task(con, run["id"], "T1")).get("task_size")
    assert size, size
    code, out = env.office("dispatch", "T1", "--as", FB1, "--quote", "use astra here", env=_quota(env))
    assert code == 0, out
    _end_round(env)
    routecmd.change("deny", role="executor", route=FB1, sizes=[size])
    code, out = env.office("rerun", "T1", "--fresh", env=EXTERNAL)
    assert code == 0 and _triple(env) != FB1, out
    (change,) = _denials(env)
    assert (change["before"], change["actor"]) == ("codex@1/gpt-6-astra@low", "office"), change
