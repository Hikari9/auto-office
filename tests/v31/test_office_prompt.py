"""office prompt: message a live pane agent with `agent prompt` and confirm it landed.

`herdr pane run` into a Claude pane leaves the text typed but unsubmitted:
Claude takes the Enter written in the same chunk as part of the paste
(reproduced 2026-10-01, herdr 0.9.3, Claude Code 2.1.286).
"""
from __future__ import annotations

import json

import pytest

from test_herdr_agent_launch import BUSY, EMPTY, _calls, _fake, _live_dispatch, real_herdr_json

TEXT = "AMENDMENT A2: run office status, apply it, then office ack A2."


def _herdr_worker(env, monkeypatch, *, reads, status="running", agent="working"):
    """A herdr-hosted T1 dispatch; `agent` is what `herdr agent get` reports ("gone": no agent)."""
    state_file = _fake(env, monkeypatch, gets=[agent], reads=reads)
    for k, v in {"OFFICE_HERDR_LAND_TIMEOUT": "0", "OFFICE_HERDR_ENTER_WAIT": "0"}.items():
        monkeypatch.setenv(k, v)
    run, d = _live_dispatch(env, monkeypatch)
    con = env.con()
    con.execute("UPDATE dispatches SET launcher='herdr', pane_id='w1:p7', status=? WHERE id=?", (status, d["id"]))
    con.commit()
    # Herdr sees this dispatch's own agent in the pane, as it does once the agent has started.
    from office import dispatch
    held = json.loads(state_file.read_text())
    held["pane_agents"], held["pane_kinds"] = {"w1:p7": dispatch.herdr_agent_name(d["id"])}, {"w1:p7": d["harness"]}
    state_file.write_text(json.dumps(held))
    return state_file, run, d, con


def _sent(calls):
    prompts = [c for c in calls if c[:2] == ["agent", "prompt"]]
    raw = [c for c in calls if c[:2] in (["pane", "run"], ["pane", "send-text"])]
    return prompts, raw


@pytest.mark.approved
def test_prompt_goes_through_agent_prompt_and_reports_it_landed(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    from office import prompting
    res = prompting.prompt(con, run, "T1", TEXT)
    assert "landed" in res.lines[0]
    prompts, raw = _sent(_calls(state_file))
    assert prompts == [["agent", "prompt", "w1:p7", TEXT]] and not raw
    assert con.execute("SELECT count(*) FROM events WHERE kind='prompt' AND dispatch_id=?", (d["id"],)).fetchone()[0] == 1


@pytest.mark.approved
def test_prompt_left_in_the_composer_gets_enter_and_is_never_sent_twice(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[f"> {TEXT}"])
    from office import prompting
    with pytest.raises(prompting.Refused) as err:
        prompting.prompt(con, run, d["id"], TEXT)
    assert err.value.category == "prompt-held" and "send-keys w1:p7 Enter" in err.value.next_step
    calls = _calls(state_file)
    prompts, raw = _sent(calls)
    assert len(prompts) == 1 and not raw
    assert any(c[:2] == ["pane", "send-keys"] and c[-1] == "Enter" for c in calls)


@pytest.mark.approved
def test_prompt_refuses_a_dispatch_whose_agent_is_gone(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY], status="exited", agent="gone")
    from office import prompting
    with pytest.raises(prompting.Refused) as err:
        prompting.prompt(con, run, "T1", TEXT)
    assert "no live agent" in err.value.message and err.value.next_step == "office status"
    assert not _sent(_calls(state_file))[0]


