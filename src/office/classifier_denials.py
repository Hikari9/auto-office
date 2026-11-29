"""Claude Code auto-mode classifier denials in a Claude executor's session (claude.executor_permission_mode auto).

With `--permission-mode auto` Claude Code's classifier reviews each tool call and may deny one. The executor
sees the denial as the tool's result and may carry on, retry another way or stop, and before this nobody
else heard. Office reads the session transcript the executor writes (headless and pane alike, since Office
assigns the session id) and turns each denial into the `blocked-by-classifier` outcome: a
`executor.classifier_denied` event plus an `office raise --kind blocker` raise naming the task, the denied
action and the reason, so the orchestrator is woken (status blocker line, `office wait` exit 5, root wake)
and can answer, approve a narrower path or reroute. The raise machinery dedups an identical denial.

Only an actual denial counts: the tool result must start with Claude Code's denial sentence. A "gave no
verdict" result (a transient classifier failure) is not a denial, and prose that quotes the sentence later in
a line is ignored.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from office import ctx_alert, db, raising, state, submit
from office.state import Refused

OUTCOME = "blocked-by-classifier"
EVENT = "executor.classifier_denied"
MAX_ACTION = 140
MAX_REASON = 100
MAX_READ = 8 * 1024 * 1024  # bytes of new transcript read per poll; the rest is read on the next one
_PHRASE = re.compile(r"Permission for this action (?:was|has been) denied by (?:the )?(?:Claude Code )?"
                     r"auto[- ]mode classifier\b", re.I)
_REASON = re.compile(r"^\.?\s*Reason:\s*(.+?)(?:\.\s+(?:If you have\b|IMPORTANT:)|\.?\s*$)", re.S)
# A pane's tool call header (`⏺ Bash(gh pr merge 12)`) and the result gutter (`⎿  Error: ...`) before a denial.
_TOOL_LINE = re.compile(r"^\s*[⏺●•]\s*([A-Za-z_][\w.:-]*)\((.*?)\)?\s*$")
_GUTTER = re.compile(r"^\s*(?:[⎿│|]\s*)*(?:Error:\s*)?")
_INPUT_KEYS = ("command", "file_path", "path", "url", "pattern", "query", "description", "prompt")


def denial_reason(text: str | None) -> str | None:
    """The classifier's reason when `text` is a denial (it starts with the denial sentence), else None."""
    body = _GUTTER.sub("", text or "", count=1)
    m = _PHRASE.match(body)
    if not m:
        return None
    r = _REASON.match(body[m.end():])
    reason = " ".join((r.group(1) if r else "").split()).rstrip(".")
    if reason.startswith("[") and reason.endswith("]"):
        reason = reason[1:-1].strip()
    return raising._shown(reason, MAX_REASON) if reason else "no reason given"


def action_text(name: str | None, tool_input: object) -> str:
    """`<tool>: <what it was asked to do>` (a Bash command, a file path, ...), clipped for one status line."""
    name = str(name or "an unrecorded tool call")
    if isinstance(tool_input, dict) and tool_input:
        what = next((v for k in _INPUT_KEYS if isinstance(v := tool_input.get(k), str) and v.strip()), None)
        return raising._shown(f"{name}: {what if what is not None else json.dumps(tool_input, sort_keys=True)}", MAX_ACTION)
    return raising._shown(name, MAX_ACTION)


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _unique(found: list[dict]) -> list[dict]:
    seen, out = set(), []
    for f in found:
        if (f["action"], f["reason"]) not in seen:
            seen.add((f["action"], f["reason"]))
            out.append(f)
    return out


def parse_records(lines: Iterable[str], tools: dict | None = None) -> list[dict]:
    """Denials in Claude JSONL records: the session transcript, or `--output-format stream-json` output (same
    message shape). `tools` maps tool_use id -> (name, input) across calls, so a denial whose tool call was
    read in an earlier chunk still names its action."""
    tools = {} if tools is None else tools
    found = []
    for line in lines:
        if "tool_use" not in line and "tool_result" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") if isinstance(row, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):
                tools[block["id"]] = (block.get("name"), block.get("input"))
            elif block.get("type") == "tool_result" and (reason := denial_reason(_result_text(block.get("content")))):
                name, tool_input = tools.get(block.get("tool_use_id"), (None, None))
                found.append({"action": action_text(name, tool_input), "reason": reason})
    return _unique(found)


