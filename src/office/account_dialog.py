"""Claude Code's account-switch dialog (#1483), recognised by label and answered with Copy.

After an account switch (cswap) a Claude pane opens on "This session belongs to another account" with
"Exit Claude Code", "Use current account" and "Copy to <account> and continue"; Copy opens "Copy this
session to <account>? It shares its history with that account." with "Go Back" and "Copy". A message
typed while the menu is unresolved shows "..., so nothing was sent. Send a message to choose which
account to use." with no menu. The user's standing order (2026-12-05): "Always accept switching accounts
permanently." Office picks an "always"/"permanently" option when one is offered, else Copy, and never
presses Enter on Exit, Go Back or Use current account. A port of rico-mode's scripts/account-switch.mjs.

Pure: no Office imports, so dispatch, startup and root_wake can all use it.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

# CSI sequences, OSC sequences (an OSC 8 hyperlink), and two-byte escapes (as dispatch._strip_ansi).
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_OPT = re.compile(r"^\s*([❯›>])?\s*(\d+)\.\s+(.*?)\s*$")
TAIL = 40
NOTICE_TAIL = 15
_CONFIRM = re.compile(r"shares its history|copy this session", re.I)
_ACCOUNT = re.compile(r"belongs to another account", re.I)
# Only the swallowed-message notice itself: a menu heading whose options scrolled away is not a reason to resend.
_NOTICE = re.compile(r"nothing was sent", re.I)
_CONFIRM_PICK = re.compile(r"^copy\b(?!.*go back)", re.I)
_COPY_PICK = re.compile(r"^copy to .*and continue", re.I)
_ALWAYS = re.compile(r"always|permanent", re.I)
_DECLINE = re.compile(r"\bexit\b|go back|use current|cancel|\bno\b", re.I)
# Never confirmed, whatever else a label says.
_NEVER_ENTER = re.compile(r"\bexit\b|go back|use current", re.I)

MENU_STEPS = ("account", "confirm")
DOWN, UP, ENTER = "down", "up", "Enter"  # the key names dispatch._confirm_trust sends


@dataclass(frozen=True)
class Answer:
    step: str  # 'account' | 'confirm' | 'nothing-sent'
    keys: tuple[str, ...] = ()
    label: str = ""

    @property
    def menu(self) -> bool:
        return self.step in MENU_STEPS


def _strip(text: str | None) -> str:
    return _CSI.sub("", text or "")


def _tail(text: str | None, n: int) -> list[str]:
    lines = _strip(text).rstrip().splitlines()
    return lines[-n:]


def _options(lines: list[str]) -> list[tuple[bool, str]]:
    """(selected, label) per numbered option. A number seen again starts a new menu: the last one counts."""
    out: list[tuple[bool, str]] = []
    seen: set[str] = set()
    for ln in lines:
        m = _OPT.match(ln)
        if not m:
            continue
        if m.group(2) in seen:
            out, seen = [], set()
        seen.add(m.group(2))
        out.append((bool(m.group(1)), m.group(3)))
    return out


def _target(step: str, labels: list[str]) -> int:
    if step == "confirm":
        picks = [i for i, lb in enumerate(labels) if _CONFIRM_PICK.search(lb) and not re.search(r"go back", lb, re.I)]
    else:
        picks = [i for i, lb in enumerate(labels) if _ALWAYS.search(lb) and not _DECLINE.search(lb)]
        picks = picks or [i for i, lb in enumerate(labels) if _COPY_PICK.search(lb)]
    return picks[0] if picks else -1


def classify(screen: str | None) -> Answer | None:
    """What the pane's last TAIL lines show: the account menu or its confirm screen (with the keys that
    move the cursor onto the accepting option and press Enter), the nothing-sent notice, or None (no
    dialog, or a layout Office does not recognise: no target option or no cursor)."""
    lines = _tail(screen, TAIL)
    heads = {"confirm": -1, "account": -1}
    for i, ln in enumerate(lines):
        if _CONFIRM.search(ln):
            heads["confirm"] = i
        if _ACCOUNT.search(ln):
            heads["account"] = i
    # The newest heading is the screen up now; the confirm screen wins a tie (its text names the account too).
    step = "confirm" if heads["confirm"] >= 0 and heads["confirm"] >= heads["account"] else "account"
    opts = _options(lines[heads[step] + 1:]) if heads[step] >= 0 else []
    if len(opts) >= 2:
        labels = [lb for _, lb in opts]
        target = _target(step, labels)
        cursor = next((i for i, (sel, _) in enumerate(opts) if sel), -1)
        if target < 0 or cursor < 0 or _NEVER_ENTER.search(labels[target]):
            return None
        move = target - cursor
        return Answer(step, (DOWN if move > 0 else UP,) * abs(move) + (ENTER,), labels[target])
    if _NOTICE.search("\n".join(lines[-NOTICE_TAIL:])):
        return Answer("nothing-sent")
    return None


def menu(screen: str | None) -> Answer | None:
    """The account menu or its confirm screen, answerable now; None otherwise."""
    found = classify(screen)
    return found if found is not None and found.menu else None


def nothing_sent(screen: str | None) -> bool:
    found = classify(screen)
    return found is not None and found.step == "nothing-sent"


def answer(pane: str, read, send_keys, max_steps: int = 3, on_answer=None) -> list[tuple[str, str]]:
    """Answer the dialog in `pane`: each menu step (account, then confirm) up to `max_steps`.
    `read()` returns the screen now, `send_keys(pane, key)` sends one key. Enter is pressed only when two
    reads in a row, the second after OFFICE_HERDR_KEY_DELAY, both show the accepting option selected, so a
    stale frame never confirms the wrong option. `on_answer(step, label)` is called after each Enter.
    Returns the (step, label) pairs answered; stops when no menu is up."""
    delay = float(os.environ.get("OFFICE_HERDR_KEY_DELAY", "1"))
    settle = float(os.environ.get("OFFICE_HERDR_KEY_SETTLE", 2 * delay))
    answered: list[tuple[str, str]] = []
    for _ in range(max_steps * 4):  # moves that never take cannot loop for ever
        if len(answered) >= max_steps:
            break
        found = menu(read())
        if found is None:
            break
        if found.keys != (ENTER,):
            for key in found.keys[:-1]:
                send_keys(pane, key)
                time.sleep(delay)
            # Wait for a redraw (the selection moved) up to the settle time, so a frame that predates the keys
            # does not send the moves again; then read afresh before any Enter.
            deadline = time.time() + settle
            while menu(read()) == found and time.time() < deadline:
                time.sleep(0.2)
            continue
        time.sleep(delay)
        again = menu(read())
        if again != found:
            continue
        send_keys(pane, ENTER)
        answered.append((found.step, found.label))
        if on_answer is not None:
            on_answer(found.step, found.label)
        time.sleep(delay)
    return answered
