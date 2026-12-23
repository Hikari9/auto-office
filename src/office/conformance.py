"""Route capability conformance.

A visual reviewer route qualifies only after its exact harness, harness
version, model, effort and adapter configuration answered an image-sensitive
probe correctly, in a separate session, in the required structured format.
The result is cached under a key that changes whenever any of those change.
Model family names and vendor documentation grant nothing.
"""
from __future__ import annotations

import random
import struct
import uuid
import zlib
from pathlib import Path

from office import adapters, db, paths, routing, state, storage_rules, version
from office.util import now_iso, sha256_bytes, sha256_file

# 5x7 bitmap digits.
_FONT = {
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
}
COLORS = {"red": (220, 30, 30), "green": (30, 170, 60), "blue": (30, 70, 220)}


def key(cand: dict, adapter: dict, capability: str) -> str:
    return "|".join([cand.get("harness") or "", cand.get("harness_version") or "", cand.get("invocation_model_id") or "",
                     cand.get("effort") or "", adapters.adapter_hash(adapter), capability])


def proof_status(con, cand: dict, adapter: dict, capability: str) -> str | None:
    row = con.execute("SELECT result FROM capability_proofs WHERE key=?", (key(cand, adapter, capability),)).fetchone()
    return row["result"] if row else None


def write_png(path: Path, width: int, height: int, pixel) -> None:
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend(pixel(x, y))
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
    Path(path).write_bytes(png)


def probe_image(path: Path, digits: str, color: str) -> None:
    scale, pad = 12, 24
    width, height = pad * 2 + len(digits) * 6 * scale + 180, pad * 2 + 7 * scale
    rgb = COLORS[color]
    sq_x0 = width - pad - 140

    def pixel(x, y):
        if sq_x0 <= x < sq_x0 + 120 and pad <= y < pad + 7 * scale:
            return rgb
        gx, gy = (x - pad) // scale, (y - pad) // scale
        if 0 <= gy < 7 and x >= pad:
            idx, col = divmod(gx, 6)
            if idx < len(digits) and col < 5 and _FONT[digits[idx]][gy][col] == "1":
                return (0, 0, 0)
        return (255, 255, 255)

    write_png(path, width, height, pixel)


def probe_vision(con, run: dict, cand: dict, adapter: dict) -> dict:
    """Run one image-sensitive probe on this exact route; record the outcome."""
    from office import dispatch as dispatch_mod, review_parse
    digits = "".join(random.choice("0123456789") for _ in range(4))
    color = random.choice(list(COLORS))
    ddir = paths.run_dir(run["id"]) / "conformance" / uuid.uuid4().hex[:8]
    ddir.mkdir(parents=True, exist_ok=True)
    image = ddir / "probe.png"
    probe_image(image, digits, color)
    brief = (
        "ROLE visual conformance probe (read-only).\n"
        "Look at the attached image. It shows a four-digit number in black and a filled square.\n"
        "Reply with ONLY these three lines:\n"
        "PROBE <the four digits> <the square's color: red, green, or blue>\n"
        "EVIDENCE_STATUS: COMPARABLE\n"
        "VERDICT: PASS\n"
        "If you cannot see an image, reply exactly: PROBE NO_IMAGE\n")
    (ddir / "brief.md").write_text(brief, encoding="utf-8")
    dispatch_id = "D" + uuid.uuid4().hex[:8]
    with db.transaction(con, run["id"], rules=(storage_rules.ROUTE_CONCURRENCY,)):
        con.execute("INSERT INTO dispatches(id, run_id, role, holder_id, triple, invocation_model_id, started_at, kind, "
                    "office_version, status, harness, model, effort, adapter_id, route_json, size_class) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (dispatch_id, run["id"], "visual_reviewer", dispatch_id, routing.candidate_id(cand),
                     cand.get("invocation_model_id"), now_iso(), "conformance", version.current(), "launching",
                     cand["harness"], cand.get("invocation_model_id"), cand.get("effort"), cand.get("adapter_id"),
                     # The probe has no task, so it has no task size: record unsized, never the run size (#1365).
                     "{}", state.UNSIZED))
    d = state.get_dispatch(con, dispatch_id)
    out = ddir / "reply.txt"
    dispatch_mod.launch(run, d, "vision", ddir, cwd=ddir, wait=True, output=out, images=[image], include_dirs=[ddir])
    d = state.get_dispatch(con, dispatch_id)
    from office import gates
    # The launch spec (and a pane-hosted supervisor's `supervisor: pane` marker) lives in the dispatch dir, not the
    # probe's work dir; without it a plan-mode agy probe's captured stdout was never read (2026-11-19).
    text = gates._reply_text(d, paths.run_dir(run["id"]) / "dispatches" / dispatch_id, out)
    # The probe is done once its reply is read: snapshot and close its pane, as a reviewer's is (#910).
    dispatch_mod.reclaim_pane(run, dispatch_id)
    import re
    m = re.findall(r"PROBE\s+(\d{4})\s+(red|green|blue)", text, re.I)
    seen = m[-1] if m else None
    structured = review_parse.parse(text[text.rfind("PROBE"):] if "PROBE" in text else text, visual=True)
    ok = bool(seen and seen[0] == digits and seen[1].lower() == color and structured.valid
              and d.get("terminal_classification") == "success")
    result = "pass" if ok else "fail"
    detail = (f"expected {digits} {color}; got {' '.join(seen) if seen else 'no answer'}; "
              f"exit {d.get('exit_code')}; structured={'ok' if structured.valid else ','.join(structured.errors[:2])}")
    with db.transaction(con, run["id"], rules=(storage_rules.CAPABILITY_TRUST,)):
        con.execute("INSERT INTO capability_proofs(key, harness, harness_version, model, effort, adapter_hash, capability, "
                    "result, evidence_hash, details, proved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET harness=excluded.harness, harness_version=excluded.harness_version, "
                    "model=excluded.model, effort=excluded.effort, adapter_hash=excluded.adapter_hash, "
                    "capability=excluded.capability, result=excluded.result, evidence_hash=excluded.evidence_hash, "
                    "details=excluded.details, proved_at=excluded.proved_at",
                    (key(cand, adapter, "vision"), cand["harness"], cand.get("harness_version"), cand.get("invocation_model_id"),
                     cand.get("effort"), adapters.adapter_hash(adapter), "vision", result, sha256_file(image), detail, now_iso()))
        state.emit(con, run, "conformance", f"vision probe {routing.candidate_id(cand)}: {result}", audience="runtime",
                   payload={"detail": detail})
    return {"result": result, "detail": detail, "triple": routing.candidate_id(cand)}


