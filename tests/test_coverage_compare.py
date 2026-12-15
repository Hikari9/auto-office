"""The coverage comparison tool classifies slow-tier tests against the default tier (scripts/coverage_compare.py).

The classification tests build coverage data files and ledgers by hand. One end-to-end test drives the real tool on a
small throwaway project, including a test whose work happens in a subprocess.
"""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import coverage
import pytest

import coverage_compare as cc

ROOT = Path(__file__).resolve().parents[1]
REPO = "/repo"
MODULE = f"{REPO}/src/office/mod.py"
# Arcs are (from, to) line transitions; -1 enters and exits the module. Line 1 is an `if` with branches to 2 and 3.
STRAIGHT = [(-1, 1), (1, 2), (2, -1)]
OTHER_BRANCH = [(-1, 1), (1, 3), (3, -1)]
CONTEXT_REFERENCE = "${COVCMP_CONTEXT-}"
# What an autouse fixture records in every test of a worker process. Every run below carries it, as the real suite does, and
# slow runs add three tests that run nothing else so the tool has a process baseline to tell it from a footprint.
FIXTURE = [(-1, 90), (90, -1)]


def make_run(data_dir, name, tier, tests, *, baseline=(), head="h1", damaged=False, repo=REPO, path=MODULE, lines_only=False,
             fixture=True):
    """Write one recorded run: a coverage.db with a context per test, a ledger, and meta.json.

    Every test of a slow run also records the FIXTURE arcs, and three tests that record nothing else fill the process
    (`fixture=False` leaves both out). A spec may set `fixture=False` for itself, and `pid`.
    """
    if tier == "slow" and fixture:
        tests = {**{f"tests/fill.py::fill{i}": {"arcs": None} for i in range(3)}, **tests}
    run = Path(data_dir) / "runs" / name
    (run / "ledger").mkdir(parents=True)
    data = coverage.CoverageData(basename=str(run / "coverage.db"))
    records = []
    for nodeid, spec in tests.items():
        spec = {"arcs": spec} if isinstance(spec, list) else spec
        data.set_context(nodeid)
        if spec.get("arcs"):
            if lines_only:
                data.add_lines({spec.get("path", path): [1, 2]})
            else:
                data.add_arcs({spec.get("path", path): spec["arcs"]})
        if fixture and spec.get("fixture", True) and not lines_only:
            data.add_arcs({f"{repo}/src/office/fixture.py": FIXTURE})
        records.append({"nodeid": nodeid, "tier": tier, "outcome": spec.get("outcome", "passed"), "reasons": [],
                        "uncovered_spawns": spec.get("spawns", 0), "spawn_sample": ["git"] * bool(spec.get("spawns")), "pid": spec.get("pid", 1),
                        "script_spawns": spec.get("scripts", 0), "script_sample": ["scripts/x.sh"] * bool(spec.get("scripts"))})
    if baseline:
        data.set_context("")
        data.add_arcs({path: list(baseline)})
    data.write()
    data.close()
    (run / "ledger" / "1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    meta = {"tier": tier, "repo_root": repo, "head": head, "diff": "d", "damaged": damaged}
    (run / "meta.json").write_text(json.dumps(meta), encoding="utf-8")


def verdicts(data_dir, **options):
    options.setdefault("scrub_sites", ())  # the synthetic repository has no dispatch.py to scan
    found, _ = cc.compare(Path(data_dir), **options)
    return {v.nodeid: v for v in found}


# ---- classification ---------------------------------------------------------------------------


def test_a_slow_test_covering_one_line_the_default_tier_misses_is_unique(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": [(-1, 1), (1, 2), (2, 3), (3, -1)]})
    verdict = verdicts(tmp_path)["tests/a.py::slow"]
    assert verdict.status == "unique"
    assert verdict.new_arcs == 2
    assert "src/office/mod.py:2->3" in verdict.sample


def test_a_slow_test_covering_only_default_covered_lines_and_branches_is_a_duplicate(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::one": STRAIGHT, "tests/a.py::two": OTHER_BRANCH})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT, "tests/a.py::slow2": OTHER_BRANCH})
    found = verdicts(tmp_path)
    assert found["tests/a.py::slow"].status == found["tests/a.py::slow2"].status == "duplicate"


def test_a_branch_the_default_tier_misses_makes_a_test_unique_even_when_every_line_is_covered(tmp_path):
    # Default covers lines 1, 2 and 3 but only the 1->2 side of the branch at line 1 (line 3 is reached from line 5).
    make_run(tmp_path, "d", "default", {"tests/a.py::one": STRAIGHT, "tests/a.py::two": [(-1, 5), (5, 3), (3, -1)]})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": OTHER_BRANCH})
    verdict = verdicts(tmp_path)["tests/a.py::slow"]
    assert (verdict.status, verdict.sample) == ("unique", ["src/office/mod.py:1->3"])


@pytest.mark.parametrize("spec, reason", [
    ({"arcs": STRAIGHT, "outcome": "failed"}, "not-passed: failed"),
    ({"arcs": STRAIGHT, "outcome": "skipped"}, "not-passed: skipped"),
    ({"arcs": STRAIGHT, "spawns": 2}, "subprocess-without-coverage: 2 spawn(s), e.g. git"),
    ({"arcs": STRAIGHT, "scripts": 1}, "runs-uncovered-script: 1 spawn(s), e.g. scripts/x.sh"),
    ({"arcs": None}, "no-data"),
    ({"arcs": STRAIGHT, "path": "/elsewhere/src/office/mod.py"}, "foreign-source"),
])
def test_a_test_without_a_trustworthy_footprint_is_unmeasured_and_kept_even_when_its_arcs_look_duplicate(tmp_path, spec, reason):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": spec})
    verdict = verdicts(tmp_path)["tests/a.py::slow"]
    assert verdict.status == "unmeasured"
    assert verdict.reason.startswith(reason)


def _repo_with_scrub_site(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src" / "office").mkdir(parents=True)
    (repo / "src" / "office" / "dispatch.py").write_text("def write_agent_env():\n    wenv = {}\n    carry = {k: v for k, v in wenv.items() if k}\n", encoding="utf-8")
    return str(repo)


def test_a_test_that_ran_the_statement_which_scrubs_a_process_environment_is_unmeasured(tmp_path):
    # Line 3 of dispatch.py builds the environment office hands an agent: coverage never reaches what the agent starts.
    repo = _repo_with_scrub_site(tmp_path)
    path = f"{repo}/src/office/dispatch.py"
    make_run(tmp_path, "d", "default", {"tests/a.py::default": {"arcs": [(-1, 1), (1, 2), (2, 3), (3, -1)], "path": path}}, repo=repo)
    make_run(tmp_path, "s", "slow", {"tests/a.py::scrubs": {"arcs": [(-1, 1), (1, 2), (2, 3), (3, -1)], "path": path},
                                      "tests/a.py::never_gets_there": {"arcs": [(-1, 1), (1, 2)], "path": path}}, repo=repo)
    found = {v.nodeid: v for v in cc.compare(tmp_path)[0]}  # the real SCRUB_SITES, against the synthetic dispatch.py
    assert found["tests/a.py::never_gets_there"].status == "duplicate"
    assert found["tests/a.py::scrubs"].status == "unmeasured"
    assert found["tests/a.py::scrubs"].reason.startswith("env-scrubbed-process: it ran src/office/dispatch.py:3")


def test_a_scrubbing_site_that_matches_no_line_is_an_error_not_a_pass(tmp_path):
    repo = _repo_with_scrub_site(tmp_path)
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT}, repo=repo)
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT}, repo=repo)
    with pytest.raises(cc.CompareError, match="scrubbing site moved"):
        cc.compare(tmp_path, scrub_sites=(("src/office/dispatch.py", r"carry = renamed"),))
    with pytest.raises(cc.CompareError, match="scrubbing site moved"):
        cc.compare(tmp_path, scrub_sites=(("src/office/missing.py", r"."),))


