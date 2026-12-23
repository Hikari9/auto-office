#!/usr/bin/env python3
"""Lock waits under load (#1716): N runs issue real `office` commands at once, and every wait is put down to what held
the lock: the same run, another run, or a machine-wide transaction.

    scripts/storage_bench.py --backend sqlite --runs 12
    scripts/storage_bench.py --backend postgres --runs 12 --machine-wide --json

Everything is in a throwaway home, with the fake harnesses of the test suite and an external worker launcher, so no
harness or model is called. It needs a source checkout; `--backend postgres` starts a throwaway cluster.

Each run is one process in its own repository. Once all have started, each submits and approves a plan, dispatches its
tasks one by one between status, context and queue commands, and repeats those commands until the time is up.
`--machine-wide` adds a process that keeps taking the machine-wide lock until the last run has ended. The waits of the
job processes Office starts are measured too.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "src" / "office").is_dir():
    sys.path.insert(0, str(ROOT / "src"))

WAITED = 0.001  # a shorter acquisition did not wait for anyone
SLOW_STATEMENT = 0.2  # a row lock is waited for inside a statement
MACHINE_HOLD, MACHINE_PAUSE = 0.02, 0.2
TASKS = 3
HARNESSES = ("codex", "claude", "agy")
FAKE_AGENT = ROOT / "tests" / "v31" / "fake_agent.py"
_SCRUB = ("OFFICE_RUN_ID", "OFFICE_DISPATCH_ID", "OFFICE_SESSION_ID", "AUTO_OFFICE_RUNS_DB", "HERDR_PANE_ID",
          "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")


# ------------------------------------------------------------------ recording, inside a worker


def _record(log, **entry) -> None:
    log.write(json.dumps({"pid": os.getpid(), **entry}) + "\n")
    log.flush()


def _watch(log) -> None:
    """Time every write transaction of this process: asked for, held from, released."""
    from office.storage import postgres, sqlite

    real_sqlite = sqlite.SqliteBackend.write_transaction

    @contextlib.contextmanager
    def sqlite_transaction(self, con, *, run_id, rules):
        asked, held = time.monotonic(), None
        try:
            with real_sqlite(self, con, run_id=run_id, rules=rules):
                held = time.monotonic()
                yield
        finally:
            _record(log, run=run_id, rules=list(rules), machine=run_id is None and not rules, asked=asked,
                    held=held, released=time.monotonic())

    sqlite.SqliteBackend.write_transaction = sqlite_transaction

    begin, end, run = postgres.Connection._begin, postgres.Connection._end, postgres.Connection._run

    def pg_begin(self, scope):
        asked = time.monotonic()
        try:
            begin(self, scope)
        except BaseException:
            _record(log, run=scope.run_id, rules=list(scope.rules), machine=scope.exclusive, asked=asked, held=None,
                    released=time.monotonic())
            raise
        self._bench = {"run": scope.run_id, "rules": list(scope.rules), "machine": scope.exclusive, "asked": asked,
                       "held": time.monotonic()}

    def pg_end(self, how):
        try:
            return end(self, how)
        finally:
            if entry := self.__dict__.pop("_bench", None):
                _record(log, **entry, released=time.monotonic())

    def pg_run(self, sql, *args, **kwargs):
        started = time.monotonic()
        try:
            return run(self, sql, *args, **kwargs)
        finally:
            if time.monotonic() - started > SLOW_STATEMENT and "pg_advisory" not in sql:
                _record(log, statement=sql[:160], asked=started, held=time.monotonic())

    postgres.Connection._begin, postgres.Connection._end, postgres.Connection._run = pg_begin, pg_end, pg_run


def _office(*argv: str) -> tuple[int, str]:
    from office import cli
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code or 0, out.getvalue()


def _plan() -> str:
    tasks = "".join(f"""### T{i}: Add m{i}