def parse_text(text: str | None) -> list[dict]:
    """Denials in plain text: a pane screen or a headless stdout/stderr log. A denial line may sit in the pane's
    result gutter and wrap onto the next lines; the tool call header above it, when shown, names the action."""
    lines = (text or "").splitlines()
    found = []
    for i, ln in enumerate(lines):
        if not _PHRASE.match(_GUTTER.sub("", ln, count=1)):
            continue
        block = [ln]
        for nxt in lines[i + 1:i + 4]:
            if not nxt.strip() or _TOOL_LINE.match(nxt) or _PHRASE.match(_GUTTER.sub("", nxt, count=1)):
                break
            block.append(_GUTTER.sub("", nxt, count=1))
        reason = denial_reason(" ".join(block))
        header = next((m for prev in reversed(lines[max(0, i - 8):i]) if (m := _TOOL_LINE.match(prev))), None)
        action = action_text(header.group(1), {"command": header.group(2)} if header.group(2) else None) if header \
            else action_text(None, None)
        found.append({"action": action, "reason": reason})
    return _unique(found)


@dataclass
class Cursor:
    """What one executor's monitor has read so far: byte offsets per file and the tool calls seen."""
    offsets: dict[str, int] = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    transcript: Path | None = None

    def _chunk(self, path: Path) -> str:
        start = self.offsets.get(str(path), 0)
        try:
            with path.open("rb") as stream:
                stream.seek(start)
                data = stream.read(MAX_READ)
        except OSError:
            return ""
        end = data.rfind(b"\n")
        if end < 0:  # no complete line yet; a single line past MAX_READ is skipped rather than stalling here
            self.offsets[str(path)] = start + (len(data) if len(data) == MAX_READ else 0)
            return ""
        self.offsets[str(path)] = start + end + 1
        return data[:end].decode("utf-8", errors="replace")

    def read(self, d: dict) -> list[dict]:
        """New denials since the last read: the session transcript and its subagent transcripts, else (no
        transcript found) the dispatch's headless log."""
        session = d.get("session_id")
        if self.transcript is None and isinstance(session, str):
            self.transcript = ctx_alert._transcript_path("claude", session)
        if self.transcript is not None:
            files = [self.transcript, *sorted((self.transcript.parent / self.transcript.stem / "subagents").glob("*.jsonl"))]
            return _unique([x for f in files for x in parse_records(self._chunk(f).splitlines(), self.tools)])
        log = Path(d["log_path"]) if d.get("log_path") else None
        return parse_text(self._chunk(log)) if log and log.is_file() else []


def raise_text(denial: dict) -> str:
    return (f"{OUTCOME}: Claude auto mode denied {denial['action']}; reason: {denial['reason']}. "
            "Answer with a narrower path or an approval, or reroute the task.")


def record(con, run: dict, d: dict, denial: dict) -> bool:
    """Raise one denial as a blocker for `d`'s task. True when it is news; a repeat, or a dispatch that no
    longer holds its task, records nothing."""
    task = state.get_task(con, run["id"], d["task_id"]) if d.get("task_id") else None
    if task is None:
        return False
    facts = {"outcome": OUTCOME, "action": denial["action"], "reason": denial["reason"]}
    try:
        submit.check_holder(con, run, task, d, "raise")
        seq, _ = raising.record(con, run, task, d, kind="blocker", text=raise_text(denial), extra=facts,
                                also=(EVENT, f"{task['id']} {OUTCOME}: {denial['action']}: {denial['reason']}", facts))
    except Refused:
        return False
    return seq is not None


def scan(dispatch_id: str, cursor: Cursor) -> int:
    """Read a live Claude executor's new session output and raise each new denial; the number raised."""
    con = db.connect()
    try:
        d = state.get_dispatch(con, dispatch_id)
        if not d or d.get("role") != "executor" or d.get("ended_at") or (d.get("harness") or d.get("adapter_id")) != "claude":
            return 0
        denials = cursor.read(d)
        run = state.get_run(con, d["run_id"]) if denials else None
        return sum(record(con, run, d, x) for x in denials) if run else 0
    finally:
        con.close()