def test_the_real_scrubbing_site_is_still_in_dispatch():
    assert cc.scrub_lines(str(ROOT))["src/office/dispatch.py"]


def test_a_slow_test_from_a_damaged_run_is_unmeasured(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT}, damaged=True)
    assert verdicts(tmp_path)["tests/a.py::slow"].reason.startswith("damaged-run")


def test_a_test_whose_only_arcs_come_from_a_shared_fixture_is_unmeasured_even_when_the_default_tier_covers_them(tmp_path):
    fixture_path = f"{REPO}/src/office/fixture.py"
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT, "tests/a.py::fixture": {"arcs": FIXTURE, "path": fixture_path}})
    # The first test of the process ran before the fixture's module was imported, so it lacks the fixture arcs.
    make_run(tmp_path, "s", "slow", {"tests/a.py::runs_nothing": {"arcs": None}, "tests/a.py::real": STRAIGHT,
                                      "tests/a.py::first": {"arcs": STRAIGHT, "fixture": False}})
    found = verdicts(tmp_path)
    assert found["tests/a.py::runs_nothing"].status == "unmeasured"
    assert found["tests/a.py::runs_nothing"].reason.startswith("no-data")
    assert found["tests/a.py::real"].status == found["tests/a.py::first"].status == "duplicate"


