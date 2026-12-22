"""2026-12-19 re-pin: executor size floors and benchmark rows move to AA's rescaled Engineering Index.

AA's index reads about 4 lower on the 2026-12-19 snapshot (mean 4.37 on the 28 of the 29 scored model-efforts that also have a November score),
so each floor is the November floor minus 4 and each size keeps its qualifying set. A run pinned before the re-pin
keeps the (2026-11) index and floors; the (2026-11) rows stay in the catalog for it.
"""
from __future__ import annotations

import copy
import re
import statistics

import pytest

from office import adaptive, config, executor_slates as slates, shipped_catalog

NOV = "Artificial Analysis Engineering Index (2026-11)"
DEC = "Artificial Analysis Engineering Index (2026-12-19)"
NOV_FLOORS = {"XS": 31, "S": 37, "M": 40, "L": 45, "XL": 52}
DEC_FLOORS = {"XS": 27, "S": 33, "M": 36, "L": 41, "XL": 48}

# Exact integers as AA displayed them on 2026-12-19, per model and effort (identical on every harness row).
DEC_SCORES = {
    "claude-haiku-5-5": {"medium": 29, "high": 32, "xhigh": 36},
    "gpt-6.1-terra": {"low": 30, "medium": 38, "high": 41},
    "claude-sonnet-5-5": {"medium": 34, "high": 42},
    "claude-opus-5-5": {"low": 40, "medium": 50, "high": 54},
    "gpt-6.2-sol": {"low": 40, "medium": 51, "high": 54, "xhigh": 55},
    "gpt-6-luna": {"high": 24},
    "gemini-4-hydrogen": {"low": 32, "medium": 44, "high": 52, "xhigh": 55},
    "claude-fable-5-2": {"low": 58, "medium": 61, "high": 65, "xhigh": 66, "max": 68},
    "gemini-4-neon": {"low": 46, "medium": 56, "high": 61, "xhigh": 63},
}
# The one December-only route: no (2026-11) row exists. Other efforts AA publishes only in December (Sonnet 5.5 xhigh,
# Terra xhigh) are deliberately left out, since a score would newly qualify them.
DEC_ONLY = {"claude/claude-haiku-5-5@xhigh"}
NULL_ROUTES = {("gemini-4-argon", "medium"), ("gemini-4-argon", "high"), ("gpt-6.1-sol", "medium"),
               ("gemini-3.8-flash", "low"), ("gemini-3.8-flash", "medium")}


# Models registered after the re-pin carry only a (2026-12-19) row and were never part of the November qualifying set;
# their own tests pin their scores (Gemini Helium: tests/test_helium_qualification.py).
# Claude 5.6: tests/v31/test_claude_5_6_lineage.py.
REGISTERED_AFTER_REPIN = {"gemini-helium", "claude-opus-5-6", "claude-sonnet-5-6"}


@pytest.fixture(scope="module")
def rows():
    return {shipped_catalog.key(r): r for r in shipped_catalog.load()["models"]
            if r.get("model_id") not in REGISTERED_AFTER_REPIN}


def _scores(rows, index):
    return {k: r["benchmark_indexes"][index] for k, r in rows.items()
            if index in (r.get("benchmark_indexes") or {})}


def _both(rows):
    """Routes with a numeric score in both snapshots: route key -> (November, 2026-12-19)."""
    nov, dec = _scores(rows, NOV), _scores(rows, DEC)
    return {k: (nov[k], dec[k]) for k in nov if nov[k] is not None and dec.get(k) is not None}


def test_the_catalog_index_and_the_executor_policy_read_the_new_label(rows):
    assert shipped_catalog.load()["benchmark_index_version"] == DEC
    assert slates.POLICY["benchmark_index"] == DEC
    assert slates.POLICY["floors"] == DEC_FLOORS
    assert adaptive.DEFAULTS["priors"]["benchmark_index"] == DEC


