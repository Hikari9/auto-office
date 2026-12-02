"""Visual capture: sign-in and blank detection with retry, a signed-in storage state, never typing a password, and the
reviewer-launch record. A fake Playwright browser stands in: no real browser, no real model."""
from __future__ import annotations

import collections
import json
import struct
import zlib
from importlib.util import find_spec
from pathlib import Path

import pytest

requires_playwright = pytest.mark.skipif(find_spec("playwright") is None, reason="needs the visual extra")

SECRET = "cookie-value-that-must-never-reach-evidence"
STATE = {"cookies": [{"name": "sid", "value": SECRET, "domain": "127.0.0.1", "path": "/"}], "origins": []}


# ------------------------------------------------------------------ PNG and fake browser helpers

def _encode_png(rows: list[list[tuple]], filters: list[int] | None = None, pad: int = 0) -> bytes:
    """An 8-bit RGB PNG. `filters` gives each row's filter type (None, Sub, Up, Average, Paeth); `pad` appends an
    ancillary chunk so a mostly-uniform image still clears the capture's small-file check."""
    width, height, bpp = len(rows[0]), len(rows), 3
    raw = bytearray()
    prev = bytes(width * bpp)
    for y, row in enumerate(rows):
        line = bytes(c for px in row for c in px)
        kind = filters[y % len(filters)] if filters else 0
        out = bytearray()
        for i, byte in enumerate(line):
            a = line[i - bpp] if i >= bpp else 0
            b, c = prev[i], (prev[i - bpp] if i >= bpp else 0)
            if kind == 0:
                predicted = 0
            elif kind == 1:
                predicted = a
            elif kind == 2:
                predicted = b
            elif kind == 3:
                predicted = (a + b) >> 1
            else:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                predicted = a if pa <= pb and pa <= pc else b if pb <= pc else c
            out.append((byte - predicted) & 255)
        raw += bytes([kind]) + out
        prev = line

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    if pad:
        png += chunk(b"tEXt", b"pad\x00" + b"x" * pad)
    return png + chunk(b"IEND", b"")


def _uniform(width=60, height=40, colour=(255, 255, 255), specks=0):
    rows = [[colour] * width for _ in range(height)]
    for i in range(specks):
        rows[i % height][(i * 7) % width] = (0, 0, 0)
    return rows


def _busy(width=60, height=40):
    return [[((x * 7) % 256, (y * 13) % 256, (x * y) % 256) for x in range(width)] for y in range(height)]


BLANK_PNG = _encode_png(_uniform(), pad=2000)
PAGE_PNG = _encode_png(_busy())


class _Resp:
    status = 200


class _Handle:
    def __init__(self, type_=""):
        self.type_ = type_

    def evaluate(self, _js):
        return self.type_


class FakePage:
    """One page of a fake browser: `redirect` is where goto lands, the rest is what its DOM reports."""

    def __init__(self, *, width=1440, png=PAGE_PNG, redirect=None, password=False, text=40, media=3, elements=None):
        self.url, self.width, self.png, self.redirect = "about:blank", width, png, redirect
        self.password, self.text, self.media = password, text, media
        self.elements = elements or {}
        self.filled, self.clicked = [], []

    def on(self, *_args):
        pass

    def goto(self, url, **_kw):
        self.url = self.redirect or url
        return _Resp()

    def evaluate(self, js, _arg=None):
        if "password" in js:
            return {"password": self.password, "textLength": self.text, "media": self.media}
        if "innerWidth" in js:
            return {"innerWidth": self.width, "innerHeight": 900, "scrollWidth": self.width, "fontStatus": "loaded",
                    "failedFonts": [], "elements": {}}
        return None

    def query_selector(self, selector):
        return self.elements.get(selector)

    def screenshot(self, path, full_page=False):
        Path(path).write_bytes(self.png)

    def wait_for_timeout(self, _ms):
        pass

    def fill(self, selector, text, **_kw):
        self.filled.append((selector, text))

    def click(self, selector, **_kw):
        self.clicked.append(selector)


class FakeBrowser:
    version = "fake-1"

    def __init__(self, *pages):
        self.pages, self.contexts = list(pages), []

    def new_context(self, **kwargs):
        self.contexts.append(kwargs)
        page = self.pages.pop(0)

        class Ctx:
            def new_page(self_inner):
                return page

            def close(self_inner):
                pass
        return Ctx()


STEP = {"name": "default", "steps": [], "expect": None}


