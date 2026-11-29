"""Claude Code auto-mode classifier denials in a Claude executor's session (claude.executor_permission_mode auto).

With `--permission-mode auto` Claude Code's classifier reviews each tool call and may deny one. The executor
sees the denial as the tool's result and may carry on, retry another way or stop, and before this nobody
else heard. Office reads the session transcript the executor writes (headless and pane alike, since Office
assigns the session id) and turns each denial into the `blocked-by-classifier` outcome: an
`executor.classifier_denied` event plus an `office raise --kind blocker` raise naming the task, the denied
action and the reason, so the orchestrator is woken (status blocker line, `office wait` exit 5, root wake)
and can answer, approve a narrower path or reroute.

Only an actual denial counts: an error tool result that starts with Claude Code's denial sentence. A "gave no
verdict" result (a transient classifier failure), ordinary tool output and prose that quotes the sentence are
not denials. A denial is raised once while its raise is open; the same denial after the raise was answered or
closed is news again. Denials written before this dispatch started (a resumed session's history) are skipped.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from office import ctx_alert, db, raising, state, submit
from office.state import Refused
from office.web.activity import MASK, redact_text, redact_value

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
_RETRY = "task-paused"  # the orchestrator holds the task: raise the denial once it is released
# Names that mark a credential. A word must be a whole hyphen- or underscore-separated part of the name, so
# X-Auth-Token and --with-token match but --author and --signoff do not.
_WORDS = r"password|passwd|pass|pwd|token|secret|api[_-]?key|access[_-]?key|private[_-]?key|credentials?|auth|authorization"
_KEY_WORDS = _WORDS + r"|cookie|session|jwt|sig|signature"


def _named(words: str) -> str:
    return rf"((?:[A-Za-z0-9]+[_-])*(?:{words})(?:[_-][A-Za-z0-9]+)*)"


_FLAG_VALUE = re.compile(rf"(?i)(?<![\w-])(--?){_named(_WORDS)}(\s+)(\"[^\"]*\"|'[^']*'|[^\s-]\S*)")  # --password x
_HEADER = re.compile(rf"(?i)(?<![\w-]){_named(_KEY_WORDS)}(\s*:\s*)([^\"'\n]+?)(?=[\"']|\s+-|$)")  # X-Auth-Token: x
_ASSIGN = re.compile(rf"(?i)(?<![\w-]){_named(_KEY_WORDS)}(=)([^\s&\"';,]+)")  # ?auth=x&sig=y, password=x
_USERPASS = re.compile(r"(?<!\S)(-u|--user|--proxy-user)(\s+)(\"[^\"]*:[^\"]*\"|'[^']*:[^']*'|[^\s:]+:\S+)")  # curl -u a:b
_MYSQL_PASSWORD = re.compile(r"(?<!\S)(-p)(\S+)")  # mysql -pSECRET (only in a mysql-family command)
_MYSQL = re.compile(r"\b(?:mysql|mysqldump|mysqladmin|mariadb)\b")


def redact(text: str) -> str:
    """`text` with credentials masked before it is stored in runs.db or shown in status and wakes: the shared web
    redactor (Authorization and bearer values, NAME=value secrets, token shapes, URL userinfo), Office's launch
    receipt token shapes (JWTs, glpat-, ...), and the value of a secret-named flag, header or query parameter, a
    curl -u user:password and a mysql -p<password>."""
    keep = lambda m: m.group(1) + m.group(2) + MASK  # noqa: E731
    text = _FLAG_VALUE.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + MASK, text)
    text = _USERPASS.sub(keep, _ASSIGN.sub(keep, _HEADER.sub(keep, text)))
    if _MYSQL.search(text):
        text = _MYSQL_PASSWORD.sub(lambda m: m.group(1) + MASK, text)
    from office.dispatch import _SECRET_VALUE
    return redact_text(_SECRET_VALUE.sub(MASK, text), home="", cap=10_000)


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
    return raising._shown(redact(reason), MAX_REASON) if reason else "no reason given"


def action_text(name: str | None, tool_input: object) -> str:
    """`<tool>: <what it was asked to do>` (a Bash command, a file path, ...), clipped for one status line."""
    name = str(name or "an unrecorded tool call")
    if isinstance(tool_input, dict) and tool_input:
        what = next((v for k in _INPUT_KEYS if isinstance(v := tool_input.get(k), str) and v.strip()), None)
        text = f"{name}: {what if what is not None else json.dumps(redact_value(tool_input, home=''), sort_keys=True)}"
        return raising._shown(redact(text), MAX_ACTION)
    return raising._shown(redact(name), MAX_ACTION)


def _when(value: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return when.replace(tzinfo=timezone.utc) if when and when.tzinfo is None else when


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _unique(found: list[dict]) -> list[dict]:
    """One entry per (action, reason), carrying its latest time."""
    out: dict[tuple, dict] = {}
    for f in found:
        out.pop((f["action"], f["reason"]), None)
        out[(f["action"], f["reason"])] = f
    return list(out.values())


def parse_records(lines: Iterable[str], tools: dict | None = None) -> list[dict]:
    """Denials in Claude JSONL records: the session transcript, or `--output-format stream-json` output (same
    message shape). `tools` maps tool_use id -> (name, input) across calls, so a denial whose tool call was
    read in an earlier chunk still names its action. `at` is the record's timestamp (None when it has none)."""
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
            elif (block.get("type") == "tool_result" and block.get("is_error") is True
                  and (reason := denial_reason(_result_text(block.get("content"))))):
                name, tool_input = tools.get(block.get("tool_use_id"), (None, None))
                found.append({"action": action_text(name, tool_input), "reason": reason, "at": row.get("timestamp")})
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
        header = next((m for prev in reversed(lines[max(0, i - 8):i]) if (m := _TOOL_LINE.match(prev))), None)
        action = action_text(header.group(1), {"command": header.group(2)} if header.group(2) else None) if header \
            else action_text(None, None)
        found.append({"action": action, "reason": denial_reason(" ".join(block)), "at": None})
    return _unique(found)