def test_arcs_that_are_a_baseline_in_one_process_still_count_in_another(tmp_path):
    other = [(-1, 60), (60, -1)]  # the default tier never covers it
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {
        **{f"tests/a.py::q_other{i}": {"arcs": other, "pid": 2} for i in range(4)}, "tests/a.py::q_real": {"arcs": STRAIGHT, "pid": 2},
        "tests/a.py::p_real": STRAIGHT, "tests/a.py::p_other": STRAIGHT + other})
    found = {name.split("::")[-1]: v for name, v in verdicts(tmp_path).items() if "fill" not in name}
    assert {name: v.status for name, v in found.items()} == {
        "q_other0": "unique", "q_other1": "unique", "q_other2": "unique", "q_other3": "unique",
        "q_real": "duplicate", "p_real": "duplicate", "p_other": "unique"}


def test_an_uncovered_arc_that_is_process_baseline_still_makes_each_test_that_records_it_unique(tmp_path):
    shared = [(-1, 60), (60, -1)]  # the default tier never covers it, and all five tests of the process record it
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {
        **{f"tests/a.py::t{i}": {"arcs": shared} for i in range(1, 5)}, "tests/a.py::t0": {"arcs": STRAIGHT + shared}}, fixture=False)
    found = verdicts(tmp_path)
    assert found["tests/a.py::t0"].status == "unique"
    assert {found[f"tests/a.py::t{i}"].status for i in range(1, 5)} == {"unique"}


def test_a_process_with_too_few_tests_to_tell_fixture_arcs_from_footprints_is_unmeasured(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {"tests/a.py::one": STRAIGHT, "tests/a.py::two": OTHER_BRANCH}, fixture=False)
    found = verdicts(tmp_path)
    assert [v.status for v in found.values()] == ["unmeasured", "unmeasured"]
    assert all(v.reason.startswith("too-few-tests") for v in found.values())


def test_a_failing_default_test_does_not_cover_anything(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": {"arcs": STRAIGHT, "outcome": "failed"}})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT})
    assert verdicts(tmp_path)["tests/a.py::slow"].status == "unique"


def test_import_time_arcs_recorded_outside_any_default_test_count_as_default_coverage(tmp_path):
    # The slow test's subprocess imports the module under its own context; the default tier imported it at collection.
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT}, baseline=[(-1, 7), (7, -1)])
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": [(-1, 7), (7, -1)]}, baseline=[(-1, 9), (9, -1)])
    assert verdicts(tmp_path)["tests/a.py::slow"].status == "duplicate"


def test_the_slow_tiers_own_contextless_arcs_never_count_as_default_coverage(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT})
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": [(-1, 9), (9, -1)]}, baseline=[(-1, 9), (9, -1)])
    assert verdicts(tmp_path)["tests/a.py::slow"].status == "unique"


def test_chunked_runs_combine_and_a_test_rerun_with_a_failure_stays_unmeasured(tmp_path):
    make_run(tmp_path, "d1", "default", {"tests/a.py::one": STRAIGHT})
    make_run(tmp_path, "d2", "default", {"tests/b.py::two": OTHER_BRANCH})
    make_run(tmp_path, "s1", "slow", {"tests/c.py::both": STRAIGHT + OTHER_BRANCH, "tests/c.py::flaky": STRAIGHT})
    make_run(tmp_path, "s2", "slow", {"tests/c.py::flaky": {"arcs": STRAIGHT, "outcome": "failed"}})
    found = verdicts(tmp_path)
    assert found["tests/c.py::both"].status == "duplicate"
    assert found["tests/c.py::flaky"].status == "unmeasured"


def test_runs_recorded_on_different_trees_are_refused_unless_allowed(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT}, head="aaaa1111")
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT}, head="bbbb2222")
    with pytest.raises(cc.CompareError, match="different trees"):
        cc.compare(tmp_path, scrub_sites=())
    assert verdicts(tmp_path, allow_mixed_revisions=True)["tests/a.py::slow"].status == "duplicate"


