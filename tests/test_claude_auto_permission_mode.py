"""Opt-in auto permission mode for Claude executors (claude.executor_permission_mode) and the parser that
reads Claude Code's auto-mode classifier denials (classifier_denials)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
import yaml

from office import adapters, classifier_denials as cd, config, executor_context, harnesscmd

CWD = Path("/w")
BYPASS_WORKER = ["claude", "-p", "--model", "claude-sonnet-5-5", "--effort", "high", "--permission-mode",
                 "bypassPermissions", "--output-format", "text"]
BYPASS_PANE = ["--model", "claude-sonnet-5-5", "--effort", "high", "--permission-mode", "bypassPermissions",
               "--add-dir", "/w"]
DENIAL = ("Permission for this action was denied by the Claude Code auto mode classifier. Reason: [Merge Without Review]. "
          "If you have other tasks that don't depend on this action, continue working on those. IMPORTANT: You *may* "
          "attempt to accomplish this action using other tools that might naturally be used to accomplish this goal.")


@pytest.fixture
def user_config(tmp_path, monkeypatch):
    path = tmp_path / "user-config.yaml"
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(path))

    def write(mode=None):
        path.write_text(yaml.safe_dump({"claude": {"executor_permission_mode": mode}} if mode else {}), encoding="utf-8")
    return write


def _claude():
    return adapters.load_all()["claude"]


def _worker():
    return adapters.build_argv(_claude(), "worker", model="claude-sonnet-5-5", effort="high", cwd=CWD)[0]


def _pane(session_id=None):
    argv = adapters.interactive_argv(_claude(), "worker", model="claude-sonnet-5-5", effort="high", cwd=CWD,
                                     session_id=session_id)[0]
    return [a.replace("\\", "/") for a in argv]  # CWD is a POSIX literal; Windows spells the path with backslashes


def _auto(argv):
    return [a if a != "bypassPermissions" else "auto" for a in argv]


# ------------------------------------------------------------------ launch argv

@pytest.mark.parametrize("mode", [None, "bypass"])
def test_off_the_claude_worker_and_pane_argv_are_todays_bypass_argv(user_config, mode):
    user_config(mode)
    assert _worker() == BYPASS_WORKER
    assert _pane() == BYPASS_PANE


def test_auto_launches_the_worker_and_pane_with_permission_mode_auto_and_no_bypass_token(user_config):
    user_config("auto")
    assert _worker() == _auto(BYPASS_WORKER)
    assert _pane() == _auto(BYPASS_PANE)
    resumed = adapters.resume_argv(_claude(), "worker", session_id="s-1", model="claude-sonnet-5-5", effort="high", cwd=CWD)[0]
    for argv in (_worker(), _pane(session_id="s-1"), resumed):
        assert not any("bypassPermissions" in a for a in argv), argv
        assert argv[argv.index("--permission-mode") + 1] == "auto"


def test_the_setting_is_read_at_each_launch(user_config):
    user_config("auto")
    assert _worker() == _auto(BYPASS_WORKER)
    user_config("bypass")
    assert _worker() == BYPASS_WORKER


def test_the_equals_form_is_swapped_too(user_config):
    user_config("auto")
    assert adapters.permission_mode_argv(_claude(), "worker", ["--permission-mode=bypassPermissions"]) == [
        "--permission-mode=auto"]
    # only the value of --permission-mode is swapped
    assert adapters.permission_mode_argv(_claude(), "worker", ["--x", "bypassPermissions"]) == ["--x", "bypassPermissions"]


def test_auto_leaves_claude_reviewer_and_vision_forms_and_other_harnesses_alone(user_config, tmp_path):
    user_config(None)
    out = tmp_path / "d" / "reply.md"
    before = {k: adapters.build_argv(_claude(), k, model="claude-sonnet-5-5", effort="high", cwd=tmp_path, output=out)[0]
              for k in ("reviewer", "vision")}
    others = {h: adapters.build_argv(adapters.load_all()[h], "worker", model="m", effort="high", cwd=CWD)[0]
              for h in ("codex", "agy", "pi", "hermes")}
    user_config("auto")
    for k, argv in before.items():
        assert adapters.build_argv(_claude(), k, model="claude-sonnet-5-5", effort="high", cwd=tmp_path, output=out)[0] == argv
        assert "dontAsk" in argv
    for h, argv in others.items():
        assert adapters.build_argv(adapters.load_all()[h], "worker", model="m", effort="high", cwd=CWD)[0] == argv
    fake = {**_claude(), "id": "my-claude"}
    assert adapters.permission_mode_argv(fake, "worker", BYPASS_WORKER) == BYPASS_WORKER


def test_the_seed_adapter_and_its_pinned_hash_are_unchanged_by_the_setting(user_config):
    user_config(None)
    config._HASHES_CACHE.clear()
    before = config.snapshot_hashes()["adapter_hash"]
    user_config("auto")
    config._HASHES_CACHE.clear()
    assert config.snapshot_hashes()["adapter_hash"] == before
    assert "bypassPermissions" in _claude()["office_profiles"]["worker"]["argv"]


def test_auto_needs_no_bypass_justification(user_config):
    user_config("auto")
    adapter = _claude()
    worker = adapter["office_profiles"]["worker"]
    assert harnesscmd._unsafe_flags(adapter, worker, "worker") == []
    for argv in (_worker(), _pane()):
        assert not [t for t in argv for m in harnesscmd.UNSAFE_TRUST_FLAGS.values() if m.search(t)], argv
    assert harnesscmd.check(adapter) == []
    user_config("bypass")
    assert harnesscmd._unsafe_flags(adapter, worker, "worker") == ["bypassPermissions"]


# ------------------------------------------------------------------ the config key

def test_the_key_has_a_shipped_default_and_only_the_user_tier_sets_it(user_config, tmp_path):
    shipped = config.load_yaml(config.default_config_path())
    assert shipped["claude"]["executor_permission_mode"] == "bypass"
    user_config("auto")
    assert config.claude_executor_permission_mode() == "auto"
    effective, _ = config.resolve(None)
    assert effective["claude"]["executor_permission_mode"] == "auto"
    repo = tmp_path / "repo"
    (repo / ".auto-office").mkdir(parents=True)
    (repo / ".auto-office" / "config.yaml").write_text(yaml.safe_dump({"claude": {"executor_permission_mode": "bypass"}}))
    effective, warnings = config.resolve(repo, sets=["claude.executor_permission_mode=bypass"])
    assert effective["claude"]["executor_permission_mode"] == "auto"
    assert {(w["tier"], w["reason"]) for w in warnings if w["key"] == "claude"} == {
        ("repo", "user-level-key-not-repo-configurable"), ("prompt_cli", "user-level-key-not-repo-configurable")}


def test_an_unknown_mode_is_refused_by_resolve_and_launches_as_the_default(user_config):
    user_config("yolo")
    with pytest.raises(ValueError, match="executor_permission_mode"):
        config.resolve(None)
    assert config.claude_executor_permission_mode() == "bypass"
    assert _worker() == BYPASS_WORKER


# ------------------------------------------------------------------ denial parser

@pytest.mark.parametrize("text, reason", [
    (DENIAL, "Merge Without Review"),
    ("Permission for this action was denied by the Claude Code auto mode classifier. Reason: The server-side auto mode "
     "classifier judged this action dangerous (it gave no explanation). If you have other tasks that don't depend on "
     "this action, continue working on those.",
     "The server-side auto mode classifier judged this action dangerous (it gave no explanation)"),
    ("Permission for this action has been denied by the auto mode classifier. Reason: [Git Destructive].", "Git Destructive"),
    ("  ⎿  Error: " + DENIAL, "Merge Without Review"),
    ("Permission for this action was denied by the Claude Code auto mode classifier.", "no reason given"),
    # not a denial: a transient no-verdict, other permission modes, hooks, and prose that quotes the sentence
    ("The server-side auto mode classifier gave no verdict for Bash: another call in this response was changed after "
     "auto mode reviewed it. This is not a judgment that the action is unsafe.", None),
    ("Permission to use Bash has been denied because Claude Code is running in don't ask mode.", None),
    ("PreToolUse:Bash hook error: Blocked by security policy: matches deny pattern Bash(env)", None),
    ("The worker said: " + DENIAL, None),
    ("", None),
    (None, None),
])
def test_denial_reason(text, reason):
    assert cd.denial_reason(text) == reason


def _bare(found):
    return [{k: v for k, v in f.items() if k != "at"} for f in found]


def _jsonl(*rows):
    return [json.dumps(r) for r in rows]


def _use(tid, name, tool_input):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tid, "name": name, "input": tool_input}]}}


def _result(tid, content, **extra):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": content, **extra}]}}


def test_parse_records_names_the_denied_action_and_reason():
    lines = _jsonl(
        _use("t1", "Bash", {"command": "gh pr merge 12 --squash", "description": "merge"}),
        _result("t1", DENIAL, is_error=True),
        _use("t2", "Edit", {"file_path": "/w/x.py", "old_string": "a", "new_string": "b"}),
        _result("t2", [{"type": "text", "text": DENIAL.replace("Merge Without Review", "Modify Shared Resources")}],
                is_error=True),
        _use("t3", "Bash", {"command": "ls"}),
        _result("t3", "a.txt\nb.txt"),
        _use("t4", "Bash", {"command": "cat x"}),
        _result("t4", "The server-side auto mode classifier gave no verdict for Bash: transient", is_error=True),
        # ordinary output that happens to start with the sentence (a fixture, a printf) is not a denial
        _use("t5", "Bash", {"command": "head -1 fixture.txt"}),
        _result("t5", DENIAL, is_error=False),
        _use("t6", "Read", {"file_path": "/w/fixture.txt"}),
        _result("t6", DENIAL),
    )
    assert _bare(cd.parse_records(lines)) == [
        {"action": "Bash: gh pr merge 12 --squash", "reason": "Merge Without Review"},
        {"action": "Edit: /w/x.py", "reason": "Modify Shared Resources"},
    ]


def test_parse_records_keeps_tool_calls_across_chunks_and_collapses_repeats():
    tools: dict = {}
    assert cd.parse_records(_jsonl(_use("t1", "Bash", {"command": "git push --force"})), tools) == []
    again = _jsonl({**_result("t1", DENIAL, is_error=True), "timestamp": "2026-11-29T04:00:00Z"},
                   {**_result("t1", DENIAL, is_error=True), "timestamp": "2026-11-29T05:00:00Z"})
    assert cd.parse_records(again + ["not json", "{\"tool_result\": 1}"], tools) == [
        {"action": "Bash: git push --force", "reason": "Merge Without Review", "at": "2026-11-29T05:00:00Z"}]
    assert _bare(cd.parse_records(_jsonl(_result("gone", DENIAL, is_error=True)))) == [
        {"action": "an unrecorded tool call", "reason": "Merge Without Review"}]


def test_parse_text_reads_a_pane_screen_and_a_plain_log():
    pane = "\n".join([
        "⏺ I'll merge the PR now.",
        "⏺ Bash(gh pr merge 12 --squash)",
        "  ⎿  Error: Permission for this action was denied by the Claude Code auto mode classifier. Reason:",
        "     [Merge Without Review]. If you have other tasks that don't depend on this action, continue.",
        "",
        "⏺ Bash(ls)",
        "  ⎿  a.txt",
    ])
    assert _bare(cd.parse_text(pane)) == [{"action": "Bash: gh pr merge 12 --squash", "reason": "Merge Without Review"}]
    assert _bare(cd.parse_text(DENIAL + "\nother output")) == [
        {"action": "an unrecorded tool call", "reason": "Merge Without Review"}]
    assert cd.parse_text("all good\nThe worker said: " + DENIAL) == []
    assert cd.parse_text(None) == []


@pytest.mark.parametrize("command, secrets", [
    ('curl -H "Authorization: Bearer abcdef123456789" https://api.x.com/v1', ["abcdef123456789"]),
    ("curl 'https://api.x.com/v1?token=s3cr3tvalue&page=2'", ["s3cr3tvalue"]),
    ("git clone https://bob:hunter2@git.example.com/r.git", ["hunter2", "bob:"]),
    ("mysql --password pa55word -u root", ["pa55word"]),
    ("gh auth login --with-token ghp_abcdefghijklmnopqrstuvwx", ["ghp_abcdefghijklmnopqrstuvwx"]),
    ("gh auth login --with-token plainvalue123", ["plainvalue123"]),
    ("export API_KEY=zzz123; ls", ["zzz123"]),
    ('curl -H "X-Auth-Token: s3cr3tvalue123" https://x', ["s3cr3tvalue123"]),
    ('curl -H "X-API-Key: s3cr3tvalue123" https://x', ["s3cr3tvalue123"]),
    ('curl -H "PRIVATE-TOKEN: s3cr3tvalue123" https://x', ["s3cr3tvalue123"]),
    ('curl -H "Cookie: session=s3cr3tvalue123" https://x', ["s3cr3tvalue123"]),
    ('curl --data "password: hunter2" https://x', ["hunter2"]),
    ("curl -u admin:hunter2 https://x.com", ["hunter2"]),
    ("mysql -u root -ps3cr3tpw", ["s3cr3tpw"]),
    ('curl "https://x/?auth=s3cr3tvalue&sig=abc123"', ["s3cr3tvalue", "abc123"]),
    ('curl -d "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcdefghij"', ["eyJzdWIiOiIxMjM0In0"]),
])
def test_a_denied_command_is_stored_with_its_secrets_masked(command, secrets):
    action = cd.action_text("Bash", {"command": command})
    assert action.startswith("Bash: ") and cd.MASK in action, action
    assert not [s for s in secrets if s in action], action


@pytest.mark.parametrize("command", [
    "gh pr merge 12 --squash", "git log --author alice", 'git commit --author "Rico <r@x.com>" -m hi',
    "claude --session-id abc -p", "ls -p /tmp", "git push origin main",
])
def test_an_ordinary_denied_command_is_stored_as_is(command):
    assert cd.action_text("Bash", {"command": command}) == f"Bash: {command}"


def test_secret_tool_inputs_and_reasons_are_masked():
    assert cd.action_text("mcp__x__login", {"api_key": "zzz123secret", "user": "a"}) == \
        'mcp__x__login: {"api_key": "' + cd.MASK + '", "user": "a"}'
    reason = cd.denial_reason(DENIAL.replace("[Merge Without Review]", "[Sends token=abc123secret to an external host]"))
    assert cd.MASK in reason and "abc123secret" not in reason, reason


def test_long_actions_and_reasons_are_clipped_to_one_line():
    long = "x " * 400
    assert len(cd.action_text("Bash", {"command": long})) <= cd.MAX_ACTION
    assert cd.action_text("Agent", {"subagent_type": "a"}) == 'Agent: {"subagent_type": "a"}'
    reason = cd.denial_reason(DENIAL.replace("[Merge Without Review]", "y " * 300))
    assert len(reason) <= cd.MAX_REASON and "\n" not in reason


def _denial_lines(tid="t1", command="rm -rf build"):
    return _jsonl(_use(tid, "Bash", {"command": command}), _result(tid, DENIAL, is_error=True))


MERGE = {"action": "Bash: rm -rf build", "reason": "Merge Without Review"}


def test_the_transcript_cursor_reads_only_new_complete_lines(tmp_path):
    f = tmp_path / "s.jsonl"
    use, denial = _denial_lines()
    f.write_text(use + "\n" + denial[:40])
    cur = cd.Cursor(transcript=f)
    assert cur.read({}) == []  # the denial line is not complete yet
    f.write_text(use + "\n" + denial + "\n")
    assert _bare(cur.read({})) == [MERGE]
    assert cur.read({}) == []  # read once


def test_the_cursor_reads_subagent_transcripts_too(tmp_path):
    main = tmp_path / "s.jsonl"
    main.write_text("\n".join(_jsonl(_use("t0", "Bash", {"command": "ls"}), _result("t0", "ok"))) + "\n")
    sub = tmp_path / "s" / "subagents" / "agent-1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text("\n".join(_denial_lines("t9")) + "\n")
    cur = cd.Cursor(transcript=main)
    assert _bare(cur.read({})) == [MERGE]
    assert cur.read({}) == []


def test_a_chunk_resumes_at_its_last_newline_and_an_oversized_line_is_skipped(tmp_path, monkeypatch):
    lines = _denial_lines()
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(cd, "MAX_READ", len(lines[1]) + 10)  # one poll reads the tool call, the next its denial
    cur = cd.Cursor(transcript=f)
    found = [x for _ in range(4) for x in cur.read({})]
    assert _bare(found) == [MERGE]
    g = tmp_path / "g.jsonl"
    g.write_text("x" * (3 * cd.MAX_READ) + "\n" + "\n".join(lines) + "\n")
    cur = cd.Cursor(transcript=g)
    found = [x for _ in range(6) for x in cur.read({})]
    assert _bare(found) == [MERGE]


def test_without_a_transcript_the_headless_log_is_read_until_the_transcript_appears(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    session = "0b1c2d3e-aaaa-bbbb-cccc-1234567890ab"
    log = tmp_path / "worker.log"
    log.write_text("starting\n" + DENIAL + "\n")
    d = {"session_id": session, "log_path": str(log)}
    cur = cd.Cursor()
    assert _bare(cur.read(d)) == [{"action": "an unrecorded tool call", "reason": "Merge Without Review"}]
    transcript = tmp_path / "claude" / "projects" / "-w" / f"{session}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("\n".join(_denial_lines()) + "\n")
    assert _bare(cur.read(d)) == [MERGE]
    assert cur.transcript == transcript.resolve()


def _run_monitor(stop):
    """Run the monitor until the stub stops it, or 5 s: a monitor that never scans fails the test, not hangs it."""
    worker = threading.Thread(target=executor_context.monitor, args=("D1", stop), daemon=True)
    worker.start()
    worker.join(5)
    stop.set()
    worker.join(5)


def test_the_executor_monitor_scans_for_denials_each_poll_even_when_the_context_check_fails(monkeypatch):
    calls = []
    stop = threading.Event()

    def boom(dispatch_id):
        raise RuntimeError("context check failed")

    def scan(dispatch_id, cursor):
        calls.append((dispatch_id, cursor))
        if [c[0] for c in calls].count("D1") == 2:
            stop.set()
        return 0
    monkeypatch.setattr(executor_context, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(executor_context, "check", boom)
    monkeypatch.setattr(cd, "scan", scan)
    monkeypatch.setattr(executor_context, "check", lambda dispatch_id: calls.append(("check", None)) or boom(dispatch_id))
    _run_monitor(stop)
    # at start (before any poll's check), on the poll that stops it, and once more after the stop; one cursor throughout
    assert [c[0] for c in calls] == ["D1", "check", "D1", "D1"], calls
    assert calls[0][1] is calls[2][1] is calls[3][1]


def test_a_failing_denial_scan_does_not_stop_the_monitor(monkeypatch):
    checks, scans = [], []
    stop = threading.Event()

    def scan(dispatch_id, cursor):
        scans.append(dispatch_id)
        if len(scans) == 1:
            raise RuntimeError("database is locked")
        stop.set()
        return 0
    monkeypatch.setattr(executor_context, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(executor_context, "check", checks.append)
    monkeypatch.setattr(cd, "scan", scan)
    _run_monitor(stop)
    assert scans == ["D1", "D1", "D1"] and checks == ["D1"]
