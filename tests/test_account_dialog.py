"""#1483: Office accepts Claude Code's account-switch dialog on its panes.

Rico, 2026-12-05: "Always accept switching accounts permanently." and "let orchestrator allow the account
changes for session switches too please." After a cswap, a Claude pane opens on "This session belongs to
another account" (Exit / Use current account / Copy to <account> and continue); Copy opens a confirm screen
(Go Back / Copy). Office answers Copy by label, never presses Enter on Exit, Go Back or Use current account,
and sends a prompt the dialog swallowed exactly once more.

Office modules are imported inside the tests so a scratch revert of the source still collects this file.
"""
from __future__ import annotations

import contextlib

import pytest
from hypothesis import given, strategies as st

EMAIL = "work@x.com"
EXIT, CURRENT, COPY = "Exit Claude Code", "Use current account", f"Copy to {EMAIL} and continue"
NEVER = ("Exit", "Go Back", "Use current account")
POINTER = "Read and carry out the brief at /tmp/run/brief.md exactly. When the work is complete, run: office submit"
IDLE = "● ready\n\n> \n  ? for shortcuts   ctx: 12k\n"
BUSY = "● Reading the brief\n\n✻ Harmonizing… (3s · esc to interrupt)\n"
NOTICE = ("This session belongs to another account, so nothing was sent. "
          "Send a message to choose which account to use.")


def menu(labels, cursor, head="This session belongs to another account"):
    rows = [head, ""]
    for i, label in enumerate(labels):
        rows.append(f" {'❯' if i == cursor else ' '} {i + 1}. {label}")
    return "\n".join(rows)


def account(cursor=0, labels=(EXIT, CURRENT, COPY)):
    return menu(labels, cursor)


def confirm(cursor=0):
    return menu(("Go Back", "Copy"), cursor,
                head=f"Copy this session to {EMAIL}? It shares its history with that account.")


# ------------------------------------------------------------------ classify

def test_cursor_on_exit_moves_down_twice_onto_copy():
    from office import account_dialog
    got = account_dialog.classify(account(0))
    assert got.step == "account" and got.keys == ("down", "down", "Enter") and got.label == COPY


def test_cursor_already_on_copy_presses_enter_only():
    from office import account_dialog
    assert account_dialog.classify(account(2)).keys == ("Enter",)


def test_cursor_on_use_current_moves_down_once():
    from office import account_dialog
    assert account_dialog.classify(account(1)).keys == ("down", "Enter")


def test_an_always_or_permanent_option_is_preferred_over_copy():
    from office import account_dialog
    for always in (f"Always copy to {EMAIL}", f"Copy to {EMAIL} permanently"):
        got = account_dialog.classify(account(0, (EXIT, CURRENT, COPY, always)))
        assert got.label == always and got.keys == ("down",) * 3 + ("Enter",)
    # "always" on a declining option is never the pick
    got = account_dialog.classify(account(0, (EXIT, "Always use current account", COPY)))
    assert got.label == COPY


def test_confirm_screen_with_cursor_on_go_back_moves_down_onto_copy():
    from office import account_dialog
    got = account_dialog.classify(confirm(0))
    assert got.step == "confirm" and got.keys == ("down", "Enter") and got.label == "Copy"


def test_confirm_screen_is_tested_before_the_account_menu():
    """The confirm screen names the account too, and the account heading may still be above it."""
    from office import account_dialog
    got = account_dialog.classify(account(2) + "\n" + confirm(0))
    assert got.step == "confirm" and got.label == "Copy"
    same_line = f"This session belongs to another account. Copy this session to {EMAIL}?\n ❯ 1. Go Back\n   2. Copy"
    assert account_dialog.classify(same_line).step == "confirm"


def test_an_unknown_layout_is_not_answered():
    from office import account_dialog
    assert account_dialog.classify(account(0, (EXIT, CURRENT, "Switch accounts"))) is None
    assert account_dialog.classify(confirm(0).replace("2. Copy", "2. Proceed")) is None


def test_no_cursor_is_not_answered():
    from office import account_dialog
    assert account_dialog.classify(account(0).replace("❯", " ")) is None


def test_the_nothing_sent_notice_is_its_own_step():
    from office import account_dialog
    got = account_dialog.classify(IDLE + NOTICE + "\n")
    assert got.step == "nothing-sent" and got.keys == () and not got.menu
    assert account_dialog.nothing_sent(NOTICE) and account_dialog.menu(NOTICE) is None