def test_data_recorded_without_branches_is_refused(tmp_path):
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT}, lines_only=True)
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT})
    with pytest.raises(cc.CompareError, match="branch"):
        cc.compare(tmp_path, scrub_sites=())


def test_the_report_counts_manifest_tests_that_were_never_run_and_writes_every_verdict(tmp_path, capsys):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "office").mkdir(parents=True)
    (repo / "src" / "office" / "dispatch.py").write_text("    carry = {k: v for k, v in wenv.items() if k}\n", encoding="utf-8")
    (repo / "tests" / "slow_tests.txt").write_text("# header\nslow 1.0 tests/a.py::slow\ne2e 2.0 tests/a.py::never ran[x y]\n", encoding="utf-8")
    make_run(tmp_path, "d", "default", {"tests/a.py::default": STRAIGHT}, repo=str(repo), path=f"{repo}/src/office/mod.py")
    make_run(tmp_path, "s", "slow", {"tests/a.py::slow": STRAIGHT}, repo=str(repo), path=f"{repo}/src/office/mod.py")
    report = tmp_path / "report.json"
    assert cc.main(["--data-dir", str(tmp_path), "report", "--show", "duplicate", "--json", str(report)]) == 0
    out = capsys.readouterr().out
    assert "1 duplicate" in out and "lists 1 more tests with no recorded run" in out and "tests/a.py::slow" in out
    written = json.loads(report.read_text(encoding="utf-8"))
    assert written["not_run"] == ["tests/a.py::never ran[x y]"]
    assert [(t["nodeid"], t["status"]) for t in written["tests"] if "fill" not in t["nodeid"]] == [("tests/a.py::slow", "duplicate")]


def test_a_comparison_with_nothing_recorded_is_an_error(tmp_path):
    with pytest.raises(cc.CompareError, match="no runs"):
        cc.compare(tmp_path)


# ---- setup ------------------------------------------------------------------------------------


def test_the_repository_configures_branch_coverage_of_src_office_with_per_test_contexts():
    import tomllib
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    run = project["tool"]["coverage"]["run"]
    assert (run["branch"], run["source"], run["parallel"]) == (True, ["src/office"], True)
    assert run["context"] == CONTEXT_REFERENCE
    assert any(req.startswith("coverage") for req in project["project"]["optional-dependencies"]["test"])


def test_the_rcfile_makes_source_and_data_paths_absolute_so_subprocesses_in_other_directories_record(tmp_path):
    import tomllib
    run = tomllib.loads(cc.build_rcfile(ROOT, tmp_path).read_text(encoding="utf-8"))["run"]
    assert run["source"] == [str(ROOT / "src" / "office")]
    assert run["source_pkgs"] == ["office"]
    assert run["data_file"] == str(tmp_path / "parts" / ".coverage")
    assert run["context"] == CONTEXT_REFERENCE


def test_the_run_environment_names_the_checkout_only_when_given_one(tmp_path):
    rc = tmp_path / "rc.toml"
    assert "COVCMP_REPO" not in cc.tool_env(rc, tmp_path, "slow")
    assert cc.tool_env(rc, tmp_path, "slow", tmp_path / "repo")["COVCMP_REPO"] == str(tmp_path / "repo")


def test_the_run_environment_starts_clean_of_xdist_and_earlier_coverage_state(tmp_path, monkeypatch):
    for name in ("PYTEST_XDIST_WORKER", "COVERAGE_FILE", "COVCMP_CONTEXT", "PYTEST_CURRENT_TEST"):
        monkeypatch.setenv(name, "x")
    env = cc.tool_env(tmp_path / "rc.toml", tmp_path, "slow")
    assert not [k for k in env if k.startswith(("PYTEST_XDIST_", "COVERAGE_FILE", "COVCMP_CONTEXT", "PYTEST_CURRENT"))]
    assert (env["COVERAGE_PROCESS_START"], env["COVCMP_TIER"]) == (str(tmp_path / "rc.toml"), "slow")


def test_the_probe_passes_with_the_run_environment_and_names_the_fix_without_it(tmp_path):
    env = cc.tool_env(cc.build_rcfile(ROOT, tmp_path), tmp_path, "slow")
    assert cc.probe_subprocess_recording(env, tmp_path) is None
    assert not list((tmp_path / "parts").glob(".coverage.*"))  # the probe cleans up after itself
    problem = cc.probe_subprocess_recording({k: v for k, v in env.items() if k != "COVERAGE_PROCESS_START"}, tmp_path)
    assert problem and "recorded no coverage data" in problem