scope: m{i}.py
depends: none
checks: python3 -c "import m{i}"
task_size: S
task_size_rationale: one new module with a single import check and no other callers
accept:
- m{i} imports
visual: none

""" for i in range(1, TASKS + 1))
    return f"# Plan\n\n## Requirements\ndone:\n- the modules exist\nblast_radius: repo\n\n## Tasks\n{tasks}"


def _light(run_id: str, turn: int) -> list[tuple[str, ...]]:
    ref = ("--run", run_id)
    return [("status", *ref), ("queue", "pause", *ref), ("context", *ref), ("queue", "resume", *ref),
            ("queue", "priority", "high" if turn % 2 else "low", *ref), ("queue", "demote", *ref), ("queue", "list")]


def _lifecycle(run_id: str) -> list[tuple[str, ...]]:
    """The writes a run makes once: its plan, the approval, then each dispatch with other commands between them."""
    ref = ("--run", run_id)
    steps = [("submit", *ref), ("approve", *ref, "plan", "--quote", "approved")]
    for task in range(1, TASKS + 1):
        steps += [("dispatch", *ref, f"T{task}"), *_light(run_id, task)]
    return steps


def worker(root: Path, index: int, seconds: float) -> None:
    """One run: start it, then drive it until the time is up and its lifecycle is done."""
    repo = root / f"repo-{index}"
    os.chdir(repo)
    with open(root / f"waits-{index}.jsonl", "w", encoding="utf-8") as log:
        code, out = _office("start", f"bench goal {index}", "--gear", "S", "--planner", "inline")
        if code:
            sys.exit(f"office start failed:\n{out}")
        run_id = next(line.split()[0] for line in out.splitlines() if " planning |" in line)
        draft = repo / ".office" / "plans" / run_id / "PLAN.md"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(_plan(), encoding="utf-8")
        print("ready", flush=True)
        sys.stdin.readline()
        _watch(log)
        stop, turn, commands, failed, done = time.monotonic() + seconds, 0, 0, [], []

        def issue(argv: tuple[str, ...]) -> None:
            nonlocal commands
            code, out = _office(*argv)
            commands += 1
            if code:
                failed.append({"command": " ".join(argv), "exit": code, "output": out[-400:]})
            else:
                done.append(argv[0])

        for argv in _lifecycle(run_id):
            issue(argv)
        while time.monotonic() < stop:
            for argv in _light(run_id, turn):
                issue(argv)
            turn += 1
        _record(log, commands=commands, failed=failed[:5], failures=len(failed), dispatched=done.count("dispatch"))


def setup() -> None:
    """Record the user's trust in the fake routes, so that dispatch finds one."""
    from office import candidates, db, paths, routing, scoring
    with contextlib.closing(db.connect()) as con:
        for role in ("executor", "code_reviewer", "visual_reviewer", "integration_reviewer"):
            for candidate in candidates.build_candidates(con, role, probe=False)[0]:
                scoring.record_trust_act(paths.runs_db(), routing.candidate_id(candidate), "proven", "user",
                                         "storage bench: fake route")