def test_a_dialog_far_up_in_scrollback_is_not_the_screen():
    from office import account_dialog
    later = "\n".join(f"● step {i} done" for i in range(45))
    assert account_dialog.classify(account(0) + "\n" + later) is None
    assert account_dialog.classify(NOTICE + "\n" + "\n".join("x" for _ in range(20))) is None


def test_ansi_is_stripped_before_reading():
    from office import account_dialog
    colored = account(0).replace("❯ 1. Exit", "\x1b[36m❯ 1. Exit\x1b[0m")
    assert account_dialog.classify(colored).keys == ("down", "down", "Enter")


def test_a_numbered_list_in_the_conversation_is_not_the_menu():
    from office import account_dialog
    chat = "1. Read the brief\n2. Run the tests\n3. Submit\n"
    assert account_dialog.classify(chat + account(1)).keys == ("down", "Enter")
    assert account_dialog.classify(chat) is None


@given(st.permutations([EXIT, CURRENT, COPY]), st.integers(min_value=0, max_value=2))
def test_any_order_and_cursor_ends_on_copy(labels, cursor):
    from office import account_dialog
    got = account_dialog.classify(account(cursor, tuple(labels)))
    assert got is not None and got.label == COPY and got.keys[-1] == "Enter"
    moved = cursor + sum(1 if k == "down" else -1 for k in got.keys[:-1])
    assert labels[moved] == COPY


# ------------------------------------------------------------------ a scripted Claude pane

class FakeClaude:
    """A Claude pane on the account dialog. Keys move the cursor; Enter acts on the selected label; a prompt is
    swallowed while the dialog is up (or once, when `swallow` says so) and otherwise makes the pane busy."""

    def __init__(self, screen="account", cursor=0, swallow=None):
        self.screen, self.cursor, self.swallow = screen, cursor, list(swallow or [])
        self.prompts, self.typed, self.entered, self.keys = [], [], [], []

    def labels(self):
        return {"account": (EXIT, CURRENT, COPY), "confirm": ("Go Back", "Copy")}.get(self.screen, ())

    def view(self, *_):
        if self.screen == "account":
            return IDLE + account(self.cursor)
        if self.screen == "confirm":
            return IDLE + confirm(self.cursor)
        return {"idle": IDLE, "notice": IDLE + NOTICE, "busy": BUSY, "exited": "$ "}[self.screen]

    def herdr(self, *args):
        if args[1] == "send-keys":
            key = args[-1]
            self.keys.append(key)
            labels = self.labels()
            if key == "down" and labels:
                self.cursor = min(self.cursor + 1, len(labels) - 1)
            elif key == "up" and labels:
                self.cursor = max(self.cursor - 1, 0)
            elif key == "Enter" and labels:
                chosen = labels[self.cursor]
                self.entered.append(chosen)
                if chosen.startswith(NEVER):
                    self.screen = "exited" if chosen.startswith("Exit") else "idle"
                else:
                    self.screen, self.cursor = ("confirm", 0) if self.screen == "account" else ("idle", 0)
        elif args[:2] == ("agent", "prompt"):
            self.prompts.append(args[-1])
            if self.screen in ("account", "confirm"):
                return
            nxt = self.swallow.pop(0) if self.swallow else None
            self.screen = nxt or "busy"
        elif args[1] == "send-text":
            self.typed.append(args[-1])


@pytest.fixture
def pane(monkeypatch):
    from office import account_dialog, dispatch
    fake = FakeClaude()
    monkeypatch.setenv("OFFICE_HERDR_KEY_DELAY", "0")
    monkeypatch.setenv("OFFICE_HERDR_KEY_SETTLE", "0")
    monkeypatch.setattr(account_dialog.time, "sleep", lambda s: None)
    monkeypatch.setattr(dispatch.time, "sleep", lambda s: None)
    monkeypatch.setattr(dispatch, "_pane_view", lambda name: fake.view())
    monkeypatch.setattr(dispatch, "_pane_visible", lambda p: fake.view())
    monkeypatch.setattr(dispatch, "_herdr_quiet", fake.herdr)
    monkeypatch.setattr(dispatch, "_agent_up", lambda *a, **kw: fake.screen in ("idle", "busy", "notice"))
    monkeypatch.setattr(dispatch, "_herdr_json", lambda args: {"agent": {"status": "idle"}})
    monkeypatch.setattr(dispatch, "_land_timeout", lambda: 0)
    return fake