@pytest.mark.approved
@pytest.mark.parametrize("restriction", ["nonresumable", "denied"])
def test_gone_executor_prompt_delegates_route_recovery_to_status(env, monkeypatch, restriction):
    import copy
    from office import adapters, prompting

    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY], status="exited", agent="gone")
    con.execute("UPDATE dispatches SET ended_at=started_at, session_id='ended-session' WHERE id=?", (d["id"],))
    con.execute("UPDATE tasks SET status='changes_required', pause_reason='restack: parent changed' WHERE id='T1'")
    con.commit()
    if restriction == "nonresumable":
        current = copy.deepcopy(adapters.load_all())
        current[d["adapter_id"]]["office_profiles"]["worker"]["interactive"].pop("resume_argv", None)
        monkeypatch.setattr(adapters, "load_all", lambda: current)
    else:
        candidate = d["route"]["candidate"]
        route = f"{candidate['harness']}/{candidate['model_id']}@{candidate['effort']}"
        (env.tmp / "user-config.yaml").write_text(f"routing:\n  user_policy:\n    denied_models: [{route}]\n")
    with pytest.raises(prompting.Refused) as err:
        prompting.prompt(con, run, "T1", TEXT)
    assert err.value.next_step == "office status"
    code, out = env.office("status")
    assert code == 0, out
    nxt = out.splitlines()[-1]
    if restriction == "nonresumable":
        assert "office rerun T1 --fresh" in nxt and "--resume" not in nxt, out
    else:
        # The denied route is not retried: only a fresh rerun is named (it cannot resume the denied route) and it
        # falls through to the next allowed rung (#1454).
        assert "office inspect route T1" in nxt and "denied" in nxt, out
        assert "--resume" not in nxt and "office rerun T1 --fresh" in nxt and "falls through" in nxt, out
    assert _sent(_calls(state_file)) == ([], [])


@pytest.mark.approved
@pytest.mark.parametrize("task_state", ["running", "accepted", "cancelled", "superseded"])
def test_gone_executor_prompt_only_suggests_revoking_its_current_unfinished_task(env, monkeypatch, task_state):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY], agent="gone")
    if task_state == "superseded":
        # A stale pane can remain after a newer dispatch took over. Prompting its
        # historical id must not direct the operator to revoke the current worker.
        replacement = dict(con.execute("SELECT * FROM dispatches WHERE id=?", (d["id"],)).fetchone())
        replacement.update(id="Dreplacement", pane_id="w1:p8", lease_id=None)
        con.execute(f"INSERT INTO dispatches ({','.join(replacement)}) VALUES ({','.join('?' * len(replacement))})",
                    tuple(replacement.values()))
        con.execute("UPDATE tasks SET current_dispatch_id='Dreplacement' WHERE id='T1'")
    else:
        con.execute("UPDATE tasks SET status=? WHERE id='T1'", (task_state,))
    con.commit()
    task_before = dict(con.execute("SELECT * FROM tasks WHERE id='T1'").fetchone())
    dispatches_before = [dict(row) for row in con.execute("SELECT * FROM dispatches ORDER BY id")]
    leases_before = [dict(row) for row in con.execute("SELECT * FROM leases ORDER BY id")]
    from office import prompting
    with pytest.raises(prompting.Refused) as err:
        prompting.prompt(con, run, d["id"], TEXT)
    expected = "office revoke T1, then office status" if task_state == "running" else "office status"
    assert err.value.next_step == expected
    assert dict(con.execute("SELECT * FROM tasks WHERE id='T1'").fetchone()) == task_before
    assert [dict(row) for row in con.execute("SELECT * FROM dispatches ORDER BY id")] == dispatches_before
    assert [dict(row) for row in con.execute("SELECT * FROM leases ORDER BY id")] == leases_before
    assert _sent(_calls(state_file)) == ([], [])


@pytest.mark.approved
def test_prompt_cli_needs_a_message(env, monkeypatch):
    _herdr_worker(env, monkeypatch, reads=[EMPTY])
    code, out = env.office("prompt", "T1")
    assert code == 2 and "office prompt <task|dispatch>" in out, out


@pytest.mark.approved
def test_prompt_reaches_a_reviewer_recorded_exited_whose_agent_still_waits(env, monkeypatch):
    # A reviewer that settles without a reply file is recorded exited; its
    # agent stays up for the re-prompt that Office's attention reason names.
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY], status="exited", agent="idle")
    con.execute("UPDATE dispatches SET role='code_reviewer', ended_at=started_at WHERE id=?", (d["id"],))
    con.commit()
    from office import prompting
    res = prompting.prompt(con, run, d["id"], "Write your complete review to the reply file.")
    assert "landed" in res.lines[0]
    assert len(_sent(_calls(state_file))[0]) == 1