def test_every_route_with_a_november_row_has_a_2026_12_19_row_with_the_displayed_integer(rows):
    nov, dec = _scores(rows, NOV), _scores(rows, DEC)
    assert nov and set(dec) == set(nov) | DEC_ONLY
    for key, score in dec.items():
        model, effort = key.split("/", 1)[1].rsplit("@", 1)[0], key.rsplit("@", 1)[1]
        if (model, effort) in NULL_ROUTES:
            assert score is None, key
        else:
            assert score == DEC_SCORES[model][effort] and type(score) is int, key


def test_a_route_with_no_displayed_score_keeps_a_null_and_nothing_is_copied_from_november(rows):
    dec = _scores(rows, DEC)
    nulls = {k for k, v in dec.items() if v is None}
    assert {(k.split("/", 1)[1].rsplit("@", 1)[0], k.rsplit("@", 1)[1]) for k in nulls} == NULL_ROUTES
    for key in nulls:
        assert _scores(rows, NOV)[key] is not None, "the November row stays for a run pinned before the re-pin"


def test_the_november_rows_are_untouched(rows):
    nov = _scores(rows, NOV)
    assert len(nov) == 38
    assert nov["claude/claude-haiku-5-5@high"] == pytest.approx(36.5029166666667)
    assert nov["agy/gemini-4-argon@high"] == pytest.approx(57.3015892857143)


def test_a_model_effort_scores_the_same_on_every_harness(rows):
    by_model_effort: dict[tuple, set] = {}
    for key, score in _scores(rows, DEC).items():
        by_model_effort.setdefault((key.split("/", 1)[1]), set()).add(score)
    assert all(len(values) == 1 for values in by_model_effort.values()), by_model_effort


@pytest.mark.parametrize("size", sorted(NOV_FLOORS))
def test_each_size_admits_the_same_routes_on_the_new_index_and_floors_as_on_the_old(rows, size):
    both = _both(rows)
    assert len(both) >= 28
    old = {k for k, (nov, _) in both.items() if nov >= NOV_FLOORS[size]}
    new = {k for k, (_, dec) in both.items() if dec >= DEC_FLOORS[size]}
    assert new == old, (size, sorted(new ^ old))


def test_haiku_xhigh_is_the_only_december_only_route_and_clears_s_on_its_published_score(rows):
    assert set(_scores(rows, DEC)) - set(_scores(rows, NOV)) == DEC_ONLY
    haiku = {**rows["claude/claude-haiku-5-5@xhigh"], "harness": "claude"}
    assert haiku["benchmark_indexes"][DEC] == 36 and type(haiku["benchmark_indexes"][DEC]) is int
    assert slates.benchmark_gate(haiku, "S") is None
    # The published score is never waived: the owner exception stays in the policy but resolves to nothing.
    assert slates.floor_exception(haiku, "S", "executor") is None
    assert slates.floor_exception({**haiku, "benchmark_indexes": {}}, "S", "executor")["exception"] == \
        "haiku-xhigh-s-owner-authorized-floor"
    for key in ("claude/claude-sonnet-5-5@xhigh", "codex/gpt-6.1-terra@xhigh"):
        assert key not in rows or DEC not in (rows[key].get("benchmark_indexes") or {}), key


@pytest.mark.parametrize("size", sorted(NOV_FLOORS))
def test_the_qualifying_set_per_size_is_unchanged_including_haiku_xhigh_at_s(rows, size):
    """Over every route with a December score, the new index and floors admit the November set, plus Haiku xhigh at S only."""
    dec = {k: v for k, v in _scores(rows, DEC).items() if v is not None}
    new = {k for k, v in dec.items() if v >= DEC_FLOORS[size]}
    old = {k for k, (nov, _) in _both(rows).items() if nov >= NOV_FLOORS[size]}
    extra = new - old
    # Haiku xhigh (36) is the only addition. It clears the XS, S and M index floors, and the shipped role policy
    # admits it as an executor at S only (deny at XS, M, L and XL), so no other size gains a route.
    from office import route_policy
    haiku = {"harness": "claude", "model_id": "claude-haiku-5-5", "effort": "xhigh",
             "invocation_model_id": "claude-haiku-5-5", "harness_version": "2.1.329"}
    assert extra <= {"claude/claude-haiku-5-5@xhigh"}, (size, sorted(extra))
    assert extra == ({"claude/claude-haiku-5-5@xhigh"} if size in ("XS", "S", "M") else set()), (size, sorted(extra))
    assert old <= new
    allowed = route_policy.effective_role_state(haiku, "executor", [], size)["state"] == "allow"
    assert allowed is (size == "S")


