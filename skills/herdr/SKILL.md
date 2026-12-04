---
name: herdr
description: "Control Herdr, a terminal multiplexer for coding agents. Use only when the user explicitly mentions Herdr or asks to use Herdr to inspect or control panes, tabs, workspaces, commands, or another agent. Do not use merely because a task could benefit from a background terminal, delegation, or parallel work. Also covers herdr-core (hc, the Herdr desktop app's terminal core). Requires HERDR_ENV=1 or HC_TERMINAL_ID."
---

# Herdr

Herdr organizes terminals into workspaces, tabs, and panes, recognizes coding agents running inside panes, and exposes the current session through the `herdr` CLI.

Before any control command, check which host this agent is in (`references/environments.md` explains the check and lists the commands for each):

```bash
if [ -n "${HC_TERMINAL_ID:-}" ] && ! herdr pane get "${HERDR_PANE_ID:-none}" >/dev/null 2>&1; then echo hc
elif [ "${HERDR_ENV:-}" = 1 ]; then echo herdr; else echo none; fi
```

`hc` is a herdr-core terminal: use `hc` and `herdr-app` per the reference (an hc core started from a Herdr pane passes a stale `HERDR_ENV` on, so that alone is no proof). `none`: say so and stop; never control a session from outside it.
When the check prints `herdr`, the `herdr` binary in `PATH` talks to the current session. Use it to inspect neighboring work, create terminal layout, start agents and commands, read output, and wait for state changes.

## Learn the current CLI

The installed binary is the authority for command syntax. Start with:

```bash
herdr --help
```

Then print the relevant command group by running the group without a subcommand:

```bash
herdr agent
herdr pane
herdr workspace
herdr tab
herdr worktree
herdr terminal
herdr notification
herdr integration
herdr session
```

Do not run bare `herdr` for discovery; it launches or attaches the TUI. Do not probe a mutating nested command by omitting arguments. Commands such as `herdr workspace create` are valid with defaults and will execute.

Most control commands return JSON. Read identifiers and state from those responses instead of predicting them.

## Understand layout, panes, and agents

Choose the primitive that matches the job:

- Workspace, tab, and pane topology organize terminal locations.
- Pane commands control raw terminals, shells, tests, servers, input, and output.
- Agent commands control the recognized coding agent currently occupying a pane.

A pane exists whether or not it contains an agent. `agent start` requires an existing available shell pane and never creates, splits, or moves layout. Use pane commands for ordinary processes. Use agent commands when Herdr must validate agent identity or interpret `idle`, `working`, `blocked`, `done`, and `unknown` lifecycle states.

Agent commands accept either a unique live agent name or the pane ID currently hosting that agent. They do not accept terminal IDs or bare agent-kind labels. Names must match `[a-z][a-z0-9_-]{0,31}` and be unique among live agents. A name follows the current pane occupant and is cleared when that agent exits, is released, or is replaced.

`idle` means the agent is ready for input and its tab has been seen in the focused Herdr UI. `done` is the same underlying idle state after unseen background work finishes. Focusing the tab or targeting the pane or agent with a focus command marks it seen. CLI reads do not mark it seen. `blocked` means Herdr recognized an approval or question UI. `unknown` means an agent is present but Herdr cannot classify it confidently; it does not prove completion.

## Use IDs and caller context

Public IDs are opaque stable handles:

- workspace: `w1`
- tab: `w1:t1`
- pane: `w1:p1`

Closed tab and pane IDs are not reused. A pane moved into another workspace receives a new workspace-qualified pane ID. After `pane move`, continue with `.result.move_result.pane.pane_id` or the live agent name. The old value is reported as `.result.move_result.previous_pane_id`; only the moved process's inherited caller context keeps resolving that old ID, so do not use it as a general agent target.

Herdr injects the caller's context into each managed pane:

```bash
printf '%s\n' "$HERDR_WORKSPACE_ID" "$HERDR_TAB_ID" "$HERDR_PANE_ID"
```

Prefer `--current` when a pane command should target the calling pane. Omitting a target may use the UI-focused pane, which can belong to the user or another client.

Discover live state with:

```bash
herdr workspace list
herdr tab list --workspace "$HERDR_WORKSPACE_ID"
herdr pane current --current
herdr pane list --workspace "$HERDR_WORKSPACE_ID"
herdr agent list
```