def ensure_vision_route(con, run: dict, config: dict, *, exclude: set[str] | None = None) -> None:
    """Qualify an actually routable visual reviewer, including candidates past four.

    Build the same policy-aware slate as route_role (including user/seed allows),
    and re-route on the same connection after each exact vision proof. A passing
    probe must be visible to the following selection in this very job. When a
    preferred route is quota-protected or fails conformance, try the next one;
    do not spend vision probes on known policy or quota failures.
    """
    from office import candidates

    excluded = set(exclude or ())

    def select() -> dict:
        return candidates.route_role(con, config, run, "visual_reviewer",
                                     exclude=excluded or None, observe=True)

    decision = select()
    if decision.get("status") == "selected":
        return  # a proven or user-allowed route (#845) already qualifies: no probe spent
    request = decision.get("request") or {}
    seed = candidates.role_policy(config, "visual_reviewer").get("preferred_seed") or []
    ordered = sorted(request.get("candidates") or [],
                     key=lambda c: (routing.preferred_rank(c, seed)
                                    if routing.preferred_rank(c, seed) is not None else len(seed),
                                    routing.candidate_id(c)))
    adapters_by_id = adapters.load_all()
    reserve = float((request.get("policy") or {}).get("quota_reserve_percent", 0))
    hard_rejected = {r.get("candidate") for r in decision.get("rejected") or []
                     if r.get("stage") in (1, 4, 5, 7)}

    for cand in ordered:
        triple = routing.candidate_id(cand)
        if (triple in excluded or f"harness:{cand['harness']}" in excluded
                or f"model:{cand['harness']}/{cand['invocation_model_id']}" in excluded
                or triple in hard_rejected):
            continue
        quota = cand.get("quota") or {}
        remaining = quota.get("tightest_remaining_percent")
        if (quota.get("status") == "ok" and remaining is not None
                and float(remaining) - float(quota.get("projected_burn_percent") or 0) < reserve):
            continue  # never consume the run's protected quota just to prove vision
        adapter = adapters_by_id.get(cand["adapter_id"])
        if adapter is None or proof_status(con, cand, adapter, "vision") is not None:
            continue  # already passed or failed on this exact route; do not re-probe
        if probe_vision(con, run, cand, adapter)["result"] == "pass":
            if select().get("status") == "selected":
                return  # refresh immediately, not in a later job