@dataclass
class Cursor:
    """What one executor's monitor has read so far: byte offsets per file, the tool calls seen, and denials
    read but not yet raised (their task was held by the orchestrator, or the write failed)."""
    offsets: dict[str, int] = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    transcript: Path | None = None
    pending: list[dict] = field(default_factory=list)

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
        transcript found yet) the dispatch's headless log."""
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


def _repeat(con, run: dict, d: dict, text: str, at: datetime | None) -> bool:
    """True when this dispatch already raised `text` and the denial is not newer news: that raise is still open,
    or the denial predates its answer or close (a reread after a restart). Without a time, any earlier raise holds."""
    key = raising.dedup_key("blocker", text)
    prior = [r for r in raising.history(con, run["id"], dispatch_id=d["id"]) if r["dedup"] == key and r["kind"] == "blocker"]
    if not prior:
        return False
    last = prior[-1]
    if raising.status(con, last) is None:
        return True
    ended = _when(last.get("answered_at"))
    return at is None or ended is None or at <= ended


def record(con, run: dict, d: dict, denial: dict) -> bool | None:
    """Raise one denial as a blocker for `d`'s task. True when raised; False for a repeat, a denial from before
    this dispatch started, or a dispatch that no longer holds its task; None to retry later (the orchestrator
    holds the task)."""
    task = state.get_task(con, run["id"], d["task_id"]) if d.get("task_id") else None
    at, started = _when(denial.get("at")), _when(d.get("started_at"))
    if task is None or (at and started and at < started):
        return False
    text = raise_text(denial)
    if _repeat(con, run, d, text, at):
        return False
    facts = {"outcome": OUTCOME, "action": denial["action"], "reason": denial["reason"]}
    try:
        submit.check_holder(con, run, task, d, "raise")
        seq, _ = raising.record(con, run, task, d, kind="blocker", text=text, extra=facts, dedup=False,
                                also=(EVENT, f"{task['id']} {OUTCOME}: {denial['action']}: {denial['reason']}", facts))
    except Refused as exc:
        return None if exc.category == _RETRY else False
    return seq is not None


def scan(dispatch_id: str, cursor: Cursor) -> int:
    """Read a live Claude executor's new session output and raise each new denial; the number raised. A denial
    whose raise could not be written stays on the cursor for the next poll."""
    con = db.connect()
    try:
        d = state.get_dispatch(con, dispatch_id)
        if not d or d.get("role") != "executor" or d.get("ended_at") or (d.get("harness") or d.get("adapter_id")) != "claude":
            return 0
        todo, cursor.pending = _unique(cursor.pending + cursor.read(d)), []
        run = state.get_run(con, d["run_id"]) if todo else None
        raised = 0
        for i, denial in enumerate(todo if run else []):
            try:
                outcome = record(con, run, d, denial)
            except Exception:
                cursor.pending += todo[i:]
                raise
            if outcome is None:
                cursor.pending.append(denial)
            raised += bool(outcome)
        return raised
    finally:
        con.close()
