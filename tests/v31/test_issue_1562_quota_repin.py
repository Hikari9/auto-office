"""#1562: quota re-pins only on its own opt-in, `office config --run <id> --apply-quota --quote "<words>"`."""
from __future__ import annotations

import json

import pytest

from conftest import PLAN_ONE

from test_adaptive_dispatch import EXTERNAL, _approve
from test_run_routing_optin import _run


def _lower_reserve(env):
    _approve(env, plan=PLAN_ONE)
    before = (_run(env)["policy"].get("quota") or {}).get("reserve_percent")
    assert before != 1, before
    env.office("config", "quota.reserve_percent", "1", env=EXTERNAL, check=0)
    return _run(env)["id"][:8], before


def test_apply_quota_repins_quota_and_prints_before_after(env):
    rid, before = _lower_reserve(env)
    code, out = env.office("config", "--run", rid, "--apply-quota", "--quote", "lower the reserve", env=EXTERNAL)
    assert code == 0 and f"quota.reserve_percent: {before} -> 1" in out, out
    assert _run(env)["policy"]["quota"]["reserve_percent"] == 1
    (event,) = [json.loads(r[0]) for r in env.con().execute("SELECT payload_json FROM events WHERE kind='run.quota_applied'")]
    assert event["changed"] == ["quota"], event


def test_apply_routing_prints_before_after_for_the_keys_it_changes(env):
    _approve(env, plan=PLAN_ONE)
    env.office("config", "roles.executor.preferred_seed", "codex/gpt-6-astra@low", env=EXTERNAL, check=0)
    rid = _run(env)["id"][:8]
    code, out = env.office("config", "--run", rid, "--apply-routing", "--quote", "new seed", env=EXTERNAL)
    assert code == 0 and "roles.executor.preferred_seed:" in out and " -> " in out, out


def test_apply_quota_with_nothing_to_change_is_a_noop(env):
    _approve(env, plan=PLAN_ONE)
    rid = _run(env)["id"][:8]
    code, out = env.office("config", "--run", rid, "--apply-quota", "--quote", "x", env=EXTERNAL)
    assert code == 0 and "nothing changed" in out, out
    assert env.con().execute("SELECT COUNT(*) FROM events WHERE kind='run.quota_applied'").fetchone()[0] == 0


def test_apply_quota_needs_the_users_words_and_changes_nothing(env):
    rid, before = _lower_reserve(env)
    code, out = env.office("config", "--run", rid, "--apply-quota", env=EXTERNAL)
    assert code != 0 and "--quote" in out, out
    assert _run(env)["policy"]["quota"]["reserve_percent"] == before


def test_apply_quota_cannot_combine_with_apply_routing(env):
    rid, before = _lower_reserve(env)
    code, out = env.office("config", "--run", rid, "--apply-quota", "--apply-routing", "--quote", "x", env=EXTERNAL)
    assert code == 2, out
    assert _run(env)["policy"]["quota"]["reserve_percent"] == before


@pytest.mark.parametrize("worker_env", [{"OFFICE_DISPATCH_ID": "D1"}, {"OFFICE_ROLE": "executor"}])
def test_a_worker_cannot_apply_quota(env, worker_env):
    rid, before = _lower_reserve(env)
    code, out = env.office("config", "--run", rid, "--apply-quota", "--quote", "ok", env={**EXTERNAL, **worker_env})
    assert code != 0 and "worker-cannot-apply-quota" in out, out
    assert _run(env)["policy"]["quota"]["reserve_percent"] == before


def test_run_read_of_a_drifted_reserve_points_at_apply_quota(env):
    rid, _ = _lower_reserve(env)
    code, out = env.office("config", "--run", rid, "quota.reserve_percent", env=EXTERNAL)
    assert code == 0 and "--apply-quota" in out and "--apply-routing" not in out, out
