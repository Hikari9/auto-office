#!/usr/bin/env python3
"""Compare per-test coverage of the slow tier against the default tier.

The slow tier is every test the suite leaves out of `pytest --all` (the `slow` and `e2e` markers).
This tool records, for each test, the source arcs (line transitions, so lines and branches) it executes
in src/office, including what its subprocesses execute, then reports for each slow test whether it
covers anything the default tier does not:

  unique      covers at least one arc no passing default-tier test (or default-tier import) covers
  duplicate   every arc it covers is covered by the default tier
  unmeasured  no trustworthy footprint (failed, skipped, no data, coverage lost in a subprocess)

An unmeasured test is never a duplicate. The report is evidence for a pruning decision, not the decision.
See docs/coverage-compare.md.

  coverage_compare.py run --tier default|slow [--group I/N] [-k EXPR] [paths...]
  coverage_compare.py report [--json FILE]
  coverage_compare.py groups N [paths...]
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import inspect
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = ROOT / ".scratch" / "coverage-compare"
TIERS = ("default", "slow")
# The default tier is what `pytest --all` runs; the slow tier is the rest of the suite.
TIER_ARGS = {"default": ["--all"], "slow": ["--all", "--slow", "-m", "slow or e2e"]}

ENV_LEDGER = "COVCMP_LEDGER"      # directory the recorder writes one JSON line per finished test into
ENV_TIER = "COVCMP_TIER"
ENV_CONTEXT = "COVCMP_CONTEXT"    # the running test's node id; the coverage rcfile reads it as the static context
ENV_RC = "COVERAGE_PROCESS_START"  # coverage's own switch: every Python process that sees it records data
ENV_REPO = "COVCMP_REPO"          # the checkout under test; the recorder flags tests that run its non-Python scripts
SPAWN_SAMPLE = 3
# Shared autouse fixtures record src/office arcs in every test of a worker process (tests/conftest.py clears a cache in
# office.discovery before each test), so those arcs say nothing about what a test exercises. An arc that at least this share
# of the tests of one process record is fixture baseline, and a process needs this many tests that recorded arcs for the
# baseline to be told apart from a test's own footprint.
BASELINE_SHARE = 0.8
BASELINE_MIN_TESTS = 3


# Source statements that start a process with a scrubbed environment, as (file inside the repo, regex for its line).
# Such a process records no coverage, so a test that ran one is unmeasured. dispatch.write_agent_env keeps only OFFICE_*,
# AUTO_OFFICE_*, XDG_*, PATH and PYTHONPATH (frontdoor.current_argv sets PYTHONPATH to the office source, so no
# sitecustomize directory survives it), which drops COVERAGE_PROCESS_START and COVCMP_CONTEXT.
SCRUB_SITES = (("src/office/dispatch.py", r"^\s*carry = \{k: v for k, v in wenv\.items\(\)"),)


class CompareError(Exception):
    """A condition that makes the comparison untrustworthy; the CLI prints it and exits 2."""


# ---------------------------------------------------------------------------------------------
# Recording: a pytest plugin that tests/conftest.py registers only when the tool set COVCMP_LEDGER
# ---------------------------------------------------------------------------------------------

import pytest  # noqa: E402  (the tool and the plugin run in the project's test environment)

_SEVERITY = {"passed": 0, "skipped": 1, "failed": 2}


class PytestRecorder:
    """Label coverage with the running test and write one ledger line per finished test.

    In-process data gets the test's node id through coverage's dynamic context. Subprocesses get it
    through the COVCMP_CONTEXT environment variable, which the generated rcfile reads as the static
    context. A subprocess started with an environment that lacks either one records nothing for
    that test, so the test is written down as unmeasured instead of looking like it covers less.
    """

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.ledger = Path(env[ENV_LEDGER])
        self.tier = env.get(ENV_TIER, "")
        self.rc = env.get(ENV_RC, "")
        self.scripts = Path(env[ENV_REPO]).resolve() / "scripts" if env.get(ENV_REPO) else None
        self.context: str | None = None
        self.phases: dict[str, str] = {}
        self.uncovered_spawns: list[str] = []
        self.script_spawns: list[str] = []
        self._handle = None
        self._original_init = None

    # session
    def pytest_sessionstart(self, session):
        self.ledger.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.ledger / f"{os.getpid()}.jsonl", "a", encoding="utf-8")
        self._install_spawn_guard()

    def pytest_sessionfinish(self, session):
        if self._original_init is not None:
            subprocess.Popen.__init__ = self._original_init
            self._original_init = None
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    # per test
    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        context = item.nodeid
        coverage_object = _current_coverage()
        if coverage_object is not None:
            coverage_object.switch_context(context)
        self.context, self.phases, self.uncovered_spawns, self.script_spawns = context, {}, [], []
        os.environ[ENV_CONTEXT] = context
        try:
            return (yield)
        finally:
            os.environ.pop(ENV_CONTEXT, None)
            if coverage_object is not None:
                coverage_object.switch_context("")
            self._write(context, recorded=coverage_object is not None)
            self.context = None

    def pytest_runtest_logreport(self, report):
        if self.context is None:
            return
        outcome = "skipped" if hasattr(report, "wasxfail") else report.outcome
        if _SEVERITY.get(outcome, 2) >= _SEVERITY[self.phases.get(report.when, "passed")]:
            self.phases[report.when] = outcome

    def _write(self, context: str, *, recorded: bool) -> None:
        outcomes = set(self.phases.values()) or {"skipped"}
        outcome = "failed" if "failed" in outcomes else "skipped" if "skipped" in outcomes else "passed"
        reasons = [] if recorded else ["no-coverage-recorder"]
        record = {"nodeid": context, "tier": self.tier, "outcome": outcome, "reasons": reasons,
                  "uncovered_spawns": len(self.uncovered_spawns), "spawn_sample": self.uncovered_spawns[:SPAWN_SAMPLE],
                  "script_spawns": len(self.script_spawns), "script_sample": self.script_spawns[:SPAWN_SAMPLE],
                  "pid": os.getpid()}
        self._handle.write(json.dumps(record) + "\n")
        self._handle.flush()

    # subprocesses
    def _install_spawn_guard(self) -> None:
        original = subprocess.Popen.__init__
        signature = inspect.signature(original)
        recorder = self
        self._original_init = original

        @functools.wraps(original)
        def guarded(popen, *args, **kwargs):
            recorder._note_spawn(signature, popen, args, kwargs)
            return original(popen, *args, **kwargs)

        subprocess.Popen.__init__ = guarded

    def _note_spawn(self, signature, popen, args, kwargs) -> None:
        if self.context is None:
            return
        try:
            bound = signature.bind(popen, *args, **kwargs).arguments
            env = bound.get("env")
            argv = bound.get("args")
        except TypeError:
            bound, env, argv = {}, {}, None
        script = self._repo_script(argv, bound.get("cwd"))
        if script:
            self.script_spawns.append(script)
        effective = os.environ if env is None else env
        if effective.get(ENV_RC) == self.rc and effective.get(ENV_CONTEXT) == self.context:
            return
        first = argv if isinstance(argv, (str, bytes, os.PathLike)) else (argv[0] if argv else "")
        self.uncovered_spawns.append(os.fsdecode(first) if first else "?")


    def _repo_script(self, argv, cwd) -> str:
        """The repo's non-Python script (shell, node) this command runs, as a path inside the repo, else ''.

        Coverage measures Python only, so a test that exists to run such a script has no footprint on it.
        """
        if self.scripts is None or argv is None:
            return ""
        try:
            parts = shlex.split(argv) if isinstance(argv, str) else list(argv)
        except ValueError:
            return ""
        for part in parts:
            try:
                path = (Path(cwd or os.getcwd()) / os.fsdecode(part)).resolve()
            except (TypeError, ValueError, OSError):
                continue
            if path.suffix != ".py" and path.is_relative_to(self.scripts) and path.is_file():
                return str(path.relative_to(self.scripts.parent))
        return ""


def _current_coverage():
    try:
        import coverage
    except ImportError:
        return None
    return coverage.Coverage.current()


# ---------------------------------------------------------------------------------------------
# Running: one pytest invocation per run directory
# ---------------------------------------------------------------------------------------------


def build_rcfile(repo: Path, run_dir: Path) -> Path:
    """Write the rcfile every process of one run uses: pyproject's [tool.coverage.run] made cwd-independent.

    Subprocesses run in temporary directories, so `source` and `data_file` become absolute. The source package (office)
    is measured wherever it is imported from; the report then refuses a test that touched another checkout.
    """
    try:
        settings = dict(tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["coverage"]["run"])
    except KeyError as exc:
        raise CompareError("pyproject.toml has no [tool.coverage.run] section") from exc
    settings["source"] = [str((repo / entry).resolve()) for entry in settings.get("source", [])]
    settings["source_pkgs"] = [Path(entry).name for entry in settings["source"]]
    settings["data_file"] = str(run_dir / "parts" / ".coverage")
    lines = ["[run]", *(f"{key} = {json.dumps(value)}" for key, value in settings.items())]
    rc = run_dir / "coveragerc.toml"
    rc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rc


def tool_env(rc: Path, run_dir: Path, tier: str, repo: Path | None = None) -> dict[str, str]:
    """The environment of the pytest run: the caller's, minus state that would leak between runs."""
    drop = ("PYTEST_XDIST_", "COVCMP_", "COVERAGE_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop) and k != "PYTEST_CURRENT_TEST"}
    env.update({ENV_RC: str(rc), ENV_LEDGER: str(run_dir / "ledger"), ENV_TIER: tier, **({ENV_REPO: str(repo)} if repo else {})})
    return env


def probe_subprocess_recording(env: dict[str, str], run_dir: Path) -> str | None:
    """Return None when a fresh Python process records coverage under `env`, else why it does not."""
    parts = run_dir / "parts"
    parts.mkdir(parents=True, exist_ok=True)
    before = set(parts.glob(".coverage.*"))
    done = subprocess.run([sys.executable, "-c", "pass"], env={**env, ENV_CONTEXT: "probe"}, capture_output=True, text=True)
    made = set(parts.glob(".coverage.*")) - before
    for path in made:
        path.unlink()
    if done.returncode != 0:
        return f"the probe process failed: {done.stderr.strip()[-300:]}"
    if not made:
        return ("a subprocess recorded no coverage data: install the test extra (coverage>=7.10, whose "
                "a1_coverage.pth honours COVERAGE_PROCESS_START) into the interpreter running this tool")
    return None


def collect_test_files(paths: list[str], root: Path = ROOT) -> list[Path]:
    files: set[Path] = set()
    for entry in paths or ["tests"]:
        if "::" in entry:
            raise CompareError(f"{entry}: a group is made of whole files, not node ids")
        target = (root / entry).resolve()
        if target.is_dir():
            files.update(target.rglob("test_*.py"))
        elif target.is_file():
            files.add(target)
        else:
            raise CompareError(f"{entry}: no such test file or directory")
    return sorted(files)


def partition(files: list[Path], parts: int) -> list[list[Path]]:
    """Split files into `parts` groups of similar size, the same way every time."""
    groups: list[list[Path]] = [[] for _ in range(parts)]
    weight = [0] * parts
    for path in sorted(files, key=lambda p: (-p.stat().st_size, str(p))):
        lightest = min(range(parts), key=lambda i: (weight[i], i))
        groups[lightest].append(path)
        weight[lightest] += path.stat().st_size
    return [sorted(group) for group in groups]


def parse_group(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)/(\d+)", text)
    if not match or not 1 <= int(match.group(1)) <= int(match.group(2)):
        raise CompareError(f"--group {text!r}: expected I/N with 1 <= I <= N")
    return int(match.group(1)), int(match.group(2))


def revision_stamp(repo: Path) -> dict[str, str]:
    """Identify the tree the data was recorded on: HEAD plus a digest of uncommitted changes."""
    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        return done.stdout if done.returncode == 0 else ""
    return {"head": git("rev-parse", "HEAD").strip(),
            "diff": hashlib.sha256(git("diff", "HEAD").encode()).hexdigest()[:16]}


def combine_parts(run_dir: Path) -> tuple[int, list[str]]:
    """Merge a run's per-process data files into run_dir/coverage.db; return (files merged, warnings)."""
    import coverage
    from coverage.data import combine_parallel_data

    parts = run_dir / "parts"
    count = len(list(parts.glob(".coverage.*")))
    warnings: list[str] = []
    data = coverage.CoverageData(basename=str(parts / ".coverage"), warn=warnings.append)
    if count:
        combine_parallel_data(data, data_paths=[str(parts)], keep=False)
    data.close()
    merged = parts / ".coverage"
    if merged.exists():
        merged.replace(run_dir / "coverage.db")
    return count, warnings


def cmd_run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    data_dir = Path(args.data_dir).resolve()
    selection = list(args.paths)
    label = args.tier
    if args.group:
        index, parts = parse_group(args.group)
        files = partition(collect_test_files(selection, repo), parts)[index - 1]
        selection = [str(path) for path in files]
        label = f"{args.tier}-g{index}of{parts}"
        if not files:
            raise CompareError(f"group {args.group} holds no test files")
    run_dir = data_dir / "runs" / f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{label}-{os.getpid()}"
    (run_dir / "ledger").mkdir(parents=True)
    rc = build_rcfile(repo, run_dir)
    env = tool_env(rc, run_dir, args.tier, repo)
    problem = probe_subprocess_recording(env, run_dir)
    if problem:
        raise CompareError(problem)
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", str(args.workers), "--dist", "worksteal",
               *TIER_ARGS[args.tier], *(["-k", args.keyword] if args.keyword else []), *(selection or ["tests"]), *args.pytest_args]
    meta = {"tier": args.tier, "label": label, "repo_root": str(repo), "command": command, **revision_stamp(repo),
            "started": time.time(), "status": "running"}
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"coverage_compare: {' '.join(command)}\ncoverage_compare: run {run_dir}", flush=True)
    code = subprocess.run(command, cwd=repo, env=env).returncode
    merged, warnings = combine_parts(run_dir)
    meta.update(exit_code=code, parts=merged, damaged=bool(warnings), warnings=warnings, finished=time.time(),
                status="complete" if code in (0, 1) else "incomplete")
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"coverage_compare: pytest exit {code}, {merged} coverage data files merged"
          f"{', DAMAGED: ' + '; '.join(warnings) if warnings else ''}", flush=True)
    # Failing tests are recorded as unmeasured; only a run that could not finish is an error here.
    return 0 if code in (0, 1) else code