Creation responses expose the IDs to use next. `workspace create` returns `.result.workspace`, `.result.tab`, and `.result.root_pane`. `tab create` returns `.result.tab` and `.result.root_pane`. `pane split` returns the new pane as `.result.pane`.

## Start and coordinate an agent

Default to a sibling pane in the current tab and the current working directory. Do not create a workspace, tab, worktree, or different cwd unless the user explicitly requests that topology or location.

Honor a direction requested by the user. Otherwise inspect the caller pane:

```bash
herdr pane layout --pane "$HERDR_PANE_ID"
```

Split a wide pane to the right and a narrow or tall pane down. Avoid repeated same-direction splits that create unusably narrow columns or short rows. Keep the user's focus in the calling pane and explicitly preserve the caller's working directory:

```bash
herdr pane split --current --direction right --cwd "$PWD" --no-focus
```

Replace `right` with `down` when appropriate. Read the new pane ID from `.result.pane.pane_id`.

An available shell pane must be at its interactive prompt, with the shell itself in the foreground and no foreground command, editor, or agent running. Start a supported agent in that pane with a useful unique name:

```bash
herdr agent start reviewer --kind codex --pane <returned-pane-id>
```

Use the kind requested by the user. Run `herdr agent` to inspect the installed kind list and options. Pass native agent arguments only after `--`:

```bash
herdr agent start reviewer --kind codex --pane <returned-pane-id> -- <agent-args...>
```

A successful `agent start` returns only after Herdr detects the expected agent in the same pane and considers it ready for interactive input. If the agent is blocked during startup, the command returns `agent_not_ready` immediately but keeps the name available for `agent read` and `agent send-keys`. Wait until the agent becomes idle before prompting it. Startup defaults to a 30-second timeout.

Submit work through the agent surface:

```bash
herdr agent prompt reviewer "Review the current diff and report only actionable findings." --wait --timeout 120000
```

`agent prompt` honors the pane's live bracketed-paste mode and sends text, then an encoded Enter about 300 ms later. Send text to an agent only this way. `pane run` and `pane send-text` write the text and its Enter in one chunk, and Claude's composer takes that Enter as part of the paste: the prompt stays typed but unsubmitted. A prompt left in the composer needs `herdr pane send-keys <pane> Enter`, never the text again. Inside an Office run, use `office prompt <task|dispatch> -- "<message>"`, which confirms the prompt landed. Before sending, it checks that Herdr's reported cwd, agent, and session for the pane are the dispatch's own and refuses a `pane-mismatch` otherwise. A pane Herdr cannot describe, or whose agent record (`agent get`: name, pane, kind) does not tie it to this dispatch, is refused too, never assumed to be right, and its result names the cwd and agent Herdr reports next to the recorded worktree. It rejects an agent already waiting at an approval or question dialog with `agent_blocked` before sending any input. Inspect the blocked UI. In an Office run, `office wait` reports it as a `question:` line (exit 5): answer it with `office answer` on your own judgement for planning, scope, ordering, or test detail, and ask the user only when it hints at a user decision (requirements, authority, irreversible or external action). For normal agent work, `--wait` is enough: it waits for the first settled `idle`, `done`, or `blocked` state. Do not repeat those defaults with `--until`.

A prompt sent from a non-working state must produce an observed lifecycle change within five seconds. Otherwise Herdr returns `agent_prompt_stalled` instead of waiting indefinitely. This wait tracks lifecycle state, not an individual turn; if the agent is already working, completion of the active turn may satisfy it.

Use `--until` only for a state-specific workflow, such as waiting for an already-running agent to request input:

```bash
herdr agent wait reviewer --until blocked --timeout 120000
```

Without `--until`, standalone `agent wait` uses the same settled-state defaults as `agent prompt --wait`.

Use logical keys for interactive agent UI controls:

```bash
herdr agent send-keys reviewer esc
herdr agent send-keys reviewer ctrl+c
```

Herdr validates all keys before writing any bytes. Read the result through the resolved agent:

```bash
herdr agent get reviewer
herdr agent read reviewer --source recent-unwrapped --lines 120
```

If a wait fails or returns `blocked`, inspect `agent get` and `agent read` before deciding what input to send. Use the pane surface only when raw terminal control is intentional.