def test_a_five_point_shift_would_change_what_s_and_l_admit(rows):
    both = _both(rows)
    shifted = {size: {k for k, (_, dec) in both.items() if dec >= NOV_FLOORS[size] - 5} for size in NOV_FLOORS}
    old = {size: {k for k, (nov, _) in both.items() if nov >= NOV_FLOORS[size]} for size in NOV_FLOORS}
    assert shifted["S"] - old["S"] == {"claude/claude-haiku-5-5@high", "agy/gemini-4-hydrogen@low"}
    assert {k.split("/", 1)[1] for k in shifted["L"] - old["L"]} == {"gpt-6.2-sol@low", "claude-opus-5-5@low"}
    for size in ("XS", "M", "XL"):
        assert shifted[size] == old[size], size


def _pinned_policy():
    policy = copy.deepcopy(slates.POLICY)
    policy["benchmark_index"], policy["floors"] = NOV, dict(NOV_FLOORS)
    return policy


@pytest.mark.parametrize("size", sorted(NOV_FLOORS))
def test_a_policy_pinned_to_the_november_snapshot_still_gates_on_the_november_rows(rows, size):
    """A run pinned before the re-pin hands its own index and floors to the gate and reads the (2026-11) rows."""
    pinned = _pinned_policy()
    for key, (nov, _) in _both(rows).items():
        row = rows[key]
        gate = slates.benchmark_gate(row, size, pinned)
        assert (gate is None) is (nov >= NOV_FLOORS[size]), (key, size, gate)
        assert gate is None or NOV in gate


def test_the_new_policy_gate_names_the_new_label_and_floor(rows):
    row = rows["claude/claude-haiku-5-5@high"]  # 32 on 2026-12-19
    assert slates.benchmark_gate(row, "XS") is None and slates.benchmark_gate(row, "S") is not None
    assert f"{DEC} >= 33 (got 32)" in slates.benchmark_gate(row, "S")


def test_the_floor_exceptions_keep_the_two_old_ones_and_add_argon_high_xl():
    by_name = {rule["name"]: rule for rule in slates.POLICY["floor_exceptions"]}
    assert set(by_name) == {"argon-medium-l-intelligence-floor", "argon-high-xl-owner-authorized-floor",
                            "haiku-xhigh-s-owner-authorized-floor"}
    new = by_name["argon-high-xl-owner-authorized-floor"]
    assert (new["model_id"], new["effort"], new["size"], new["role"]) == ("gemini-4-argon", "high", "XL", "executor")
    assert new["score_evidence"] == "missing"
    assert "Rico 2026-12-19" in new["authorization"] and "rico-mode deputy" in new["authorization"]
    assert {"registration", "conformance", "trust", "quota", "risk"} <= set(new["not_waived"])
    assert by_name["argon-medium-l-intelligence-floor"]["score_evidence"] == "missing"
    assert by_name["haiku-xhigh-s-owner-authorized-floor"]["size"] == "S"


def test_floor_exception_still_resolves_the_argon_medium_exception_not_the_new_one():
    assert slates.FLOOR_EXCEPTION == {"model_id": "gemini-4-argon", "effort": "medium", "role": "executor", "size": "L"}
    assert slates.FLOOR_EXCEPTION_METADATA["name"] == "argon-medium-l-intelligence-floor"


