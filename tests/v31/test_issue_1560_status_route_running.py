"""#1560: a task whose dispatch is running shows its effective route in status, with no skip note
from a later re-evaluation; a pending task keeps its planned route and skip reasons."""
import re

from office import routecmd
from test_adaptive_dispatch import _quota
from test_issue_1106_denied_route_repick import CLAUDE, FALLBACK, PRIMARY, _approve, _end_round


def _routes_line(out):
    return next(l for l in out.splitlines() if l.startswith("routes:"))


def test_a_running_dispatch_shows_its_effective_route_with_no_skip_note(env):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    # A deny that would make a re-evaluation skip the running route must not leak into status.
    routecmd.change("deny", role="executor", route=PRIMARY)
    code, out = env.office("status")
    line = _routes_line(out)
    assert f"T1 {CLAUDE} (effective)" in line and "skipped:" not in line, out


def test_a_pending_task_keeps_its_planned_route_and_skip_reasons(env):
    _approve(env)
    env.office("dispatch", "T1", env=_quota(env), check=0)
    _end_round(env)
    routecmd.change("deny", role="executor", route=PRIMARY)
    code, out = env.office("status")
    line = _routes_line(out)
    assert f"T1 {FALLBACK} (planned) [{CLAUDE} skipped:" in line and "(effective)" not in line, out