def _frame(visual, browser, tmp_path, *, url="http://127.0.0.1:9/dash", spec=None, state=STEP, reference=False):
    return visual._capture_one(browser, url, 1440, 900, state, [], tmp_path, "desktop-default", spec or {},
                               reference=reference)


# ------------------------------------------------------------------ sign-in and blank detection

@requires_playwright
def test_a_redirect_to_a_sign_in_route_is_an_auth_wall_not_comparable(tmp_path):
    from office import visual
    page = FakePage(redirect="http://127.0.0.1:9/login?next=/dash")
    frame = _frame(visual, FakeBrowser(page), tmp_path)
    assert frame["reason"] == "auth_wall" and "/login" in frame["invalid"], frame
    assert "next=" not in frame["invalid"], "the query string is not copied into evidence"
    assert "screenshot" not in frame


@requires_playwright
def test_a_visible_password_field_is_an_auth_wall_unless_the_plan_targets_a_sign_in_page(tmp_path):
    from office import visual
    walled = _frame(visual, FakeBrowser(FakePage(password=True)), tmp_path)
    assert walled["reason"] == "auth_wall" and "password field" in walled["invalid"], walled
    login_page = _frame(visual, FakeBrowser(FakePage(password=True)), tmp_path, url="http://127.0.0.1:9/sign-in")
    assert "invalid" not in login_page and login_page["screenshot"], login_page
    vouched = _frame(visual, FakeBrowser(FakePage(password=True, elements={"[data-signed-in]": _Handle()})), tmp_path,
                     spec={"auth": "[data-signed-in]"})
    assert "invalid" not in vouched, "a page the plan's auth selector vouches for is signed in"


@requires_playwright
def test_a_near_uniform_screenshot_is_blank(tmp_path):
    from office import visual
    frame = _frame(visual, FakeBrowser(FakePage(png=BLANK_PNG)), tmp_path)
    assert frame["reason"] == "blank" and "one colour" in frame["invalid"], frame
    assert "invalid" not in _frame(visual, FakeBrowser(FakePage()), tmp_path), "a real page is comparable"


@requires_playwright
def test_a_screenshot_with_content_over_a_mostly_empty_dom_is_not_blank(tmp_path):
    from office import visual
    speckled = _encode_png(_uniform(200, 100, specks=400), pad=2000)  # 98% one colour: a sparse page, not a blank one
    frame = _frame(visual, FakeBrowser(FakePage(png=speckled, text=0, media=0)), tmp_path)
    assert frame["reason"] == "blank", "98% uniform with no text and no elements is a blank page"
    assert "invalid" not in _frame(visual, FakeBrowser(FakePage(png=speckled, text=12)), tmp_path)


def test_png_reader_handles_every_filter_and_bails_on_real_content(tmp_path):
    from office import visual
    rows = _uniform(80, 60, specks=40)
    exact = 1 - 40 / (80 * 60)
    for filters in ([0], [1], [2], [3], [4], [0, 1, 2, 3, 4]):
        shot = tmp_path / "s.png"
        shot.write_bytes(_encode_png(rows, filters))
        assert visual.png_dominant_ratio(shot) == pytest.approx(exact), filters
    shot.write_bytes(_encode_png(_busy()))
    assert visual.png_dominant_ratio(shot) < 0.95
    shot.write_bytes(b"not a png")
    assert visual.png_dominant_ratio(shot) is None
    whole = _encode_png(rows)
    shot.write_bytes(whole[:20])  # cut inside the header chunk
    assert visual.png_dominant_ratio(shot) is None
    shot.write_bytes(whole[:-40])  # cut inside the pixel data: not enough rows to judge
    assert visual.png_dominant_ratio(shot) is None, "a truncated screenshot is not evidence of a blank page"


def test_auth_wall_rules():
    from office import visual
    assert visual.auth_wall("http://h/accounts/sign_in", "http://h/dash", False)
    assert visual.auth_wall("http://h/auth/start", "http://h/dash", False)
    assert visual.auth_wall("http://h/dash", "http://h/dash", True)
    assert visual.auth_wall("http://h/dash", "http://h/dash", False) is None
    assert visual.auth_wall("http://h/login", "http://h/login", True) is None
    assert visual.auth_wall("http://h/author/me", "http://h/author/me", False) is None, "authored is not /auth"


# ------------------------------------------------------------------ retry with backoff

