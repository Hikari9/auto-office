# Herdr or herdr-core: detecting the host and the commands for each

Two hosts exist. Herdr (the TUI multiplexer, `herdr` CLI) runs agents in panes. herdr-core (`hc` CLI, shown by the Herdr desktop app `herdr-app`) runs them in terminals. Check which one this agent is in before any control command:

```bash
if [ -n "${HC_TERMINAL_ID:-}" ] && command -v hc >/dev/null \
   && ! { [ -n "${HERDR_PANE_ID:-}" ] && herdr pane get "$HERDR_PANE_ID" >/dev/null 2>&1; }; then
  echo hc       # an hc terminal: HC_TERMINAL_ID is its address (t45), not a pane id
elif [ "${HERDR_ENV:-}" = 1 ]; then
  echo herdr    # a Herdr pane: HERDR_PANE_ID is the pane
else
  echo none
fi
```

`HERDR_ENV=1` alone does not prove a Herdr pane. An hc core started from a Herdr pane passes that pane's `HERDR_ENV`, `HERDR_PANE_ID`, `HERDR_WORKSPACE_ID` and `HERDR_TAB_ID` to every terminal it opens, and `herdr pane get "$HERDR_PANE_ID"` then answers `pane_not_found`. Treat that as hc. Office does the same check and drops the inherited variables (`office doctor` names the stale pane).

If the check prints `none`, say that you are not running inside Herdr or herdr-core and stop. Do not inspect or control a session from outside it.

| Need | Herdr pane | hc terminal |
|---|---|---|
| Learn the CLI | `herdr --help`, `herdr <group> --help` | `hc --help`, `hc --skill`, `herdr-app --skill` |
| What is open | `herdr pane list`, `herdr agent list` | `hc ls` (`--all` for finished), `herdr-app ls` for spaces, tabs and panes |
| Start an agent or command | `herdr agent start`, `herdr pane run` | `hc run --bg --name <n> --cwd <dir> --label herdr.space=<sp> --label herdr.tab=<tb> -- /usr/bin/env PATH="$PATH" <argv>` |
| Show it beside you | split the caller's tab (`herdr pane split`) | copy your own `herdr.space` and `herdr.tab` labels (`hc get $HC_TERMINAL_ID`); a terminal with no `herdr.tab` sits in the tab `herdr-app ls` lists for it (`adopt:tb:<address>`), so use that id |
| Read output | `herdr agent read`, `herdr pane read` | `hc read <t>` |
| Send text or keys | `herdr agent prompt`, `herdr pane send-keys` | `hc send <t> <text>`, `hc keys <t> enter` |
| Wait | `herdr agent wait` | `hc wait <t>` |
| Close | `herdr pane close <pane>` | `hc kill <t>` then `hc rm <t>` |

The hc core's own PATH can be minimal, so pass an absolute program or `/usr/bin/env PATH=...`. Codex in hc needs `--no-daemon`. Never stop or restart the person's hc core or `herdr-app` from an agent.