def cmd_groups(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    for number, files in enumerate(partition(collect_test_files(args.paths, repo), args.parts), 1):
        print(f"{number}/{args.parts}: {len(files)} files, {sum(p.stat().st_size for p in files)} bytes")
        for path in files:
            print(f"  {path.relative_to(repo)}")
    return 0


# ---------------------------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------------------------


@dataclass
class Run:
    path: Path
    meta: dict
    records: list[dict]

    @property
    def tier(self) -> str:
        return self.meta["tier"]

    @property
    def db(self) -> Path:
        return self.path / "coverage.db"


@dataclass
class Verdict:
    nodeid: str
    status: str            # unique | duplicate | unmeasured
    reason: str = ""
    new_arcs: int = 0
    sample: list[str] = field(default_factory=list)


def load_runs(data_dir: Path) -> list[Run]:
    runs = []
    for meta_file in sorted((data_dir / "runs").glob("*/meta.json")):
        records = []
        for ledger in sorted((meta_file.parent / "ledger").glob("*.jsonl")):
            records += [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        runs.append(Run(meta_file.parent, json.loads(meta_file.read_text(encoding="utf-8")), records))
    if not runs:
        raise CompareError(f"no runs under {data_dir / 'runs'}: record some with 'run' first")
    return runs


def record_problem(record: dict) -> str:
    """Why a ledger record cannot vouch for its test's footprint ('' when it can)."""
    if record["outcome"] != "passed":
        return f"not-passed: {record['outcome']}"
    if record["reasons"]:
        return ", ".join(record["reasons"])
    if record["uncovered_spawns"]:
        return f"subprocess-without-coverage: {record['uncovered_spawns']} spawn(s), e.g. {', '.join(record['spawn_sample'])}"
    if record.get("script_spawns"):
        return f"runs-uncovered-script: {record['script_spawns']} spawn(s), e.g. {', '.join(record['script_sample'])}"
    return ""


def _open(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        has_arcs = con.execute("select value from meta where key = 'has_arcs'").fetchone()
        con.execute("select 1 from arc limit 1")
    except sqlite3.DatabaseError as exc:
        raise CompareError(f"{db}: not a coverage data file ({exc})") from exc
    if not has_arcs or not int(has_arcs[0]):
        raise CompareError(f"{db}: recorded lines without branches; run with branch = true")
    return con


def _arc_rows(db: Path, repo_root: str, wanted):
    """Yield (context, key, from, to) for rows whose context `wanted` accepts; key is None outside the repo."""
    if not db.is_file():  # the run recorded nothing: its tests have no footprint, and the default tier gains no coverage from it
        return
    con = _open(db)
    roots = {repo_root, os.path.realpath(repo_root)}
    prefixes = tuple(f"{root}{os.sep}" for root in roots)  # the key is the path inside the repo, so two checkouts compare
    files = {}
    for file_id, path in con.execute("select id, path from file"):
        files[file_id] = next((path[len(prefix):] for prefix in prefixes if path.startswith(prefix)), None)
    contexts = {cid: name for cid, name in con.execute("select id, context from context") if wanted(name)}
    for context_id, file_id, source, target in con.execute("select context_id, file_id, fromno, tono from arc"):
        name = contexts.get(context_id)
        if name is not None:
            yield name, files[file_id], source, target
    con.close()


def scrub_lines(repo_root: str, sites=SCRUB_SITES) -> dict[str, dict[int, str]]:
    """Map each scrubbing file to {line number: its text}; a site that matches nothing means this list is stale."""
    found: dict[str, dict[int, str]] = {}
    for relative, pattern in sites:
        path = Path(repo_root) / relative
        text = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        hits = {number: line.strip() for number, line in enumerate(text, 1) if re.search(pattern, line)}
        if not hits:
            raise CompareError(f"no line of {path} matches {pattern!r}: the scrubbing site moved; update SCRUB_SITES")
        found.setdefault(relative, {}).update(hits)
    return found


def process_baselines(run: Run, pid_of: dict[str, object]) -> tuple[dict[object, set[tuple[str, int, int]]], set[object]]:
    """Per pytest process of one slow run: the arcs most of its tests record, and the processes too small to tell.

    The ledger gives each test's process; a test's subprocesses share its context, so this counts a test once.
    """
    members: dict[object, set[str]] = defaultdict(set)
    counts: dict[object, dict[tuple[str, int, int], int]] = defaultdict(lambda: defaultdict(int))
    for name, key, source, target in _arc_rows(run.db, run.meta["repo_root"], lambda name: name in pid_of):
        if key is not None:
            members[pid_of[name]].add(name)
            counts[pid_of[name]][(key, source, target)] += 1
    baseline = {pid: {arc for arc, seen in arcs.items() if seen >= BASELINE_SHARE * len(members[pid])} for pid, arcs in counts.items()}
    return baseline, {pid for pid, names in members.items() if len(names) < BASELINE_MIN_TESTS}


def compare(data_dir: Path, *, allow_mixed_revisions: bool = False, scrub_sites=SCRUB_SITES) -> tuple[list[Verdict], dict]:
    runs = load_runs(data_dir)
    stamps = {(run.meta.get("head"), run.meta.get("diff")) for run in runs}
    if len(stamps) > 1 and not allow_mixed_revisions:
        raise CompareError("the runs were recorded on different trees (head/diff): " + "; ".join(
            f"{run.path.name}={run.meta.get('head', '')[:8]}/{run.meta.get('diff')}" for run in runs)
            + ". Re-record them, or pass --allow-mixed-revisions")

    # The default tier's footprint: its passing tests, plus the contextless rows (collection, fixtures and
    # import-time code every process runs before any test), which the slow tier's subprocesses record per test.
    default_runs = [r for r in runs if r.tier == "default"]
    good_default = {rec["nodeid"] for r in default_runs for rec in r.records if rec["outcome"] == "passed"}
    covered: set[tuple[str, int, int]] = set()
    for run in default_runs:
        for _, key, source, target in _arc_rows(run.db, run.meta["repo_root"], lambda name: name == "" or name in good_default):
            if key is not None:
                covered.add((key, source, target))

    slow_runs = [r for r in runs if r.tier == "slow"]
    problems: dict[str, str] = {}  # node id -> why it is unmeasured ('' when its records all vouch for it)
    for run in slow_runs:
        damaged = "damaged-run: some coverage data files were unreadable" if run.meta.get("damaged") else ""
        for rec in run.records:
            if not problems.get(rec["nodeid"]):
                problems[rec["nodeid"]] = record_problem(rec) or damaged
    new_arcs: dict[str, int] = defaultdict(int)
    samples: dict[str, list[str]] = defaultdict(list)
    seen: set[str] = set()
    foreign: set[str] = set()
    scrubbed: dict[str, str] = {}  # node id -> the scrubbing statement it ran
    thin: set[str] = set()  # node ids whose process ran too few tests to separate fixture arcs from its own
    for run in slow_runs:
        sites = scrub_lines(run.meta["repo_root"], scrub_sites)
        pid_of = {rec["nodeid"]: rec.get("pid") for rec in run.records}
        baseline, thin_pids = process_baselines(run, pid_of)
        for name, key, source, target in _arc_rows(run.db, run.meta["repo_root"], lambda name: name in pid_of):
            pid = pid_of[name]
            if key is None:
                seen.add(name)
                foreign.add(name)
                continue
            if target in sites.get(key, ()):
                scrubbed.setdefault(name, f"{key}:{target}")
                seen.add(name)
            if (key, source, target) not in baseline[pid]:
                seen.add(name)
                if pid in thin_pids:
                    thin.add(name)
            if (key, source, target) not in covered:
                new_arcs[name] += 1
                if len(samples[name]) < 5:
                    samples[name].append(f"{key}:{source}->{target}")

    verdicts = []
    for nodeid in sorted(problems):
        reason = problems[nodeid] or ("no-data: no arc beyond the ones every test of its process records (shared fixtures)"
                                      if nodeid not in seen and not new_arcs[nodeid] else
                                      "foreign-source: it ran office code from another checkout" if nodeid in foreign else
                                      f"env-scrubbed-process: it ran {scrubbed[nodeid]}, which starts processes that record no coverage"
                                      if nodeid in scrubbed else
                                      f"too-few-tests: its process ran fewer than {BASELINE_MIN_TESTS} tests that recorded arcs, "
                                      "so fixture arcs cannot be told from its own" if nodeid in thin else "")
        if reason:
            verdicts.append(Verdict(nodeid, "unmeasured", reason))
        elif new_arcs[nodeid]:
            verdicts.append(Verdict(nodeid, "unique", new_arcs=new_arcs[nodeid], sample=samples[nodeid]))
        else:
            verdicts.append(Verdict(nodeid, "duplicate"))
    summary = {"repo_root": runs[0].meta["repo_root"], "runs": [run.path.name for run in runs],
               "runs_without_data": [run.path.name for run in runs if not run.db.is_file()],
               "default_tests": len(good_default), "default_arcs": len(covered), "head": sorted(stamp[0] or "" for stamp in stamps)}
    return verdicts, summary


def manifest_ids(repo: Path) -> set[str]:
    """Node ids listed in the repository's tests/slow_tests.txt ('<marker> <seconds> <node id>' per line)."""
    path = repo / "tests" / "slow_tests.txt"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return {fields[2].strip() for line in lines if line.strip() and not line.startswith("#") and len(fields := line.split(None, 2)) == 3}


def cmd_report(args: argparse.Namespace) -> int:
    verdicts, summary = compare(Path(args.data_dir).resolve(), allow_mixed_revisions=args.allow_mixed_revisions)
    counts = {status: sum(v.status == status for v in verdicts) for status in ("unique", "duplicate", "unmeasured")}
    for name in summary["runs_without_data"]:
        print(f"warning: run {name} recorded no coverage data")
    print(f"default tier: {summary['default_tests']} passing tests cover {summary['default_arcs']} arcs")
    not_run = sorted(manifest_ids(Path(summary["repo_root"])) - {v.nodeid for v in verdicts})
    print(f"slow tier: {len(verdicts)} tests: " + ", ".join(f"{n} {status}" for status, n in counts.items()))
    print(f"tests/slow_tests.txt lists {len(not_run)} more tests with no recorded run; they are not classified")
    shown = set(filter(None, args.show.split(",")))
    for status in ("unique", "duplicate", "unmeasured"):
        if status in shown:
            print(f"\n{status}:")
            for v in (v for v in verdicts if v.status == status):
                detail = v.reason or (f"{v.new_arcs} arcs the default tier misses, e.g. {v.sample[0]}" if v.sample else "")
                print(f"  {v.nodeid}" + (f"  [{detail}]" if detail else ""))
    if args.json:
        payload = {**summary, "counts": counts, "tests": [vars(v) for v in verdicts], "not_run": not_run}
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\nwrote {args.json}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="where runs are recorded (default .scratch/coverage-compare)")
    parser.add_argument("--repo", default=str(ROOT), help="the checkout to run tests in (default: this one)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="record per-test coverage for one tier, or one chunk of it")
    run.add_argument("--tier", choices=TIERS, required=True)
    run.add_argument("--group", help="I/N: run only the I-th of N similar-sized groups of test files")
    run.add_argument("-k", dest="keyword", help="pytest -k expression")
    run.add_argument("-n", "--workers", type=int, default=2, help="pytest-xdist workers (default 2; 0 runs in one process)")
    run.add_argument("paths", nargs="*", help="test files or directories (default tests)")
    run.set_defaults(func=cmd_run)
    groups = sub.add_parser("groups", help="print the file groups --group I/N would run")
    groups.add_argument("parts", type=int)
    groups.add_argument("paths", nargs="*")
    groups.set_defaults(func=cmd_groups)
    report = sub.add_parser("report", help="classify the recorded slow tests against the recorded default tier")
    report.add_argument("--json", help="also write every verdict to this file")
    report.add_argument("--show", default="duplicate,unmeasured", help="comma list of unique,duplicate,unmeasured to print")
    report.add_argument("--allow-mixed-revisions", action="store_true")
    report.set_defaults(func=cmd_report)
    argv = list(sys.argv[1:] if argv is None else argv)
    extra = argv[argv.index("--") + 1:] if "--" in argv else []  # after --: extra pytest arguments, passed through
    args = parser.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    args.pytest_args = extra
    try:
        return args.func(args)
    except CompareError as exc:
        print(f"coverage_compare: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