def machine_wide(root: Path) -> None:
    """Take the machine-wide lock over and over, as a move, a verify or an unscoped writer would, until stdin closes:
    bench() closes it once every run process has ended, and it closes by itself if bench() dies."""
    from office import db
    with open(root / "waits-machine.jsonl", "w", encoding="utf-8") as log:
        con = db.connect()
        print("ready", flush=True)
        sys.stdin.readline()
        _watch(log)
        ended = threading.Event()
        threading.Thread(target=lambda: (sys.stdin.read(), ended.set()), daemon=True).start()
        done, last = 0, False
        while not last:
            last = ended.is_set()  # so that one transaction starts after the last run has ended
            with db.transaction(con):
                con.execute("INSERT INTO schema_meta(key, value) VALUES('storage_bench', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(done),))
                time.sleep(MACHINE_HOLD)
            done += 1
            ended.wait(MACHINE_PAUSE)
        _record(log, machine_wide=done)


# ------------------------------------------------------------------ analysis


def _conflicts(a: dict, b: dict, one_writer: bool) -> bool:
    return (one_writer or a["machine"] or b["machine"] or (a["run"] is not None and a["run"] == b["run"])
            or bool(set(a["rules"]) & set(b["rules"])))


def _end_of_wait(e: dict) -> float:
    """When it got the lock, or gave up."""
    return e["held"] if e["held"] is not None else e["released"]


def _around(wait: dict, cause: str, holders: list[dict], transactions: list[dict], entries: list[dict]) -> dict:
    """One wait with what was going on: who held a conflicting lock, the machine-wide requests queued meanwhile and
    the slow statements near it. Times are in seconds from when the wait began."""
    start, got = wait["asked"], _end_of_wait(wait)

    def seen(e: dict) -> dict:
        times = {key: None if e[key] is None else round(e[key] - start, 3) for key in ("asked", "held", "released")}
        return {"pid": e["pid"], "run": e["run"], "rules": e["rules"], "machine": e["machine"], **times}

    queued = [e for e in transactions if e["machine"] and e is not wait and e["asked"] < got
              and _end_of_wait(e) > start]
    near = [{"pid": e["pid"], "asked": round(e["asked"] - start, 3), "held": round(e["held"] - start, 3),
             "sql": e["statement"]} for e in entries
            if "statement" in e and e["asked"] < got + SLOW_STATEMENT and e["held"] > start - SLOW_STATEMENT]
    return {"cause": cause, "seconds": round(got - start, 3), **seen(wait),
            "holders": [seen(h) for h in sorted(holders, key=lambda h: h["held"])],
            "queued_machine_wide": [seen(e) for e in queued], "statements": near}


def analyse(entries: list[dict], backend: str) -> dict:
    """Waits by cause. SQLite has one writer, so every other transaction conflicts with every one."""
    longest = None  # of the waits another run or a machine-wide transaction had a part in
    transactions = [e for e in entries if "released" in e]
    waits: dict[str, list[float]] = {"same run": [], "other run": [], "machine-wide": [], "unattributed": [],
                                     "of a machine-wide transaction": []}
    for w in transactions:
        got = _end_of_wait(w)
        seconds = got - w["asked"]
        if seconds <= WAITED:
            continue
        holders = [h for h in transactions if h["pid"] != w["pid"] and h["held"] is not None and h["held"] < got
                   and h["released"] > w["asked"] and _conflicts(w, h, backend == "sqlite")]
        if w["machine"]:
            cause = "of a machine-wide transaction"
        elif any(h["machine"] for h in holders):
            cause = "machine-wide"
        elif any(h["run"] != w["run"] for h in holders):
            cause = "other run"
        else:
            cause = "same run" if holders else "unattributed"
        waits[cause].append(seconds)
        if cause != "same run" and (longest is None or seconds > longest[0]):
            longest = (seconds, w, cause, holders)
    statements = [e["held"] - e["asked"] for e in entries if "statement" in e]
    return {
        "transactions": len(transactions),
        "gave_up": sum(1 for t in transactions if t["held"] is None),
        "commands": sum(e.get("commands", 0) for e in entries),
        "dispatched": sum(e.get("dispatched", 0) for e in entries),
        "failed_commands": sum(e.get("failures", 0) for e in entries),
        "failures": [f for e in entries for f in e.get("failed", [])][:5],
        "machine_wide_done": sum(e.get("machine_wide", 0) for e in entries),
        "slow_statements": len(statements),
        "slowest_statement": round(max(statements, default=0.0), 3),
        "waits": {cause: {"count": len(found), "median": round(statistics.median(found), 4) if found else 0.0,
                          "max": round(max(found, default=0.0), 3)} for cause, found in waits.items()},
        "longest": _around(*longest[1:], transactions, entries) if longest else None,
    }


def _load() -> list[float] | None:
    return [round(n, 1) for n in os.getloadavg()] if hasattr(os, "getloadavg") else None


def report_longest(result: dict) -> str:
    """The longest wait of a round and what was going on around it, for a failure of the load test."""
    def line(t: dict) -> str:
        held = "gave up" if t["held"] is None else f"held {t['held']:+.3f}"
        return (f"  pid {t['pid']} run {t['run'] or '-'} {'machine-wide ' if t['machine'] else ''}"
                f"rules {','.join(t['rules']) or '-'}: asked {t['asked']:+.3f} {held} released {t['released']:+.3f}")

    lines = [f"host load (1, 5, 15 min) before {result.get('load_before')} after {result.get('load_after')}, "
             f"{os.cpu_count()} cores"]
    if not (wait := result["longest"]):
        return "\n".join([*lines, "no wait was recorded"])
    lines += [f"longest wait {wait['seconds']:.3f} s, cause {wait['cause']}; times are seconds from when it began:",
              line(wait)]
    for title, found in (("conflicting holders", wait["holders"]),
                         ("queued machine-wide requests", wait["queued_machine_wide"])):
        lines += [f"{title}: {len(found)}", *map(line, found)]
    lines.append(f"statements over {SLOW_STATEMENT} s near it: {len(wait['statements'])}")
    lines += [f"  pid {s['pid']} {s['asked']:+.3f} to {s['held']:+.3f}: {s['sql']}" for s in wait["statements"]]
    return "\n".join(lines)


# ------------------------------------------------------------------ the parent


def watch_job() -> None:
    """Called at start-up in each job process Office spawns: record its waits beside the workers'."""
    if "_job" in sys.orig_argv:
        log = open(Path(os.environ["OFFICE_BENCH_ROOT"]) / f"waits-job-{os.getpid()}.jsonl", "w", encoding="utf-8")
        _watch(log)


def _environment(root: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB}
    home, tools, hook = root / "home", root / "bin", root / "hook"
    for folder in (home, tools, hook):
        folder.mkdir()
    (hook / "sitecustomize.py").write_text("import storage_bench\nstorage_bench.watch_job()\n", encoding="utf-8")
    for name in HARNESSES:  # the only harnesses on PATH
        (tools / name).write_text(f"#!{sys.executable}\nimport os, runpy\nos.environ['FAKE_HARNESS'] = '{name}'\n"
                                  f"runpy.run_path({str(FAKE_AGENT)!r}, run_name='__main__')\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    (tools / "git").symlink_to(shutil.which("git"))
    paths = [str(hook), str(Path(__file__).resolve().parent), str(ROOT / "src"), env.get("PYTHONPATH", "")]
    env.update(HOME=str(home), USERPROFILE=str(home), OFFICE_DATA_HOME=str(root / "data"),
               OFFICE_STATE_HOME=str(root / "state"), OFFICE_USER_CONFIG=str(root / "user.yaml"),
               OFFICE_QUOTA_PROBE="off", OFFICE_WORKER_LAUNCHER="external", OFFICE_BENCH_ROOT=str(root),
               PATH=os.pathsep.join([str(tools), "/usr/bin", "/bin"]),
               PYTHONPATH=os.pathsep.join(p for p in paths if p))
    return env


def _repository(path: Path, env: dict) -> None:
    path.mkdir()
    git = ["git", "-C", str(path), "-c", "user.email=bench@example.invalid", "-c", "user.name=bench"]
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "start"]):
        subprocess.run([*git, *args], check=True, env=env, capture_output=True)