@pytest.mark.approved
def test_prompt_reports_the_cwd_and_agent_herdr_reports_not_only_the_recorded_worktree(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    from office import dispatch, prompting
    con.execute("UPDATE dispatches SET worktree=? WHERE id=?", (str(env.repo), d["id"]))
    con.commit()
    agent = dispatch.herdr_agent_name(d["id"])
    monkeypatch.setattr(dispatch, "_herdr_json", real_herdr_json("w1:p7", name=agent, kind=d["harness"],
                                                                 foreground_cwd=str(env.repo / "src")))
    res = prompting.prompt(con, run, "T1", TEXT)
    line = res.lines[0]
    assert "landed" in line, line  # a correctly launched dispatch passes the fence in herdr's real JSON
    assert f"herdr reports cwd {env.repo / 'src'}" in line and f"agent {agent}" in line, line
    assert f"recorded worktree {env.repo}" in line, line
    assert _sent(_calls(state_file))[0] == [["agent", "prompt", "w1:p7", TEXT]]


@pytest.mark.approved
@pytest.mark.parametrize("pane,why", [
    (dict(name="office-dsomebodyelse"), "does not report agent"),
    (dict(name=None), "does not report agent"),
    (dict(kind="other-harness"), "runs other-harness"),
    (dict(session="someone-elses-session"), "session does not match"),
], ids=["other-agent", "unnamed-agent", "other-kind", "other-session"])
def test_prompt_refuses_a_pane_whose_real_herdr_identity_is_not_this_dispatchs(env, monkeypatch, pane, why):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    from office import dispatch, prompting
    con.execute("UPDATE dispatches SET worktree=?, session_id='session-A' WHERE id=?", (str(env.repo), d["id"]))
    con.commit()
    if "kind" in pane:  # a kind other than the one this dispatch ran on (the ranker's pick is not always claude)
        other = "claude" if d["harness"] == "codex" else "codex"
        pane, why = dict(kind=other), f"runs {other}"
    reported = dict(name=dispatch.herdr_agent_name(d["id"]), kind=d["harness"], session="session-A",
                    foreground_cwd=str(env.repo))
    monkeypatch.setattr(dispatch, "_herdr_json", real_herdr_json("w1:p7", **{**reported, **pane}))
    with pytest.raises(prompting.Refused) as err:
        prompting.prompt(con, run, "T1", TEXT)
    assert err.value.category == "pane-mismatch" and why in err.value.message, err.value.message
    assert not _sent(_calls(state_file))[0]


@pytest.mark.approved
def test_prompt_says_so_when_herdr_reports_no_cwd(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    from office import dispatch, prompting
    agent = dispatch.herdr_agent_name(d["id"])
    monkeypatch.setattr(dispatch, "_herdr_json", lambda args: {"pane": {"agent": agent}})
    res = prompting.prompt(con, run, "T1", TEXT)
    assert f"herdr reports cwd none, agent {agent}" in res.lines[0], res.lines


@pytest.mark.approved
@pytest.mark.parametrize("reported", [{}, {"pane": {}}, {"pane": {"cwd": "/x"}}, {"pane": {"agent": {}}}],
                         ids=["nothing", "empty-pane", "no-agent", "empty-agent"])
def test_prompt_refuses_a_pane_herdr_cannot_describe(env, monkeypatch, reported):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    from office import dispatch, prompting
    monkeypatch.setattr(dispatch, "_herdr_json", lambda args: reported)
    with pytest.raises(prompting.Refused) as err:
        prompting.prompt(con, run, "T1", TEXT)
    assert err.value.category == "pane-mismatch"
    assert not _sent(_calls(state_file))[0]


@pytest.mark.approved
def test_prompt_never_echoes_control_sequences_a_pane_reports(env, monkeypatch):
    state_file, run, d, con = _herdr_worker(env, monkeypatch, reads=[EMPTY, BUSY])
    from office import dispatch, prompting
    escape = chr(27) + "[31m"
    agent = dispatch.herdr_agent_name(d["id"])
    con.execute("UPDATE dispatches SET worktree=? WHERE id=?", (str(env.repo), d["id"]))
    con.commit()
    monkeypatch.setattr(dispatch, "_herdr_json", real_herdr_json("w1:p7", name=agent, kind=d["harness"],
                                                                 cwd=f"{env.repo}/sub{escape}"))
    line = prompting.prompt(con, run, "T1", TEXT).lines[0]
    assert escape not in line and f"herdr reports cwd {env.repo}/sub " in line, line