def _argon(effort, scores=None):
    return {"model_id": "gemini-4-argon", "harness": "agy", "effort": effort, "benchmark_indexes": scores or {}}


def test_argon_high_keeps_xl_through_its_exception_and_nowhere_else():
    waiver = slates.floor_exception(_argon("high"), "XL", "executor")
    assert waiver and waiver["exception"] == "argon-high-xl-owner-authorized-floor"
    assert waiver["waived"].startswith(f"{DEC} >= 48")
    assert slates.floor_exception(_argon("high"), "L", "executor") is None
    assert slates.floor_exception(_argon("medium"), "XL", "executor") is None
    # A displayed score is never waived: the exception covers a missing score only.
    assert slates.floor_exception(_argon("high", {DEC: 40}), "XL", "executor") is None
    medium = slates.floor_exception(_argon("medium"), "L", "executor")
    assert medium and medium["exception"] == "argon-medium-l-intelligence-floor"
    assert slates.benchmark_gate(_argon("high"), "XL") is not None, "no score still fails the gate itself"


def test_the_adaptive_prior_midpoint_moves_with_the_index_so_a_route_keeps_its_probability():
    priors = adaptive.DEFAULTS["priors"]
    assert priors["benchmark_midpoint"] == 34.0
    pinned = {**priors, "benchmark_index": NOV, "benchmark_midpoint": 38.0}
    new_p, _ = adaptive.benchmark_prior({"benchmark_indexes": {DEC: 42}}, {"priors": priors})
    old_p, _ = adaptive.benchmark_prior({"benchmark_indexes": {NOV: 46}}, {"priors": pinned})
    assert new_p == pytest.approx(old_p)
    assert adaptive.benchmark_prior({"benchmark_indexes": {NOV: 46}}, {"priors": priors})[0] == priors["unbenchmarked_p"]


def test_the_default_executor_role_floor_reads_the_policy_index_at_the_xs_floor():
    floor = config.load_yaml(config.default_config_path())["roles"]["executor"]["floor"]["min_benchmark_index"]
    assert floor["index_name"] == slates.POLICY["benchmark_index"] == DEC
    assert floor["min_score"] == slates.POLICY["floors"]["XS"] == 27


def test_the_evidence_note_records_the_measured_rescale_and_its_denominators(rows):
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    rel = "docs/benchmarks/aa-engineering-index-repin-2026-12-19.md"
    note = (root / rel).read_text()
    assert (root / "plugin-dist" / rel).read_bytes() == (root / rel).read_bytes()
    both = _both(rows)
    effort = {k.split("/", 1)[1]: pair for k, pair in both.items()}  # AA publishes one score per model-effort
    mean = sum(n - d for n, d in effort.values()) / len(effort)
    row_mean = sum(n - d for n, d in both.values()) / len(both)
    median = statistics.median(n - d for n, d in effort.values())
    assert f"{mean:.2f}" == "4.37" and f"{median:.2f}" == "4.46" and len(effort) == 28
    assert len(re.findall(r"^\| [a-z]+-[\w.-]*\d[\w.-]*@\w+ \|", note, re.M)) == 29
    for needle in ("29 model-efforts", "28 also have", f"{mean:.3f}", f"Median {median:.2f}", str(len(both)), f"{row_mean:.2f}", "2026-12-19", "claude-haiku-5-5@xhigh | none | 36", "Sonnet 5.5 xhigh", "deliberately not added"):
        assert needle in note, needle
    for page in ("gemini-helium-vs-gemini-4-hydrogen", "gemini-helium-vs-claude-haiku-5-5",
                 "gemini-helium-vs-claude-sonnet-5-5", "gemini-helium-vs-gpt-6-1-terra",
                 "gemini-4-hydrogen-vs-gemini-4-neon", "claude-opus-5-5-vs-gpt-6-2-sol",
                 "claude-fable-5-2-vs-gpt-6-luna", "gemini-4-argon-vs-gemini-4-neon"):
        assert page in note, page