## Run an ordinary command in another pane

Create a sibling pane with the same `herdr pane split --current --direction <right|down> --cwd "$PWD" --no-focus` command shown above, which preserves the caller's working directory and focus.

Read the new pane ID from `.result.pane.pane_id`, then run and inspect the command:

```bash
herdr pane run <returned-pane-id> "just test"
herdr pane wait-output <returned-pane-id> --match "test result" --timeout 120000
herdr pane read <returned-pane-id> --source recent-unwrapped --lines 120
```

`pane run` atomically sends command text and Enter. It is for shells only; never use it on an agent pane (see `agent prompt` above). A newly split pane can draw its prompt before the shell reads input (zsh with an instant prompt), and a `pane run` sent then is dropped or left typed. Make the command's effect checkable (touch a marker file), and if it never appears, send `ctrl+u` (clears the line; `C-c` would interrupt a shell still sourcing its rc file) and run it again. `pane wait-output` searches the selected snapshot immediately, so output that already exists can match. Use `--match <text>` for a literal substring or `--regex <pattern>` for a Rust regular expression. Omitting `--timeout` allows an indefinite wait.

Use the read source that matches the task:

- `visible`: the currently rendered viewport.
- `recent`: recent rendered output, including soft wraps.
- `recent-unwrapped`: recent output with soft wraps joined; prefer it for logs and transcripts.
- `detection`: the plain-text bottom-buffer snapshot used for agent detection.

Use `--format ansi` when colors and terminal styling are evidence. Otherwise use text.

`--lines` asks Herdr for more rows from the pane's available screen and host scrollback. If increasing it does not reveal more of a completed response, the pane is probably running the agent on the terminal's alternate screen. Rows that leave the alternate screen do not enter Herdr's host scrollback, so a larger line count cannot recover them.

After that failed read, ask the agent to write its complete response as Markdown in the run's temporary directory (`<state_dir>/tmp/`, avoiding system `/tmp`) and reply only with the file path, then read the file directly. Use this only as a fallback; do not request file output in the initial prompt.

## Track what you spawn, and close it when it's done

A dispatch is finished when its pane is gone, not when its result is read. Record every pane you spawn in the shared pane
ledger in the same step as `agent start`. This skill owns recording, because recording happens at dispatch:

```bash
<this skill's directory>/scripts/herdr-ledger.mjs add \
  --pane <pane-id> --agent <name> --kind <kind> --session <session_id> [--run <run-id>] \
  [--note "<what> PR#<n>"]
```

Label every pane right after the split (Office dispatches do this as `<task> <role> PR#<n> <short id>`). For ad-hoc agents, put
the work and the PR or issue number in the label and the ledger `--note`, most identifying part first, under about 40 characters:

```bash
herdr pane rename <pane> "<what> PR#<n>"   # e.g. "fix login PR#261" or "triage issue#88"
```

If the PR is opened after the pane starts, rename the pane again once the number is known.

It defaults to `$HERDR_LEDGER`, else `$OFFICE_STATE_DIR/panes.jsonl` (the pane ledger that
`scripts/hooks/close_finished_panes.mjs` sweeps): one per office run, in that run's state directory, so a sweep never reasons
about another run's panes. With no run state directory set the script exits rather than guessing. `session_id` is the resume
handle after the pane closes; capture it here.

A brief for a dispatch that edits files should tell the agent to commit locally to its own dispatch branch (never push) right before its final report, so the work survives a later orchestrator mistake instead of depending on staying uncommitted and lucky — the orchestrator still owns final authorship and may amend/squash that commit. Every brief should also ask for one line back before that agent's final turn ends:

```bash
<the herdr skill's directory>/scripts/herdr-ledger.mjs update \
  --pane "$HERDR_PANE_ID" --status done --suggestion closeable|reusable|compactable
```

`closeable`: nothing about this agent needs to persist. `reusable`: its session is worth resuming as-is. `compactable`:
resumable but compact first. Treat a self-report as a candidate, never proof.