def _wall_result(reason=None):
    frame = {"viewport": "desktop 1440x900", "state": "default"}
    if reason:
        frame.update(reason=reason, invalid=f"wall ({reason})")
    return {"frames": [frame], "environment": {}}


def test_a_wall_is_retried_with_exponential_backoff_and_recovery_is_comparable(monkeypatch):
    from office import visual
    slept = []
    monkeypatch.setattr(visual, "_sleep", slept.append)
    results = iter([_wall_result("auth_wall"), _wall_result("blank"), _wall_result()])
    result, attempts = visual.capture_with_retry(lambda: next(results), {"attempts": 3, "backoff_s": 2.0})
    assert visual.wall_reason(result) is None
    assert [a["reason"] for a in attempts] == ["auth_wall", "blank", None]
    assert slept == [2.0, 4.0]


def test_retries_are_bounded_and_the_last_wall_is_reported(monkeypatch):
    from office import visual
    slept, calls = [], []
    monkeypatch.setattr(visual, "_sleep", slept.append)
    result, attempts = visual.capture_with_retry(lambda: calls.append(1) or _wall_result("auth_wall"),
                                                 {"attempts": 3, "backoff_s": 2.0})
    assert len(calls) == 3 and len(attempts) == 3 and slept == [2.0, 4.0]
    assert visual.wall_reason(result)["reason"] == "auth_wall"


def test_capture_settings_come_from_pinned_config_and_are_clamped():
    from office import visual
    assert visual.capture_settings({}) == {"attempts": 3, "backoff_s": 2.0}
    pinned = {"policy": {"visual": {"capture_attempts": 5, "backoff_base_seconds": 0.5}}}
    assert visual.capture_settings(pinned) == {"attempts": 5, "backoff_s": 0.5}
    wild = {"policy": {"visual": {"capture_attempts": 10**6, "backoff_base_seconds": -1}}}
    assert visual.capture_settings(wild) == {"attempts": 10, "backoff_s": 0.0}
    junk = {"policy": {"visual": {"capture_attempts": "many", "backoff_base_seconds": None}}}
    assert visual.capture_settings(junk) == {"attempts": 3, "backoff_s": 2.0}


# ------------------------------------------------------------------ storage state

@requires_playwright
def test_the_storage_state_goes_to_the_candidate_context_and_never_the_reference(tmp_path):
    from office import visual
    browser = FakeBrowser(FakePage(), FakePage())
    spec = {visual._STORAGE_KEY: "/persona/state.json"}
    _frame(visual, browser, tmp_path, spec=spec)
    _frame(visual, browser, tmp_path, spec=spec, reference=True)
    assert browser.contexts[0]["storage_state"] == "/persona/state.json"
    assert "storage_state" not in browser.contexts[1]
    plain = FakeBrowser(FakePage())
    _frame(visual, plain, tmp_path)
    assert "storage_state" not in plain.contexts[0], "no configured session: an anonymous context"


def test_storage_state_resolution_reports_every_bad_file_and_never_echoes_it(monkeypatch, tmp_path):
    from office import visual
    monkeypatch.delenv(visual.STORAGE_STATE_ENV, raising=False)
    run = {"repo_root": str(tmp_path), "policy": {"visual": {"storage_state": "state.json"}}}
    path, record, problem = visual.resolve_storage_state(run)
    assert path is None and "does not exist" in problem and record["configured"] is True
    (tmp_path / "state.json").write_text("{" + SECRET)
    assert "not valid JSON" in visual.resolve_storage_state(run)[2]
    (tmp_path / "state.json").write_text(json.dumps([SECRET]))
    assert "not a Playwright storage state" in visual.resolve_storage_state(run)[2]
    (tmp_path / "state.json").write_text(json.dumps(STATE))
    path, record, problem = visual.resolve_storage_state(run)
    assert (path, problem) == (tmp_path / "state.json", None), "a relative path is from the repo"
    assert record["source"] == "config" and record["path_sha256"].startswith("sha256:")
    assert SECRET not in json.dumps(record) and SECRET not in (visual.resolve_storage_state(
        {**run, "policy": {"visual": {"storage_state": "missing.json"}}})[2])
    assert visual.resolve_storage_state({"policy": {}}) == (None, None, None)


