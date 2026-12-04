"""hc (herdr-core) unit checks with fake hc and herdr-app binaries: the inherited herdr pane identity, the tab a
dispatch joins. No hc core, herdr or model is called."""
from __future__ import annotations

import json
import os
import sys

import pytest


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Fake `hc` and `herdr-app` first on PATH. `hc get` answers from fake.terminals; every call is counted."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state.json"

    class Fake:
        terminals: dict = {}
        listing = None  # herdr-app ls output: dict, raw str, or None for a closed window

        def save(self):
            state.write_text(json.dumps({"terminals": self.terminals, "listing": self.listing, "calls": self.calls()}))

        def calls(self):
            return json.loads(state.read_text())["calls"] if state.exists() else []

    f = Fake()
    f.save()
    (bin_dir / "hc").write_text(f"""#!{sys.executable}
import json, sys
s = json.load(open({str(state)!r}))
s["calls"].append(sys.argv[1:])
json.dump(s, open({str(state)!r}, "w"))
t = s["terminals"].get(sys.argv[2]) if sys.argv[1:2] == ["get"] else None
if t is None:
    sys.exit(1)
print(json.dumps(t))
""")
    (bin_dir / "herdr-app").write_text(f"""#!{sys.executable}
import json, sys
s = json.load(open({str(state)!r}))
if s["listing"] is None:
    sys.exit(1)
print(s["listing"] if isinstance(s["listing"], str) else json.dumps(s["listing"]))
""")
    for exe in bin_dir.iterdir():
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    for key in [k for k in os.environ if k.startswith(("HERDR_", "HC_", "OFFICE_STALE", "OFFICE_HC_"))]:
        monkeypatch.delenv(key, raising=False)
    for key, value in {"HC_TERMINAL_ID": "t3", "HERDR_ENV": "1", "HERDR_PANE_ID": "wYT:p1",
                       "HERDR_WORKSPACE_ID": "wYT", "HERDR_TAB_ID": "wYT:t1"}.items():
        monkeypatch.setenv(key, value)
    for key in ("OFFICE_STALE_HERDR_PANE", "OFFICE_HC_HERDR_CHECKED"):
        monkeypatch.setenv(key, "x")
        monkeypatch.delenv(key)  # registered, so whatever the test sets is undone
    return f


def _terminal(fake, pid, state="live", labels=None):
    fake.terminals = {"t3": {"address": "t3", "state": state, "pid": pid, "labels": {"herdr.space": "sp1"} if labels is None else labels}}
    fake.save()


def test_own_hc_terminal_drops_the_inherited_herdr_pane_once(fake):
    from office import hc
    _terminal(fake, os.getpid())
    assert hc.drop_stale_herdr_env() == "wYT:p1"
    assert not any(k in os.environ for k in hc.HERDR_PANE_VARS)
    assert os.environ[hc.STALE_HERDR_PANE] == "wYT:p1"
    asked = len(fake.calls())
    os.environ["HERDR_PANE_ID"] = "wYT:p1"
    assert hc.drop_stale_herdr_env() is None and len(fake.calls()) == asked  # settled: not asked again


@pytest.mark.parametrize("pid,state", [(999_999_999, "live"), (None, "live"), ("own", "finished")])
def test_herdr_pane_is_kept_when_the_hc_terminal_is_not_this_process(fake, pid, state):
    from office import hc
    _terminal(fake, os.getpid() if pid == "own" else pid, state)
    assert hc.drop_stale_herdr_env() is None
    assert os.environ["HERDR_PANE_ID"] == "wYT:p1"


def test_herdr_pane_is_kept_and_rechecked_when_hc_cannot_answer(fake):
    from office import hc
    fake.terminals = {}
    fake.save()
    assert hc.drop_stale_herdr_env() is None
    assert os.environ["HERDR_PANE_ID"] == "wYT:p1" and hc.HERDR_CHECKED not in os.environ


def test_cli_entry_drops_the_inherited_herdr_pane(fake, capsys):
    from office import cli
    _terminal(fake, os.getpid())
    assert cli.main(["--version"]) == 0
    assert "HERDR_PANE_ID" not in os.environ and "HERDR_ENV" not in os.environ


def test_placement_adds_the_tab_the_window_shows_the_terminal_in(fake):
    from office import hc
    _terminal(fake, 1)
    fake.listing = {"spaces": [{"id": "sp1", "tabs": [{"id": "tb-x", "terminals": [{"terminal": "t9"}]},
                                                      {"id": "tb-orch", "terminals": [{"terminal": "t3"}]}]}]}
    fake.save()
    assert hc.placement("t3") == {"herdr.space": "sp1", "herdr.tab": "tb-orch"}


def test_placement_uses_the_adopted_tab_with_no_window_and_keeps_an_own_label(fake):
    from office import hc
    _terminal(fake, 1)
    assert hc.placement("t3") == {"herdr.space": "sp1", "herdr.tab": "adopt:tb:t3"}
    _terminal(fake, 1, labels={"herdr.space": "sp1", "herdr.tab": "tb-own"})
    assert hc.placement("t3") == {"herdr.space": "sp1", "herdr.tab": "tb-own"}


@pytest.mark.parametrize("listing", [{"spaces": [{"id": "sp1", "tabs": [{"id": "tb-x", "terminals": [{"terminal": "t9"}]}]}]},
                                     "not json", {"spaces": ["x"]}, {"spaces": [{"tabs": [{"terminals": "t3"}]}]}])
def test_placement_guesses_no_tab_when_the_window_does_not_list_the_terminal(fake, listing):
    from office import hc
    _terminal(fake, 1)
    fake.listing = listing
    fake.save()
    assert hc.placement("t3") == {"herdr.space": "sp1"}


def test_placement_without_a_space_asks_no_window(fake):
    from office import hc
    _terminal(fake, 1, labels={})
    assert hc.placement("t3") == {}