To reclaim finished panes, load the `herdr-close-panes` skill and run its sweep. It closes only panes this same pane spawned
(via the ledger's `orchestrator_pane_id`), cross-checks liveness before closing, and reports survivors flagged `reusable` or
`compactable` instead of closing them.

## Safety and coordination rules

- Use `--no-focus` for background work unless the user asked to switch context.
- Use `--current`, an explicit pane ID, or a unique agent name. Do not rely on another client's focused pane.
- Parse IDs from JSON responses. Do not derive them from sidebar order or examples.
- Do not close workspaces, tabs, panes, or sessions you did not create unless the user explicitly asked.
- Close panes by the ids Office or the ledger names, never by matching screen text: the orchestrator's
  own scrollback contains the same words ("Trust this folder") and a text match closes it. Never close
  `$HERDR_PANE_ID`, your own pane.
- Never run `herdr server stop` from an active session unless the user explicitly intends to stop the server and its pane processes.
- Never kill the main Herdr process. Use named test sessions for experiments that need an isolated server.
- CLI server errors are JSON on stderr with exit status 1. CLI syntax errors exit with status 2.

## Observed 2026-09-20: dispatch traps
- `herdr agent prompt <agent> "$(cat long-brief.md)"` returned `{"err":null}` with the agent still `idle` and an empty composer: a multi-paragraph brief pasted as the prompt argument did not land at all. Send a one-line pointer instead ("Read and carry out the brief at <abs path> exactly ...") and keep the brief on disk in the run's `tmp/`. Confirm with `agent get` reporting `working` (codex) or pane output (agy) before counting the dispatch as in flight. Note `herdr agent prompt --timeout` is rejected without `--wait`.
- For a pane-hosted agent the user can watch, start it with `herdr agent start <name> --kind <kind> --pane <id> -- <native args>` and then prompt it; add the ledger row yourself with `scripts/herdr-ledger.mjs add`. Also, for codex panes, read-only reviewers, and hand-recorded ledger rows: see `references/codex-pane-traps.md` (never send `esc` to a working codex pane; a row without `dispatch_id` is never auto-closed; a codex "Trust this folder?" dialog eats the brief, so pre-trust the cwd and judge landing by pane or transcript, never `agent_status`). Shell and startup traps (a new pane dropping the first `pane run`, kitty keyboard flags a crashed TUI leaves behind, zsh word-splitting, Claude external-import prompt, ledger `closed`): `references/shell-startup-traps.md`.

## Compact-then-queue reuse
Reusing an executor or plan_reviewer over the 272,000-token threshold: send `agent prompt <target> /compact`, then immediately queue the next brief pointer to that same target — back to back, no `--wait`, no poll for compaction to finish. Still confirm each prompt landed (per the dispatch trap above, `{"err":null}` can leave the composer empty): the pane shows `/compact` running and the brief queued. That is a delivery check, not a wait for compaction. The decision is `compact_then_queue` above the threshold and `normal_reuse` below it; run the compact first, then the queued pointer.

## Office launcher backends: herdr and herdr-core

Auto Office detects both, with the check above. Inside Herdr (`HERDR_ENV=1` and a pane herdr knows) it launches agents in panes as above and wins when both are usable. Inside herdr-core (`HC_TERMINAL_ID` set, `hc` on PATH; `hc --skill` is its manual) it hosts each dispatch's headless supervisor in an hc terminal labelled `office.run`, `office.dispatch`, `herdr.title`, your `herdr.space` and your `herdr.tab` (the tab `herdr-app` shows you in when your terminal has no such label), so it opens as a split beside you and parallel dispatches add further splits to the same tab. The hc terminal drops any inherited herdr pane identity before the supervisor starts. Same lifecycle either way: dispatch as above; root wake uses the Herdr notifier in a pane and the Claude Stop hook in an hc terminal (`office status` prints `wake:`); `office prompt` types into a Herdr pane and queues for an hc-hosted executor (it reads the message on its next office command); close removes the run's panes or its `office.run`-labelled hc terminals and nothing else. launched with an explicit PATH (the core's is minimal; `hc server restart --fresh` from a normal terminal fixes it, never from an agent). Close only terminals labelled for the run; `office doctor` reports hc. The backend is decided per run by the orchestrator's own terminal, recorded in the run's `launcher.json`: agents and the office commands they run (a worker's submit, a supervisor's relaunch) follow that record, never their own terminal, so a herdr orchestrator's reviews split beside it in herdr even when a worker ran in hc. `OFFICE_LAUNCHER=herdr|hc` applies only when the orchestrator's terminal names neither.
