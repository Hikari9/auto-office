"""office prompt: send a live Herdr agent a message and confirm it was submitted.

Use this, never `herdr pane run` or `pane send-text`, to reach a worker or
reviewer by hand. `pane run` writes the text and its Enter in one chunk, and
Claude's composer takes that Enter as part of the paste: the text stays typed,
unsubmitted. `herdr agent prompt` (which Office sends) pauses before the Enter,
and Office checks the prompt landed and presses Enter for one left in the
composer, never sending the text twice.
"""
from __future__ import annotations

from office import amend, db, dispatch, gates, state
from office.result import Result
from office.state import Refused, Usage


def _resolve(con, run: dict, target: str) -> dict:
    if target[:1].upper() == "D":
        d = state.get_dispatch(con, target[0].upper() + target[1:])
        if d is None or d.get("run_id") != run["id"]:
            raise Refused("no-dispatch", f"{target} is not a dispatch of this run", scope=target)
        return d
    task = state.get_task(con, run["id"], target.upper())
    if task is None:
        raise Refused("no-task", f"{target} is not a task of this run", scope=target)
    if not task.get("current_dispatch_id"):
        raise Refused("no-dispatch", f"{task['id']} has no dispatch", scope=task["id"],
                      next_step=f"office dispatch {task['id']}")
    return state.get_dispatch(con, task["current_dispatch_id"])


def _queue(con, run: dict, d: dict, who: str, text: str) -> Result:
    """A headless worker has no pane to type into: queue the message so it rides the
    worker's next `office` command response, the way an amendment delivery does. It is
    not a plan change and carries no ack (#445)."""
    if not gates.worker_live(con, d["id"]):
        raise Refused("dispatch-ended", f"{d['id']} ({who}) is not running; nothing would read a queued message",
                      scope=who, next_step="office status")
    with db.transaction(con, run["id"]):
        state.emit(con, run, amend.MESSAGE_KIND, f"{who} {d['id']}: orchestrator message queued", audience="runtime",
                   task_id=d.get("task_id"), dispatch_id=d["id"], payload={"text": text})
    return Result(lines=[f"queued: {d['id']} runs headless; it sees this on its next office command"],
                  next="office status")


def prompt(con, run: dict, target: str | None, text: str) -> Result:
    if not target or not text.strip():
        raise Usage("prompt-usage", "name the task or dispatch and the message",
                    next_step='office prompt <task|dispatch> -- "<message>"')
    d = _resolve(con, run, target)
    who = d.get("task_id") or d["id"]
    if d.get("launcher") in dispatch.PROCESS_LAUNCHERS and d.get("task_id") and d.get("role") == "executor":
        return _queue(con, run, d, who, text)
    if d.get("launcher") == "hc":
        # An hc terminal hosts the headless supervisor: there is no composer to type into, and hc send would
        # race the harness. A reviewer reads nothing after launch; rerun it with what it should know.
        raise Refused("no-pane", f"{d['id']} ({who}) runs headless in hc terminal {d.get('pane_id') or '?'}; "
                      "only a running executor takes queued messages", scope=who,
                      next_step=f"hc read {d.get('pane_id')} to watch it, or office rerun {who}" if d.get("pane_id") else "office status")
    if d.get("launcher") != "herdr" or not d.get("pane_id"):
        raise Refused("no-pane", f"{d['id']} ({who}) has no Herdr pane to prompt", scope=who)
    # Ask herdr, not the dispatch row: a reviewer that settled without a reply
    # is recorded as exited while its agent still waits in the pane for this.
    if not gates._agent_alive(dispatch.herdr_agent_name(d["id"])):
        nxt = "office status"
        if d.get("task_id") and d.get("role") == "executor":
            # Status derives recovery from the current task, route and adapter.
            # An old pane must never direct a revoke of its replacement worker.
            task = state.get_task(con, run["id"], d["task_id"])
            if (task and task.get("current_dispatch_id") == d["id"]
                    and task["status"] not in ("accepted", "cancelled")
                    and not d.get("ended_at") and gates.worker_live(con, d["id"])):
                nxt = f"office revoke {who}, then office status"
        raise Refused("dispatch-ended", f"{d['id']} ({who}) has no live agent; nothing is listening in its pane",
                      scope=who, next_step=nxt)
    try:
        with dispatch.fenced_pane(run, d) as pane:
            got = dispatch.submit_prompt(pane, text, pane=pane)
        seen = dispatch.reported_identity(*dispatch.pane_snapshot(pane, dispatch.herdr_agent_name(d["id"])))
    except dispatch.PaneMismatch as exc:
        raise Refused("pane-mismatch", f"{exc}; refusing to send the prompt", scope=who,
                      next_step=f"office inspect task {who}, then office revoke {who} if the pane is misassigned") from None
    # Herdr relays what the pane's shell reports: never echo its control sequences.
    where = (f"pane {pane}: herdr reports cwd {dispatch._identity_line(seen['cwd'] or 'none')}, "
             f"agent {dispatch._identity_line(seen['agent'] or 'none')}; "
             f"recorded worktree {d.get('worktree') or 'none'}")
    outcome = {"landed": "landed", "held": "typed but unsubmitted"}.get(got, "sent, not confirmed")
    with db.transaction(con, run["id"]):
        state.emit(con, run, "prompt", f"{who} {d['id']}: orchestrator prompt {outcome}", audience="runtime",
                   task_id=d.get("task_id"), dispatch_id=d["id"], payload={"text": text[:500], "outcome": got})
    if got == "held":
        raise Refused("prompt-held", f"the prompt is typed but unsubmitted in pane {pane} after Office's Enters",
                      scope=who, next_step=f"herdr pane send-keys {pane} Enter (never send the text again)")
    if got == "landed":
        return Result(lines=[f"{who} {d['id']}: prompt landed in {where}"], next="office status")
    return Result(lines=[f"{who} {d['id']}: prompt sent to {where}; no landed signal and nothing left in the "
                         "composer (a busy agent may have queued it)"],
                  next=f"herdr pane read {pane}, then office status")