def _no_bad_enter(fake):
    assert not any(label.startswith(NEVER) for label in fake.entered), fake.entered


def test_answer_walks_the_menu_and_the_confirm_screen(pane):
    from office import account_dialog
    seen = []
    got = account_dialog.answer("w1:p1", pane.view, lambda p, k: pane.herdr("pane", "send-keys", p, k),
                                on_answer=lambda s, lb: seen.append((s, lb)))
    assert got == seen == [("account", COPY), ("confirm", "Copy")]
    assert pane.screen == "idle" and pane.entered == [COPY, "Copy"]
    assert pane.keys == ["down", "down", "Enter", "down", "Enter"]


def test_a_stale_frame_never_confirms(pane):
    """The first frame after a key still shows the old selection: Enter waits for a frame that shows Copy."""
    from office import account_dialog
    frames = iter([account(0), account(0), account(2), account(2), IDLE])
    sent = []
    got = account_dialog.answer("w1:p1", lambda: next(frames, IDLE), lambda p, k: sent.append(k))
    assert got == [("account", COPY)]
    assert sent == ["down", "down", "Enter"], "a frame that predates the keys sends no second set of moves"


def test_a_cursor_that_jumps_between_reads_is_not_confirmed(pane):
    from office import account_dialog
    frames = iter([account(2), account(0)] * 6)
    sent = []
    account_dialog.answer("w1:p1", lambda: next(frames, IDLE), lambda p, k: sent.append(k))
    assert "Enter" not in sent


def test_launch_delivery_answers_the_dialog_then_sends_the_pointer_once(pane):
    from office import dispatch
    recorded = []
    ok = dispatch._deliver_prompt("office-T1", "w1:p1", POINTER, answer_account=True,
                                  on_account=lambda s, lb: recorded.append((s, lb)))
    assert ok and pane.prompts == [POINTER] and pane.typed == []
    assert recorded == [("account", COPY), ("confirm", "Copy")]
    _no_bad_enter(pane)


def test_a_pointer_the_notice_swallowed_is_sent_once_more(pane):
    from office import dispatch
    pane.screen, pane.swallow = "idle", ["notice"]
    assert dispatch._deliver_prompt("office-T1", "w1:p1", POINTER, answer_account=True)
    assert pane.prompts == [POINTER, POINTER] and pane.typed == []


def test_a_menu_that_opens_on_the_pointer_is_answered_and_the_pointer_resent_once(pane):
    from office import dispatch
    pane.screen, pane.swallow = "idle", ["account"]
    recorded = []
    assert dispatch._deliver_prompt("office-T1", "w1:p1", POINTER, answer_account=True,
                                    on_account=lambda s, lb: recorded.append(s))
    assert pane.prompts == [POINTER, POINTER] and recorded == ["account", "confirm"]
    _no_bad_enter(pane)


def test_a_resend_that_is_swallowed_again_is_never_sent_a_third_time(pane):
    from office import dispatch
    pane.screen, pane.swallow = "idle", ["notice", "idle"]
    assert dispatch._deliver_prompt("office-T1", "w1:p1", POINTER, answer_account=True) is False
    assert pane.prompts == [POINTER, POINTER] and pane.typed == []


def test_without_answer_account_the_dialog_is_left_alone(pane):
    """A non-Claude pane: no key is pressed and the screen is reported as held."""
    from office import dispatch
    assert dispatch._startup_screen(pane.view()) == dispatch.ACCOUNT_SCREEN
    assert dispatch._deliver_prompt("office-T1", "w1:p1", POINTER) is False
    assert pane.keys == [] and pane.prompts == []


def test_submit_prompt_answers_an_open_dialog_before_sending(pane):
    from office import dispatch
    recorded = []
    assert dispatch.submit_prompt("root", "wake line", pane="w1:p0",
                                  on_account=lambda s, lb: recorded.append(s)) == "landed"
    assert pane.prompts == ["wake line"] and recorded == ["account", "confirm"]
    _no_bad_enter(pane)


def test_submit_prompt_resends_a_swallowed_line_once_and_audits_through_account_audit(pane):
    from office import dispatch
    pane.screen, pane.swallow = "idle", ["account"]
    recorded = []
    with dispatch.account_audit(lambda s, lb: recorded.append((s, lb))):
        assert dispatch.submit_prompt("root", "wake line", pane="w1:p0") == "landed"
    assert pane.prompts == ["wake line", "wake line"]
    assert recorded == [("account", COPY), ("confirm", "Copy")]