def test_groups_are_a_stable_partition_of_the_test_files(tmp_path):
    files = []
    for number, size in enumerate([900, 500, 400, 300, 300, 200, 100]):
        path = tmp_path / f"test_{number}.py"
        path.write_text("#" * size, encoding="utf-8")
        files.append(path)
    groups = cc.partition(files, 3)
    assert cc.partition(list(reversed(files)), 3) == groups
    assert sorted(p for g in groups for p in g) == sorted(files)
    sizes = [sum(p.stat().st_size for p in g) for g in groups]
    assert max(sizes) - min(sizes) <= 300
    assert cc.parse_group("2/3") == (2, 3)
    for bad in ("0/3", "4/3", "2", "a/b"):
        with pytest.raises(cc.CompareError):
            cc.parse_group(bad)


def test_a_group_is_whole_files_not_node_ids(tmp_path):
    with pytest.raises(cc.CompareError, match="whole files"):
        cc.collect_test_files(["tests/test_x.py::test_y"], tmp_path)


# ---- recording --------------------------------------------------------------------------------


def _pytest(args, cwd, env):
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-n", "0", *args],
                          cwd=cwd, env=env, capture_output=True, text=True)


def test_the_repository_conftest_registers_the_recorder_only_when_the_tool_asks(tmp_path):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_XDIST_", "COVCMP_", "COVERAGE_"))}
    target = ["--all", "tests/test_budget.py", "-k", "test_hub_over_budget_fails"]
    inert = _pytest(target, ROOT, base)
    assert inert.returncode == 0, inert.stdout
    assert not (tmp_path / "ledger").exists()
    recorded = _pytest(target, ROOT, {**base, "COVCMP_LEDGER": str(tmp_path / "ledger"), "COVCMP_TIER": "slow"})
    assert recorded.returncode == 0, recorded.stdout
    lines = [json.loads(line) for f in (tmp_path / "ledger").glob("*.jsonl") for line in f.read_text(encoding="utf-8").splitlines()]
    assert [(r["nodeid"], r["outcome"], r["tier"]) for r in lines] == [
        ("tests/test_budget.py::TestSkillBudgets::test_hub_over_budget_fails", "passed", "slow")]
    assert lines[0]["reasons"] == ["no-coverage-recorder"]  # no coverage was started, so the test is not vouched for


PROJECT_CONFTEST = """
import os, sys
sys.path.insert(0, {scripts!r})

import pytest

@pytest.fixture(autouse=True)
def _shared_fixture():
    import pkg
    pkg.reset()  # a shared autouse fixture that calls the package, as tests/conftest.py does with office.discovery
    yield

def pytest_addoption(parser):
    parser.addoption("--all", action="store_true")
    parser.addoption("--slow", action="store_true")

def pytest_configure(config):
    config.addinivalue_line("markers", "slow: slow")
    config.addinivalue_line("markers", "e2e: e2e")
    if os.environ.get("COVCMP_LEDGER"):
        import coverage_compare
        config.pluginmanager.register(coverage_compare.PytestRecorder(), "coverage-compare")
"""
PROJECT_PYPROJECT = """
[tool.pytest.ini_options]
pythonpath = ["."]
[tool.coverage.run]
branch = true
source = ["pkg"]
parallel = true
sigterm = true
core = "ctrace"
context = "%%{COVCMP_CONTEXT-}"
""".replace("%%{", chr(36) + "{")
PROJECT_PKG = """
def reset():
    return None

def shared(flag):
    if flag:
        return "yes"
    return "no"

def only_slow():
    return "slow"

def sub_only():
    return "sub"

def launch_scrubbed():
    import os, subprocess, sys
    root = os.path.dirname(os.path.dirname(__file__))
    subprocess.run([sys.executable, "-c", "import pkg; pkg.sub_only()"], check=True,
                   env={"PATH": os.environ["PATH"], "PYTHONPATH": root})  # scrubbed-env launch
"""
SLOW_TESTS = """
import os, subprocess, sys
from pathlib import Path
import pytest
import pkg

pytestmark = pytest.mark.slow
PROJECT = Path(__file__).resolve().parents[1]

def run_child(env=None):
    subprocess.run([sys.executable, "-c", "import pkg; pkg.sub_only()"], cwd=PROJECT, env=env, check=True)

def test_duplicate():
    assert (pkg.shared(1), pkg.shared(0)) == ("yes", "no")

def test_unique_in_process():
    assert pkg.only_slow() == "slow"

def test_unique_only_through_a_subprocess():
    run_child()

def test_failing():
    pkg.only_slow()
    assert False

def test_skipped():
    pytest.skip("not today")

def test_touches_no_project_code():
    assert 1 + 1 == 2

def test_spawns_a_child_that_cannot_record():
    run_child({"PATH": os.environ["PATH"], "PYTHONPATH": str(PROJECT)})

def test_runs_a_repo_shell_script_that_starts_python():
    # The script's own logic has no Python coverage, so the python it starts cannot vouch for the test.
    subprocess.run(["sh", "scripts/helper.sh", sys.executable], cwd=PROJECT, check=True)

def test_a_recording_child_starts_a_grandchild_with_a_scrubbed_environment():
    subprocess.run([sys.executable, "-c", "import pkg; pkg.launch_scrubbed()"], cwd=PROJECT, check=True)
"""