def bench(backend: str, runs: int, seconds: float = 5.0, *, machine: bool = False, cluster=None) -> dict:
    """One measured round. `cluster` is a started tests.pg_cluster.Cluster to use for postgres."""
    root = Path(tempfile.mkdtemp(prefix="office-bench-"))
    own_cluster = None
    processes: list[subprocess.Popen] = []
    try:
        env = _environment(root)
        (root / "data").mkdir()
        if backend == "postgres":
            if cluster is None:
                sys.path.insert(0, str(ROOT))
                from tests import pg_cluster
                cluster = own_cluster = pg_cluster.Cluster()
                own_cluster.start()
            config = cluster.config(cluster.create_database())
        else:
            config = {"backend": "sqlite"}
        (root / "data" / "storage.json").write_text(json.dumps(config), encoding="utf-8")
        for index in range(runs):
            _repository(root / f"repo-{index}", env)
        first = subprocess.run([sys.executable, __file__, "--setup"], cwd=root / "repo-0", env=env,
                               capture_output=True, text=True, timeout=300)
        if first.returncode:
            raise RuntimeError(first.stderr[-2000:])

        def spawn(*args: str) -> subprocess.Popen:
            proc = subprocess.Popen([sys.executable, __file__, *args, "--root", str(root), "--seconds", str(seconds)],
                                    env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=open(root / f"stderr-{len(processes)}", "w"), text=True)
            processes.append(proc)
            if proc.stdout.readline().strip() != "ready":
                proc.wait(30)
                raise RuntimeError((root / f"stderr-{len(processes) - 1}").read_text()[-2000:])
            return proc

        for index in range(runs):  # one at a time: starting is setup, not the load measured
            spawn("--worker", str(index))
        if machine:
            spawn("--machine-process")
        load_before = _load()
        for proc in processes:
            proc.stdin.write("go\n")
            proc.stdin.flush()
        for number, proc in enumerate(processes):
            if number == runs:  # the machine process, spawned last: every run has ended
                proc.stdin.close()
            if proc.wait(seconds + 300):
                raise RuntimeError((root / f"stderr-{number}").read_text()[-2000:])
        load_after = _load()
        entries = [json.loads(line) for path in sorted(root.glob("waits-*.jsonl"))
                   for line in path.read_text(encoding="utf-8").splitlines() if line.endswith("}")]
        return {"backend": backend, "runs": runs, "seconds": seconds, "machine_wide": machine,
                "load_before": load_before, "load_after": load_after, **analyse(entries, backend)}
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)
        if own_cluster is not None:
            own_cluster.destroy()
        shutil.rmtree(root, ignore_errors=True)


