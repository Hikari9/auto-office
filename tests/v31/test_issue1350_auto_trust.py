"""#1350: claude.auto_trust (default true) decides whether Office answers Claude Code's folder-trust prompts.

Rico, 2026-12-02: "Let this be an office config that defaults to auto-trust true. Only if false will orchestrator
ask it as an intake". On: Office answers the prompt for a directory it owns for the run or one the launch passed
with --add-dir (the ~/.claude/rules stall), and records each answer. Off: Office answers none.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from office import config as cfg, configcmd, dispatch, lifecycle, paths, read_scope, state
from office.state import OfficeError, Refused
from conftest import start_inline

RULES = str(Path.home() / ".claude" / "rules")


def _add_dir_screen(path: str, selected_yes: bool = False) -> str:
    return "\n".join([
        " Adding a new directory:",
        f" {path}",
        " This session hasn't worked here before. Is this a",
        " directory you created or one you trust?",
        "   No, exit" if selected_yes else " ❯ No, exit",
        " ❯ Yes, add it" if selected_yes else "   Yes, add it",
        " Enter to confirm · Esc to cancel",
    ])


def _run(auto_trust=None, run_id="5fbb00d3-69b9f560e050a5fd30a1f90e"):
    policy = {} if auto_trust is None else {"claude": {"auto_trust": auto_trust}}
    return {"id": run_id, "policy": policy}


def _user_config(block: dict) -> None:
    path = paths.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(block))


def test_the_shipped_default_is_on_and_a_run_pins_it(env):
    effective, _ = cfg.resolve(None)
    assert effective["claude"]["auto_trust"] is True
    assert cfg.auto_trust(_run()) is True


def test_the_user_config_turns_it_off_and_a_repo_value_is_ignored(env, tmp_path):
    _user_config({"claude": {"auto_trust": False}})
    assert cfg.resolve(None)[0]["claude"]["auto_trust"] is False
    assert cfg.auto_trust(_run()) is False, "a run pinned before the key reads the user config"
    repo = tmp_path / "repo"
    (repo / ".auto-office").mkdir(parents=True)
    (repo / ".auto-office" / "config.yaml").write_text(yaml.safe_dump({"claude": {"auto_trust": True}}))
    effective, warnings = cfg.resolve(repo)
    assert effective["claude"]["auto_trust"] is False
    assert any(w["key"] == "claude" and w["reason"] == "user-level-key-not-repo-configurable" for w in warnings)
    with pytest.raises(OfficeError, match="claude.auto_trust is user-level"):
        configcmd._check_key("claude.auto_trust", "repo", False)


def test_a_non_boolean_value_is_ignored_and_reads_as_the_default(env):
    _user_config({"claude": {"auto_trust": "sometimes"}})
    effective, warnings = cfg.resolve(None)
    assert effective["claude"]["auto_trust"] is True
    assert any(w["key"] == "claude.auto_trust" and w["reason"] == "type-mismatch-ignored" for w in warnings)
    assert cfg.auto_trust(_run()) is True


def test_a_run_value_outranks_the_user_config(env):
    _user_config({"claude": {"auto_trust": False}})
    assert cfg.auto_trust(_run(True)) is True
    _user_config({"claude": {"auto_trust": True}})
    assert cfg.auto_trust(_run(False)) is False


def test_launch_add_dirs_reads_both_spellings():
    argv = ["--add-dir", "/a", "--model", "x", "--add-dir=/b", "--add-dir"]
    assert dispatch._launch_add_dirs(argv) == ["/a", "/b"]
    assert dispatch._launch_add_dirs(["--add-dir", "/repo", "--add-dir", "/b"], "/repo") == ["/b"], \
        "the launch's own cwd is never an added dir: a repo Office does not own stays the user's to trust"


def test_trustable_covers_owned_dirs_and_the_exact_add_dirs_only_while_on(env):
    on, off = _run(True), _run(False)
    rd = paths.run_dir(on["id"])
    (rd / "dispatches" / "D1").mkdir(parents=True)
    rules = Path(RULES)
    rules.mkdir(parents=True, exist_ok=True)
    assert dispatch._trustable(on, rd / "dispatches" / "D1")
    assert dispatch._trustable(on, rules, [str(rules)])
    assert not dispatch._trustable(on, rules), "not passed with --add-dir: not trusted"
    assert not dispatch._trustable(on, rules / "sub", [str(rules)]), "below an added dir is not the added dir"
    assert not dispatch._trustable(on, paths.state_home(), [str(rules)])
    assert not dispatch._trustable(off, rd / "dispatches" / "D1"), "off: not even an owned dir"
    assert not dispatch._trustable(off, rules, [str(rules)])


def test_an_add_dir_prompt_for_a_passed_guidance_dir_is_answered_and_recorded(env, monkeypatch):
    """The 2026-12-02 stall: a Claude pane held on "Adding a new directory: ~/.claude/rules"."""
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "0.3")
    run = _run(True)
    no, yes = _add_dir_screen("~/.claude/rules"), _add_dir_screen("~/.claude/rules", selected_yes=True)
    frames, sent, recorded = iter([yes, yes]), [], []
    assert dispatch._add_dir_target(no) == RULES, "a home-abbreviated path is read whole"
    ok = dispatch._confirm_trust("w1:p1", lambda: next(frames, yes), lambda *a: sent.append(a[-1]), no,
                                 owned=lambda p: dispatch._trustable(run, p, [RULES]), on_trust=recorded.append)
    assert ok and sent == ["down", "Enter"] and recorded == [RULES]


def test_off_presses_no_key_on_an_owned_or_added_dir_prompt(env, monkeypatch):
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "0.3")
    run = _run(False)
    owned = str(paths.run_dir(run["id"]) / "dispatches" / "D1")
    for path, dirs in ((owned, []), (RULES, [RULES])):
        screen, sent, recorded = _add_dir_screen(path), [], []
        assert not dispatch._confirm_trust("w1:p1", lambda: screen, lambda *a: sent.append(a[-1]), screen,
                                           owned=lambda p: dispatch._trustable(run, p, dirs), on_trust=recorded.append)
        assert sent == [] and recorded == []


def test_an_unpassed_directory_is_never_answered_while_on(env, monkeypatch):
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "0.3")
    run = _run(True)
    screen, sent = _add_dir_screen("/Users/u/elsewhere"), []
    assert not dispatch._confirm_trust("w1:p1", lambda: screen, lambda *a: sent.append(a[-1]), screen,
                                       owned=lambda p: dispatch._trustable(run, p, [RULES]))
    assert sent == []


def test_the_audit_event_names_folder_pane_dispatch_and_run(env):
    start_inline(env)
    con = env.con()
    run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
    dispatch._record_auto_trust(run, {"id": "D1", "task_id": "T1", "harness": "claude"}, "w1:p2", RULES, "add-directory")
    row = con.execute("SELECT kind, task_id, dispatch_id, summary, payload_json FROM events "
                      "WHERE kind='trust.auto_answered'").fetchone()
    assert row is not None and row[1] == "T1" and row[2] == "D1"
    assert RULES in row[3] and "w1:p2" in row[3]
    payload = yaml.safe_load(row[4])
    assert payload["folder"] == RULES and payload["pane"] == "w1:p2" and payload["run"] == run["id"]


def test_run_set_needs_the_users_words_and_records_the_change(env):
    start_inline(env)
    con = env.con()
    rid = con.execute("SELECT id FROM runs").fetchone()[0]
    with pytest.raises(OfficeError, match="--quote"):
        configcmd.run_set(con, rid[:8], "claude.auto_trust", "false", None)
    with pytest.raises(OfficeError, match="read-only"):
        configcmd.run_set(con, rid[:8], "routing.discovery.enabled", "false", "yes")
    with pytest.raises(OfficeError, match="true or false"):
        configcmd.run_set(con, rid[:8], "claude.auto_trust", "maybe", "yes")
    res = configcmd.run_set(con, rid[:8], "claude.auto_trust", "false", "turn it off")
    assert res.data["changed"] is True
    run = state.get_run(con, rid)
    assert run["policy"]["claude"]["auto_trust"] is False and cfg.auto_trust(run) is False
    event = con.execute("SELECT payload_json FROM events WHERE kind='run.config_set'").fetchone()
    assert yaml.safe_load(event[0]) == {"key": "claude.auto_trust", "from": True, "to": False, "quote": "turn it off"}
    assert configcmd.run_set(con, rid[:8], "claude.auto_trust", "false", "again").data["changed"] is False


def test_a_worker_cannot_set_a_run_value(env, monkeypatch):
    start_inline(env)
    rid = env.con().execute("SELECT id FROM runs").fetchone()[0]
    monkeypatch.setenv("OFFICE_ROLE", "executor")
    with pytest.raises(Refused):
        configcmd.run_set(env.con(), rid[:8], "claude.auto_trust", "true", "yes")


def test_the_cli_sets_and_reads_a_run_value(env):
    start_inline(env)
    rid = env.con().execute("SELECT id FROM runs").fetchone()[0][:8]
    code, out = env.office("config", "--run", rid, "claude.auto_trust", "false", "--quote", "off for this run")
    assert code == 0, out
    code, out = env.office("config", "--run", rid, "claude.auto_trust")
    assert code == 0 and "false" in out, out


def test_start_names_the_folders_to_ask_about_only_when_off(env):
    run_id = "5fbb00d3-69b9f560e050a5fd30a1f90e"
    assert lifecycle.auto_trust_notice(run_id, {"claude": {"auto_trust": True}}) is None
    note = lifecycle.auto_trust_notice(run_id, {"claude": {"auto_trust": False}})
    assert note and str(paths.run_dir(run_id)) in note and str(read_scope.guidance_dirs()[0]) in note
    assert f"office config --run {run_id[:8]} claude.auto_trust true --quote" in note
    _user_config({"claude": {"auto_trust": False}})
    code, out = env.office("start", "fixture goal", "--gear", "S", "--planner", "inline")
    assert code == 0 and "auto-trust: off" in out, out


@pytest.mark.approved
def test_a_launch_with_auto_trust_off_leaves_the_owned_worktree_dialog_alone(env, monkeypatch):
    """The 330605a8 dialog Office answers by default (test_herdr_agent_launch) is not answered when off."""
    from test_herdr_agent_launch import _calls, launch_in_herdr
    con = env.con()
    configcmd.run_set(con, con.execute("SELECT id FROM runs").fetchone()[0], "claude.auto_trust", "false", "off")
    monkeypatch.setenv("FAKE_HERDR_TRUST_DIALOG", "1")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, gets=["idle"], reads=["esc to interrupt"],
                                                    adapter="claude", model="fake-model", effort="high", owned_cwd=True)
    assert res["launcher"] == "process-fallback", res
    assert not any(c[:2] == ["pane", "send-keys"] for c in _calls(state_file))
    assert env.con().execute("SELECT COUNT(*) FROM events WHERE kind='trust.auto_answered'").fetchone()[0] == 0


@pytest.mark.approved
def test_a_launch_with_auto_trust_on_records_the_answer(env, monkeypatch):
    from test_herdr_agent_launch import launch_in_herdr
    monkeypatch.setenv("FAKE_HERDR_TRUST_DIALOG", "1")
    state_file, run, d, ddir, res = launch_in_herdr(env, monkeypatch, gets=["idle"], reads=["esc to interrupt"],
                                                    adapter="claude", model="fake-model", effort="high", owned_cwd=True)
    assert res["launcher"] == "herdr", res
    row = env.con().execute("SELECT payload_json FROM events WHERE kind='trust.auto_answered'").fetchone()
    assert row is not None and yaml.safe_load(row[0])["folder"] == str(ddir), row
