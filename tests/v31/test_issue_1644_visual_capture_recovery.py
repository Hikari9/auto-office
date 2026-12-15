"""Recover an Office capture failure without weakening the visual evidence gate."""

import json
from pathlib import Path
from types import SimpleNamespace

from office import visual
from office.util import sha256_bytes, sha256_file

from conftest import GOOD_ADD, task_row
from test_convergence_contract import APPROVED, PLAN_VISUAL, _gates, _q, _scope, _start, _status


def test_recapture_review_keeps_committed_references_and_normal_independence(env, monkeypatch):
    ref_bytes = b"\x89PNG fixture reference bytes"
    (env.repo / "reference.png").write_bytes(ref_bytes)
    env.git("add", "reference.png")
    env.git("commit", "-qm", "reference in composed tree")
    plan = PLAN_VISUAL.replace("viewports: desktop", "viewports: desktop, mobile\n  reference: reference.png")
    # Only stub the browser and network. Use the real capture frames,
    # reference tracking, evidence DB, checkout and CLI retry.
    monkeypatch.setattr(visual, "preflight", lambda tasks: ([], []))
    monkeypatch.setattr(visual, "_wait_url", lambda *a, **kw: None)
    blocked = True
    monkeypatch.setattr(visual, "capture_backend_missing", lambda: "Chromium unavailable" if blocked else None)
    monkeypatch.setattr(visual, "_shared_browser", SimpleNamespace(version="fixture-browser"))

    def frame(browser, url, w, h, st, selectors, evdir, name, spec, **kwargs):
        screenshot = evdir / f"{name}.png"
        screenshot.write_bytes(b"\x89PNG candidate " + name.encode())
        return {"screenshot": str(screenshot), "http_status": 200}

    monkeypatch.setattr(visual, "_capture_one", frame)
    _start(env, plan=plan, executor=[{"write": {"calc.py": GOOD_ADD}, "submit": True}],
           convergence_reviewer=[{"reply": APPROVED}],
           visual_reviewer=[{"reply": "EVIDENCE_STATUS: COMPARABLE\n"
                                      "OBSERVATION desktop-default.png | desktop rendered\n"
                                      "OBSERVATION mobile-default.png | mobile rendered\n"
                                      "OBSERVATION T1-reference.png | design reference rendered\n" + APPROVED}],
           probe=[{"reply": "auto"}])
    env.office("dispatch", "T1", "--as", "claude/claude-opus-5-5@medium", check=0)
    (first,) = _gates(env, "visual")
    assert first["review_status"] == "EVIDENCE_BLOCKED" and first["verdict"] is None
    assert not _q(env, "SELECT * FROM evidence WHERE gate_id=? AND kind='capture_receipt'", (first["id"],))
    assert "office review L-T1:visual" in _status(env)["next"]

    blocked = False
    env.office("review", "L-T1:visual", check=0)
    first_again, recovered = _gates(env, "visual")
    assert first_again["verdict"] is None
    assert recovered["input_key"] == first["input_key"]
    assert (recovered["cycle"], recovered["round"]) == (first["cycle"], first["round"])
    assert recovered["verdict"] == "APPROVED", (recovered["review_status"], recovered["summary"])
    assert recovered["independence"] == "independent"
    assert task_row(env)["status"] == "accepted"
    assert _scope(env, "L-T1")["status"] == "approved"
    assert len(_q(env, "SELECT * FROM dispatches WHERE role='executor'")) == 1
    assert not _q(env, "SELECT * FROM authorizations WHERE kind='waiver'")

    (lane_evidence,) = _q(env, "SELECT * FROM evidence WHERE gate_id=? AND task_id IS NULL AND kind='capture_receipt'",
                          (recovered["id"],))
    receipt_file = Path(lane_evidence["path"])
    assert sha256_file(receipt_file) == lane_evidence["sha256"]
    receipt = json.loads(receipt_file.read_text())
    assert receipt["commit"] == recovered["input_key"].split(":")[1]
    assert {(f["viewport"].split()[0], f["state"]) for f in receipt["frames"]} == {
        ("desktop", "default"), ("mobile", "default"),
    }
    for f in receipt["frames"]:
        path = Path(f["reference_screenshot"])
        assert path.read_bytes() == ref_bytes
        assert path.is_relative_to(receipt_file.parent.parent)
        assert "checkouts" not in path.parts
    ref = _q(env, "SELECT * FROM visual_refs WHERE name='reference.png'")[0]
    assert Path(ref["path"]).read_bytes() == ref_bytes
    assert ref["sha256"] == sha256_bytes(ref_bytes)