def test_the_environment_variable_beats_config_and_expands(monkeypatch, tmp_path):
    from office import visual
    (tmp_path / "env.json").write_text(json.dumps(STATE))
    monkeypatch.setenv("PERSONA_DIR", str(tmp_path))
    monkeypatch.setenv(visual.STORAGE_STATE_ENV, "$PERSONA_DIR/env.json")
    run = {"policy": {"visual": {"storage_state": "ignored.json"}}}
    path, record, problem = visual.resolve_storage_state(run)
    assert (path, problem, record["source"]) == (tmp_path / "env.json", None, "env")
    monkeypatch.setenv(visual.STORAGE_STATE_ENV, "$NO_SUCH_VAR_FOR_OFFICE/x.json")
    assert "unset environment variable" in visual.resolve_storage_state(run)[2]


# ------------------------------------------------------------------ never type a password

@requires_playwright
def test_a_type_step_into_a_password_field_is_refused_and_nothing_is_filled(tmp_path):
    from office import visual
    by_selector = FakePage(elements={"input[type=password]": _Handle("password")})
    state = {"name": "login", "steps": [{"verb": "type", "arg": "input[type=password] hunter2"}], "expect": None}
    frame = _frame(visual, FakeBrowser(by_selector), tmp_path, state=state)
    assert frame["cause"] == "spec" and "password" in frame["invalid"] and "never types credentials" in frame["invalid"]
    by_dom = FakePage(elements={"#pw": _Handle("password")})
    state = {"name": "login", "steps": [{"verb": "type", "arg": "#pw hunter2"}], "expect": None}
    frame = _frame(visual, FakeBrowser(by_dom), tmp_path, state=state)
    assert "password" in frame["invalid"], "a selector that resolves to a password input is refused too"
    assert by_selector.filled == [] and by_dom.filled == []
    text = FakePage(elements={"#name": _Handle("text")})
    state = {"name": "form", "steps": [{"verb": "type", "arg": "#name Ada"}], "expect": None}
    _frame(visual, FakeBrowser(text), tmp_path, state=state)
    assert text.filled == [("#name", "Ada")], "other fields are still typed"


def test_the_fill_itself_asserts_it_is_not_a_password_field():
    from office import visual
    page = FakePage(elements={"#pw": _Handle("password")})
    with pytest.raises(visual.CredentialRefused):
        visual._fill_text(page, "#pw", "hunter2")
    assert page.filled == []


def test_plan_preflight_rejects_a_password_type_step():
    from office import visual
    task = {"id": "T1", "visual": {"url": "http://127.0.0.1:9/", "start": "true",
                                   "states": "login = type input[type=password] hunter2"}}
    errors, _ = visual.preflight([task])
    assert any("password" in e and "visual.storage_state" in e for e in errors), errors


# ------------------------------------------------------------------ capture_all: attempts, session, receipt

