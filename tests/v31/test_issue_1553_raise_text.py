"""#1553: the orchestrator can read the whole of a long `office raise`; shortened displays say so."""
from __future__ import annotations

import pytest

from test_raise import EXTERNAL, _live

LONG = "".join(f"line {i}: decide A or B for case {i}\n" for i in range(150)).rstrip("\n")


@pytest.mark.approved
def test_inspect_task_json_returns_a_long_raise_byte_for_byte(env):
    assert len(LONG) > 2000
    wenv, wt = _live(env)
    env.office("raise", "--", LONG, cwd=wt, env=wenv, check=0)
    code, data = env.ojson("inspect", "task", "T1", env=EXTERNAL)
    assert code == 0, data
    [raised] = data["data"]["raises"]
    assert raised["text"] == LONG and raised["kind"] == "question"


@pytest.mark.approved
def test_shortened_wait_line_is_marked_and_names_the_full_text_command(env):
    wenv, wt = _live(env)
    env.office("raise", "--", LONG, cwd=wt, env=wenv, check=0)
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2", env=EXTERNAL)
    assert code == 5, out
    line = next(ln for ln in out.splitlines() if ln.startswith("question:"))
    assert "shortened" in line and "office inspect task T1 --json" in line, line


@pytest.mark.approved
def test_a_short_raise_is_not_marked_shortened(env):
    wenv, wt = _live(env)
    env.office("raise", "--", "Tabs or spaces?", cwd=wt, env=wenv, check=0)
    code, out = env.office("wait", "--timeout", "3", "--poll", "0.2", env=EXTERNAL)
    line = next(ln for ln in out.splitlines() if ln.startswith("question:"))
    assert "Tabs or spaces?" in line and "shortened" not in line, line


def test_answered_raise_brief_line_marks_a_shortened_raise_and_names_the_command():
    from office import briefs
    a = {"kind": "question", "seq": 7, "text": LONG, "answer": "A"}
    text = "\n".join(briefs.answer_lines(a, "T1"))
    assert "[shortened; full text: office inspect task T1 --json]" in text, text
    short = "\n".join(briefs.answer_lines({**a, "text": "Tabs or spaces?"}, "T1"))
    assert "Tabs or spaces?" in short and "shortened" not in short, short


@pytest.mark.approved
def test_inspect_task_packet_text_carries_a_long_raise_byte_for_byte(env):
    wenv, wt = _live(env)
    env.office("raise", "--", LONG, cwd=wt, env=wenv, check=0)
    code, out = env.office("inspect", "task", "T1", env=EXTERNAL)
    assert code == 0, out
    assert LONG in out, out[-3000:]


def test_answer_lines_without_task_id_omits_notice():
    from office import briefs
    a = {"kind": "question", "text": "x" * 500, "answer": "ok", "seq": 1}
    assert "full text:" not in "\n".join(briefs.answer_lines(a))
    assert "full text:" in "\n".join(briefs.answer_lines(a, "T1"))