def test_submit_prompt_never_sends_twice_without_the_dialog(pane):
    from office import dispatch
    pane.screen, pane.swallow = "idle", ["idle"]
    assert dispatch.submit_prompt("root", "wake line", pane="w1:p0") == ""
    assert pane.prompts == ["wake line"]


def test_herdr_agent_not_ready_on_the_dialog_comes_up(pane):
    from office import dispatch
    recorded = []
    assert dispatch._answer_startup_account("w1:p1", "office-T1", 1, lambda s, lb: recorded.append(s))
    assert recorded == ["account", "confirm"] and pane.screen == "idle"
    _no_bad_enter(pane)


def test_a_menu_that_keeps_coming_back_ends_at_the_deadline(pane, monkeypatch):
    """Self-review F1: _answer_startup_account must stop at its deadline, not answer a stuck menu for ever."""
    from office import dispatch
    reads = []

    def stuck(_pane):
        reads.append(1)
        if len(reads) > 200:
            raise RuntimeError("the startup account wait never ended")
        return IDLE + account(2)
    monkeypatch.setattr(dispatch, "_pane_visible", stuck)
    assert dispatch._answer_startup_account("w1:p1", "office-T1", 0) is False


def test_startup_hold_answers_the_dialog_instead_of_holding_it(pane, monkeypatch, tmp_path):
    from office import dispatch, startup
    recorded = []
    monkeypatch.setattr(dispatch, "_record_account_answer", lambda run, d, p, s, lb: recorded.append((d["id"], s)))
    monkeypatch.setattr(startup, "_settle_s", lambda: 1.0)

    def no_db():
        raise AssertionError("an answered account dialog is never recorded as a held startup prompt")
    monkeypatch.setattr(startup.db, "connect", no_db)
    got = startup.hold({"id": "r1"}, {"id": "D1", "task_id": "T1", "harness": "claude"}, {}, "w1:p1", "office-T1",
                       "claude", tmp_path)
    assert got == "ready" and recorded == [("D1", "account"), ("D1", "confirm")]
    _no_bad_enter(pane)


def test_root_wake_clears_the_dialog_in_the_root_pane(pane, monkeypatch):
    from office import dispatch, root_wake
    recorded = []
    monkeypatch.setattr(root_wake, "_pane_lock", lambda p: contextlib.nullcontext())
    monkeypatch.setattr(dispatch, "_record_account_answer",
                        lambda run, d, p, s, lb: recorded.append((run["id"], d, p, s, lb)))
    assert root_wake._clear_account_dialog({"id": "r1"}, "w1:p0")
    assert recorded == [("r1", None, "w1:p0", "account", COPY), ("r1", None, "w1:p0", "confirm", "Copy")]
    assert not root_wake._clear_account_dialog({"id": "r1"}, "w1:p0"), "no dialog: nothing to answer"
    _no_bad_enter(pane)


def test_the_audit_event_names_step_label_pane_and_dispatch(monkeypatch):
    from office import db, dispatch, state
    emitted = []

    class Con:
        def close(self):
            pass
    monkeypatch.setattr(db, "connect", lambda: Con())
    monkeypatch.setattr(db, "transaction", lambda con, *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(state, "emit", lambda con, run, kind, summary, **kw: emitted.append((kind, summary, kw)))
    dispatch._record_account_answer({"id": "r1"}, {"id": "D1", "task_id": "T1", "harness": "claude"},
                                    "w1:p2", "account", COPY)
    kind, summary, kw = emitted[0]
    assert kind == "account.auto_answered" and kw["audience"] == "runtime"
    assert kw["task_id"] == "T1" and kw["dispatch_id"] == "D1"
    assert COPY in summary and "w1:p2" in summary
    assert kw["payload"] == {"step": "account", "label": COPY, "pane": "w1:p2", "run": "r1", "dispatch": "D1",
                             "harness": "claude"}

    def boom(*a, **kw):
        raise RuntimeError("db locked")
    monkeypatch.setattr(state, "emit", boom)
    dispatch._record_account_answer({"id": "r1"}, None, "w1:p0", "confirm", "Copy")  # never raises


def test_a_menu_heading_without_its_options_is_not_the_nothing_sent_notice():
    # Review F2: the heading alone (option rows scrolled out of the tail) must not trigger a resend.
    from office import account_dialog
    screen = "\n".join(["x"] * 50 + ["This session belongs to another account"])
    assert account_dialog.classify(screen) is None
    assert not account_dialog.nothing_sent(screen)