def test_the_tool_records_chunked_runs_including_subprocesses_and_classifies_the_slow_tests(tmp_path):
    project = tmp_path / "project"
    files = {"conftest.py": PROJECT_CONFTEST.format(scripts=str(ROOT / "scripts")), "pyproject.toml": PROJECT_PYPROJECT,
             "pkg/__init__.py": PROJECT_PKG, "slow/test_slow.py": SLOW_TESTS,
             "scripts/helper.sh": "#!/bin/sh\nexec \"$1\" -c 'import pkg; pkg.shared(1)'\n", "default/test_a.py": "import pkg\n\ndef test_yes():\n    assert pkg.shared(1) == 'yes'\n",
             "default/test_b.py": "import pkg\n\ndef test_no():\n    assert pkg.shared(0) == 'no'\n"}
    for relative, text in files.items():
        (project / relative).parent.mkdir(parents=True, exist_ok=True)
        (project / relative).write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    data = tmp_path / "data"
    base = ["--repo", str(project), "--data-dir", str(data), "run", "-n", "0"]
    # The default tier in two chunks: neither chunk alone covers both sides of shared().
    assert cc.main([*base, "--tier", "default", "--group", "1/2", "default"]) == 0
    assert cc.main([*base, "--tier", "default", "--group", "2/2", "default"]) == 0
    assert cc.main([*base, "--tier", "slow", "slow"]) == 0   # failing and skipped tests are recorded, not fatal
    metas = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((data / "runs").glob("*/meta.json"))]
    assert sorted(m["label"] for m in metas) == ["default-g1of2", "default-g2of2", "slow"]
    # The pytest process plus three children that inherited the environment (the shell script's python is one). The child with its own environment and the
    # grandchild with a scrubbed one record nothing.
    assert next(m for m in metas if m["tier"] == "slow")["parts"] == 4

    # The scrubbing site is the grandchild launch in pkg, which the recording child ran and the test process never saw.
    by_name = {nodeid.split("::")[-1]: v for nodeid, v in verdicts(data, scrub_sites=(("pkg/__init__.py", r"# scrubbed-env launch"),)).items()}
    assert {name: v.status for name, v in by_name.items()} == {
        "test_duplicate": "duplicate",
        "test_unique_in_process": "unique",
        "test_unique_only_through_a_subprocess": "unique",
        "test_failing": "unmeasured",
        "test_skipped": "unmeasured",
        "test_touches_no_project_code": "unmeasured",
        "test_spawns_a_child_that_cannot_record": "unmeasured",
        "test_runs_a_repo_shell_script_that_starts_python": "unmeasured",
        "test_a_recording_child_starts_a_grandchild_with_a_scrubbed_environment": "unmeasured",
    }
    assert any("pkg/__init__.py:" in s for s in by_name["test_unique_only_through_a_subprocess"].sample)
    assert by_name["test_failing"].reason == "not-passed: failed"
    assert by_name["test_touches_no_project_code"].reason.startswith("no-data")
    assert by_name["test_spawns_a_child_that_cannot_record"].reason.startswith("subprocess-without-coverage")
    assert by_name["test_runs_a_repo_shell_script_that_starts_python"].reason == "runs-uncovered-script: 1 spawn(s), e.g. scripts/helper.sh"
    assert by_name["test_a_recording_child_starts_a_grandchild_with_a_scrubbed_environment"].reason.startswith(
        "env-scrubbed-process: it ran pkg/__init__.py:")