def render(result: dict) -> str:
    lines = [f"{result['backend']}, {result['runs']} runs, at least {result['seconds']:g} s"
             + (", machine-wide transactions throughout" if result["machine_wide"] else ""),
             f"  {result['commands']} commands ({result['failed_commands']} failed, {result['dispatched']} dispatches), "
             f"{result['transactions']} write transactions, {result['gave_up']} gave up"]
    for cause, wait in result["waits"].items():
        lines.append(f"  wait {cause:<30} {wait['count']:>6} waits   median {wait['median'] * 1000:8.1f} ms   "
                     f"max {wait['max'] * 1000:8.1f} ms")
    if result["machine_wide"]:
        lines.append(f"  {result['machine_wide_done']} machine-wide transactions completed")
    for failure in result["failures"]:
        lines.append(f"  failed: office {failure['command']}: {failure['output'].strip()[-160:]}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--backend", choices=("sqlite", "postgres"), default="sqlite")
    parser.add_argument("--runs", type=int, nargs="+", default=[4, 8, 12, 16])
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--machine-wide", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--machine-process", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--setup", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.setup:
        setup()
    elif args.worker is not None:
        worker(args.root, args.worker, args.seconds)
    elif args.machine_process:
        machine_wide(args.root)
    elif not FAKE_AGENT.is_file():
        parser.error("this needs an Auto Office source checkout: its fake harnesses are under tests/")
    else:
        for runs in args.runs:
            result = bench(args.backend, runs, args.seconds, machine=args.machine_wide)
            print(json.dumps(result) if args.json else render(result), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