def _capture_inputs(monkeypatch, tmp_path, policy=None):
    import os
    import subprocess
    from contextlib import nullcontext

    from office import visual
    worktree = tmp_path / "repo"
    worktree.mkdir()
    (worktree / "index.html").write_text("<!doctype html><title>x</title>\n")

    def git(*args):
        return subprocess.run(["git", "-C", str(worktree), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init")
    git("config", "user.name", "T")
    git("config", "user.email", "t@example.test")
    git("add", "-A")
    git("commit", "-m", "rev")
    run_dir = tmp_path / "run"
    monkeypatch.setattr(visual.paths, "run_dir", lambda _id: run_dir)
    monkeypatch.setattr(visual, "capture_backend_missing", lambda: None)
    monkeypatch.setattr(visual, "reference_path", lambda *_a: None)
    monkeypatch.setattr(visual, "_wait_url", lambda *_a, **_k: None)
    monkeypatch.setattr(visual, "_sleep", lambda _s: None)
    monkeypatch.setattr(visual.db, "transaction", lambda _con: nullcontext())
    monkeypatch.setattr(visual.state, "record_evidence", lambda *_a, **_k: None)
    monkeypatch.delenv(visual.STORAGE_STATE_ENV, raising=False)
    run = {"id": "run-1", "office_version": "test", "repo_root": str(tmp_path), "policy": policy or {}}
    task = {"id": "T1", "title": "dash", "visual": {"url": "http://127.0.0.1:9/dash"}}
    return visual, worktree, run, task, {"id": "R1", "commit_sha": git("rev-parse", "HEAD")}, {"id": "G1", "recaptures": 0}


def _result(*reasons):
    return {"environment": {"engine": "fake"}, "frames": [
        {"viewport": "desktop 1440x900", "state": "default", "failures": [],
         **({"reason": r, "invalid": f"wall ({r})"} if r else {})} for r in reasons]}


def test_capture_recovers_on_retry_and_records_every_attempt(monkeypatch, tmp_path):
    visual, worktree, run, task, rev, gate = _capture_inputs(monkeypatch, tmp_path)
    results = iter([_result("auth_wall"), _result("blank"), _result(None)])
    monkeypatch.setattr(visual, "_playwright_capture", lambda *_a: next(results))
    cap = visual.capture_all(object(), run, task, rev, gate, worktree)
    assert cap["evidence_status"] == "COMPARABLE", cap
    receipt = json.loads(Path(cap["receipt_path"]).read_text())
    assert [a["reason"] for a in receipt["capture_attempts"]] == ["auth_wall", "blank", None]
    assert receipt["session"] is None


def test_a_wall_that_outlasts_the_retries_is_invalid_with_a_machine_reason(monkeypatch, tmp_path):
    visual, worktree, run, task, rev, gate = _capture_inputs(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(visual, "_playwright_capture", lambda *_a: calls.append(1) or _result("auth_wall"))
    cap = visual.capture_all(object(), run, task, rev, gate, worktree)
    assert cap["evidence_status"] == "INVALID_COMPARISON" and cap["reason"] == "auth_wall", cap
    assert len(calls) == 3 and len(cap["attempts"]) == 3
    assert cap["product_failures"] == []


def test_configured_attempts_bound_the_retries(monkeypatch, tmp_path):
    visual, worktree, run, task, rev, gate = _capture_inputs(monkeypatch, tmp_path, {"visual": {"capture_attempts": 1}})
    calls = []
    monkeypatch.setattr(visual, "_playwright_capture", lambda *_a: calls.append(1) or _result("blank"))
    cap = visual.capture_all(object(), run, task, rev, gate, worktree)
    assert len(calls) == 1 and cap["reason"] == "blank"


def test_a_named_storage_state_reaches_the_capture_without_being_copied(monkeypatch, tmp_path):
    visual, worktree, run, task, rev, gate = _capture_inputs(monkeypatch, tmp_path)
    state_file = tmp_path / "persona.json"
    state_file.write_text(json.dumps(STATE))
    monkeypatch.setenv(visual.STORAGE_STATE_ENV, str(state_file))
    seen = []
    monkeypatch.setattr(visual, "_playwright_capture", lambda _u, spec, *_a: seen.append(dict(spec)) or _result(None))
    cap = visual.capture_all(object(), run, task, rev, gate, worktree)
    assert cap["evidence_status"] == "COMPARABLE", cap
    assert seen[0][visual._STORAGE_KEY] == str(state_file)
    assert "storage_state" not in task["visual"] and visual._STORAGE_KEY not in task["visual"], "the plan's spec is untouched"
    receipt = json.loads(Path(cap["receipt_path"]).read_text())
    assert receipt["session"]["configured"] is True and receipt["session"]["path_sha256"].startswith("sha256:")
    for produced in (tmp_path / "run").rglob("*"):
        assert produced.is_dir() or SECRET not in produced.read_text(errors="ignore"), produced


@pytest.mark.parametrize("content", [None, "{not json", "[]"])
def test_a_missing_or_unusable_storage_state_blocks_the_capture(monkeypatch, tmp_path, content):
    visual, worktree, run, task, rev, gate = _capture_inputs(monkeypatch, tmp_path, {"visual": {"storage_state": "persona.json"}})
    if content is not None:
        (tmp_path / "persona.json").write_text(content)
    monkeypatch.setattr(visual, "_playwright_capture", lambda *_a: pytest.fail("a bad session must not capture anonymously"))
    cap = visual.capture_all(object(), run, task, rev, gate, worktree)
    assert cap["evidence_status"] == "CAPTURE_BLOCKED" and cap["reason"] == "storage_state", cap
    assert "persona.json" in cap["cause"]


def test_a_browser_that_rejects_the_storage_state_blocks_the_capture(monkeypatch, tmp_path):
    visual, worktree, run, task, rev, gate = _capture_inputs(monkeypatch, tmp_path)

    def reject(*_a):
        raise visual.StorageStateError("the browser could not load the visual storage state")
    monkeypatch.setattr(visual, "_playwright_capture", reject)
    cap = visual.capture_all(object(), run, task, rev, gate, worktree)
    assert cap["evidence_status"] == "CAPTURE_BLOCKED" and "storage state" in cap["cause"]


# ------------------------------------------------------------------ reviewer-launch record

@pytest.fixture
def bare_con(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    from office import db
    con = db.connect()
    yield con
    con.close()


def _reviewer_dispatch(con, gate_id, dispatch_id="D1"):
    con.execute("INSERT INTO dispatches(id, run_id, role, holder_id, triple, started_at, kind, gate_id, status) "
                "VALUES(?, 'r1', 'visual_reviewer', ?, 'codex/m@high', '2026-01-01', 'reviewer', ?, 'running')",
                (dispatch_id, dispatch_id, gate_id))
    con.commit()


def test_a_gate_records_why_no_visual_reviewer_launched(bare_con):
    from office import visual
    gate, run = {"id": "G1", "task_id": "T1", "revision_id": "R1"}, {"id": "r1"}
    record = visual.record_reviewer_launch(bare_con, run, gate, "auth_wall", "sign-in wall after 3 attempts")
    assert record == {"code": "auth_wall", "reason": "sign-in wall after 3 attempts", "launched": False}
    assert visual.reviewer_launch(bare_con, "G1") == record
    assert visual.launch_text(record) == "visual reviewer not launched: auth_wall: sign-in wall after 3 attempts"
    visual.record_reviewer_launch(bare_con, run, gate, "auth_wall", "sign-in wall after 3 attempts")
    rows = bare_con.execute("SELECT kind, task_id, revision_id FROM evidence WHERE gate_id='G1'").fetchall()
    assert [tuple(r) for r in rows] == [("visual_reviewer_not_launched", "T1", "R1")], "a repeat is not stored twice"


def test_a_gate_records_that_a_visual_reviewer_launched(bare_con):
    from office import visual
    gate, run = {"id": "G1", "task_id": None, "revision_id": None}, {"id": "r1"}
    visual.record_reviewer_launch(bare_con, run, gate, "capture_blocked", "no browser")
    _reviewer_dispatch(bare_con, "G1")
    record = visual.record_reviewer_launch(bare_con, run, gate)
    assert record["launched"] is True and record["dispatch_id"] == "D1" and record["attempts"] == 1
    assert visual.reviewer_launch(bare_con, "G1")["launched"] is True, "the latest record wins"
    assert visual.launch_text(visual.reviewer_launch(bare_con, "G1")) == "visual reviewer launched (dispatch D1)"
    assert visual.launch_text(None) == "visual reviewer launch not recorded"


@pytest.mark.parametrize("summary,code", [
    ("no qualifying visual_reviewer route (no_candidate); rejected: a/b: visual_reviewer is denied by user policy", "route_denied"),
    ("no qualifying visual_reviewer route (none); rejected: a/b: vision proof is stale", "no_vision_proof"),
    ("no qualifying visual_reviewer route (protected_quota_would_be_consumed)", "quota_reserve"),
    ("no qualifying visual_reviewer route (empty)", "no_route"),
    ("every route failed", "reviewer_unavailable"),
    (None, "reviewer_unavailable"),
])
def test_unlaunched_reasons_are_classified_from_the_routing_summary(summary, code):
    from office import visual
    assert visual.unlaunched_code(summary) == code


def test_capture_codes_name_the_capture_problem():
    from office import visual
    assert visual.capture_code({"evidence_status": "INVALID_COMPARISON", "reason": "auth_wall"}) == "auth_wall"
    assert visual.capture_code({"evidence_status": "INVALID_COMPARISON", "reason": "blank"}) == "blank"
    assert visual.capture_code({"evidence_status": "INVALID_COMPARISON"}) == "invalid_comparison"
    assert visual.capture_code({"evidence_status": "CAPTURE_BLOCKED"}) == "capture_blocked"
    assert visual.capture_code({"evidence_status": "CAPTURE_BLOCKED", "reason": "storage_state"}) == "storage_state"


# ------------------------------------------------------------------ v3.1 task gate: capture patched, no browser

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _task_gate_setup(env, monkeypatch, tmp_path, capture):
    """A v3.1 run whose visual capture is `capture`(…) and whose reviewer is the fake agent; returns (con, gate row)."""
    from office import visual
    port = _free_port()
    shot = tmp_path / "desktop-default.png"
    shot.write_bytes(PAGE_PNG)

    def capture_all(con, run, task, rev, gate, worktree):
        out = capture(run, gate)
        if out.get("evidence_status") != "COMPARABLE":
            return out
        receipt = tmp_path / f"receipt-{gate['id']}.json"
        receipt.write_text(json.dumps({"office_version": run["office_version"], "revision": rev["id"], "reference": None,
                                       "frames": [{"viewport": "desktop 1440x900", "state": "default", "screenshot": str(shot)}]}))
        return {**out, "receipt_path": str(receipt), "receipt_digest": "x"}

    monkeypatch.setattr(visual, "capture_all", capture_all)
    env.trust()
    env.script(probe=[{"reply": "auto"}],
               visual_reviewer=[{"reply": "EVIDENCE_STATUS: COMPARABLE\nVERDICT: PASS"}])
    code, out = env.office("start", "header", "--gear", "XS", "--planner", "inline")
    assert code == 0, out
    env.write_plan(f"""# Plan

## Requirements
done:
- the header renders
blast_radius: repo

## Tasks
### T1: Header
scope: site/**
depends: none
task_size: M
task_size_rationale: fixture task sized M so the plan passes the unsized-task refusal
checks: none
accept:
- the header renders on desktop
visual:
  url: http://127.0.0.1:{port}/site/index.html
  start: python3 -m http.server {port} --bind 127.0.0.1
  viewports: desktop
""")
    env.office("submit", check=0)
    env.office("approve", "plan", "--quote", "go", check=0)
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    con = env.con()
    d = dict(con.execute("SELECT id, run_id, worktree FROM dispatches WHERE role='executor'").fetchone())
    wt = Path(d["worktree"])
    (wt / "site").mkdir(exist_ok=True)
    (wt / "site" / "index.html").write_text("<!doctype html><title>x</title>")
    env.office("submit", cwd=wt, env={"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"]})
    return con, dict(con.execute("SELECT * FROM gates WHERE kind='visual' ORDER BY created_at DESC LIMIT 1").fetchone())


@pytest.mark.integration
@pytest.mark.review_contract("v3.1")
def test_task_gate_wall_is_reported_once_with_a_reason_and_launches_no_reviewer(env, monkeypatch, tmp_path):
    from office import visual
    calls = []

    def capture(run, gate):
        calls.append(1)
        return {"evidence_status": "INVALID_COMPARISON", "reason": "blank", "product_failures": [],
                "attempts": [{"attempt": n, "reason": "blank"} for n in (1, 2, 3)],
                "cause": "blank page (blank): screenshot is 100.0% one colour"}

    con, gate = _task_gate_setup(env, monkeypatch, tmp_path, capture)
    assert gate["evidence_status"] == "INVALID_COMPARISON" and gate["verdict"] == "UNAVAILABLE", gate
    assert gate["recaptures"] == 0 and len(calls) == 1 and "after 3 capture attempts" in gate["summary"]
    record = visual.reviewer_launch(con, gate["id"])
    assert record["launched"] is False and record["code"] == "blank", record


@pytest.mark.integration
@pytest.mark.review_contract("v3.1")
def test_task_gate_blocked_capture_records_why_no_reviewer_launched(env, monkeypatch, tmp_path):
    from office import visual
    con, gate = _task_gate_setup(env, monkeypatch, tmp_path, lambda run, gate: {
        "evidence_status": "CAPTURE_BLOCKED", "reason": "storage_state", "product_failures": [],
        "cause": "visual storage state /p/state.json does not exist"})
    assert gate["evidence_status"] == "CAPTURE_BLOCKED" and "does not exist" in gate["summary"], gate
    record = visual.reviewer_launch(con, gate["id"])
    assert record["launched"] is False and record["code"] == "storage_state", record
    assert "state.json" in visual.launch_text(record)


@pytest.mark.integration
@pytest.mark.review_contract("v3.1")
def test_task_gate_records_the_launched_reviewer(env, monkeypatch, tmp_path):
    from office import visual
    con, gate = _task_gate_setup(env, monkeypatch, tmp_path, lambda run, gate: {
        "evidence_status": "COMPARABLE", "cause": None, "product_failures": []})
    assert gate["verdict"] == "PASS", gate
    record = visual.reviewer_launch(con, gate["id"])
    dispatch = con.execute("SELECT id FROM dispatches WHERE gate_id=? AND kind='reviewer'", (gate["id"],)).fetchone()
    assert record["launched"] is True and record["dispatch_id"] == dispatch["id"], record
