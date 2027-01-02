"""#938: the revert-and-fail proof of a new run's self-review, run by Office, never by the executor.
Each medium or high fix in the ledger names one test. Office runs that test alone on two disposable
checkouts of the task's commit: with the task's modified non-test files reverted (source and data, #1373) it must fail (a test
failure; any collection error, usage error, timeout or missing command does not count), and unreverted it must pass.
Source files the task adds are never deleted by the revert. A fix that lives in one of them cannot be reverted,
so when the test passes with the revert and the task adds non-test source, the proof is exempt, not passed.
The test runs with the task check that can run it (#1878): a `node --test` check for a JavaScript test, else the pytest
check. A task with no named test, or with neither kind of check, records an exemption: nothing is left to prove, so
nothing is blocked. A named test that no check can run is refused with the options. The executor's worktree and index
are never touched.
"""
from __future__ import annotations
import fnmatch
import os
import posixpath
import re
import shlex
import subprocess
import tempfile
import uuid
from pathlib import Path
from office import briefs, contract, db, gates, paths, portable, state, submit
from office.util import now_iso, sha256_obj
_SOURCE_SUFFIXES = frozenset((".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".go", ".rs", ".java", ".kt",
                              ".c", ".cc", ".cpp", ".h", ".cs", ".rb", ".php", ".swift",
                              ".sh", ".bash", ".sql", ".vue", ".svelte", ".html", ".css", ".scss", ".sass",
                              ".astro", ".dart", ".graphql", ".proto",
                              ".lava", ".liquid", ".j2", ".jinja", ".jinja2", ".hbs", ".mustache", ".erb",
                              ".twig", ".njk", ".ejs", ".tpl"))
_PYTEST = re.compile(r"\bpytest\b")
# Selectors and workers: the named test runs alone, in-process. xdist's distribution options go with -n.
_DROP_WITH_VALUE = frozenset(("-k", "-m", "-n", "--numprocesses", "--dist", "--maxprocesses", "--tx"))
_KEEP_WITH_VALUE = frozenset(("-p", "-c", "-o", "-W", "-r", "--rootdir", "--override-ini", "--confcutdir",
                              "--import-mode", "--basetemp", "--ignore", "--ignore-glob", "--deselect", "--maxfail",
                              "--durations", "--tb", "--color", "--log-level", "--log-cli-level", "--log-file",
                              "--log-format", "--junitxml", "--capture", "--timeout", "--cov-report", "--cov-config",
                              "--reruns", "--randomly-seed", "--html", "--hypothesis-profile",
                              "--hypothesis-seed"))  # options whose next word is theirs
_FLAGS = frozenset(("--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw", "--stepwise",
                    "--exitfirst", "--strict-markers", "--strict-config", "--strict", "--no-header", "--no-summary",
                    "--showlocals", "--runxfail", "--verbose", "--quiet", "--all", "--disable-warnings",
                    "--cache-clear", "--setup-show", "--fulltrace", "--no-cov", "--doctest-modules",
                    "--integration", "--slow", "--legacy"))  # long options known to take no value
_ENVIRONMENT_EXITS = frozenset((126, 127))  # a command that cannot run or is not found
_PYTEST_ENVIRONMENT_EXITS = frozenset((2, 3, 4))  # pytest's interrupted, internal and usage errors
_TAIL_LINES = 20
_SHELL_OPERATORS = frozenset(("&&", "||", ";", "|"))
_MAX_SECONDS = 120
_MAX_TESTS = 5
_PYTEST_TEST_FAILED = 1  # pytest's exit code for "tests ran and some failed"
_VERSION = "main-proof-9"
_NODE_TESTS = frozenset((".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"))  # the files `node --test` can run
# node options whose next word is theirs. The dropped ones select tests, report, or fail a run for its coverage.
_NODE_DROP_WITH_VALUE = frozenset(("--test-name-pattern", "--test-skip-pattern", "--test-reporter",
                                   "--test-reporter-destination", "--test-shard", "--test-coverage-include",
                                   "--test-coverage-exclude", "--test-coverage-lines", "--test-coverage-branches",
                                   "--test-coverage-functions", "--test-rerun-failures"))
_NODE_DROP = frozenset(("--test", "--watch", "--test-only", "--experimental-test-coverage", "--test-update-snapshots"))
_NODE_KEEP_WITH_VALUE = frozenset(("-r", "--require", "--import", "--loader", "--experimental-loader", "-C",
                                   "--conditions", "--env-file", "--env-file-if-exists", "--test-timeout",
                                   "--test-concurrency", "--test-isolation", "--test-global-setup"))
_NODE_DEFAULT_TEST = re.compile(r"(^|/)(test/.*|test|test-[^/]*|[^/]*[._-]test)\.[cm]?[jt]s$")  # a bare `node --test`
_TAP_RESULT = re.compile(r"^\s*(not ok|ok) \d+(?: - (.*))?$")
_NODE_ASSERTION = re.compile(r"^#\s+code: 'ERR_ASSERTION'", re.M)  # node's report of the error that ended a file
_NODE_LOAD_ERROR = re.compile(r"code: '(ERR_)?MODULE_NOT_FOUND'|^# SyntaxError\b|does not provide an export named", re.M)
_TAP_TOTALS = re.compile(r"^# (tests|suites|pass|fail|cancelled|skipped|todo|duration_ms) [\d.]+$")
def applicable(run: dict) -> bool:
    return contract.is_convergence(run)
def _sources(changed: list[str]) -> list[str]:
    from office.preflight import _is_test_path
    return sorted(p for p in changed
                  if not _is_test_path(p) and Path(p).suffix.lower() in _SOURCE_SUFFIXES)
def _revertible(changed: list[str]) -> list[str]:
    """#1373: the changed paths the revert returns to base: the non-test sources (as before), plus data and config
    and config files (YAML, TSV, JSON, Markdown, pyproject.toml) outside test directories, whatever their suffix. A fix
    in a data file is then reverted with the code that reads it, so a loader is never reverted without the data it
    validates, and a stale test fixed against a data change can fail. Reverting runner configuration the task changed
    can fail a genuine proof at collection; that blocks (fails closed), it never passes a proof."""
    from office.preflight import _is_test_path
    sources = set(_sources(changed))
    data = {p for p in changed if p not in sources and not _is_test_path(p) and not _under_test_dir(p)}
    return sorted(sources | data)


def _untouchable(checkout: Path, head: str, paths_: list[str]) -> set[str]:
    """Paths a textual reverse patch cannot restore in a disposable worktree: Git LFS pointers (the checkout holds
    the smudged content) and submodule gitlinks. They stay in place, like added files."""
    if not paths_:
        return set()
    kept = set()
    attrs = subprocess.run(["git", "-C", str(checkout), "check-attr", "-z", "filter", "--", *paths_],
                           capture_output=True, text=True)
    fields = attrs.stdout.split("\0")
    for i in range(0, len(fields) - 2, 3):
        if fields[i + 2] == "lfs":
            kept.add(fields[i])
    tree = subprocess.run(["git", "-C", str(checkout), "ls-tree", "-z", head, "--", *paths_],
                          capture_output=True, text=True)
    for entry in tree.stdout.split("\0"):
        meta, _, path = entry.partition("\t")
        if meta.startswith("160000 "):
            kept.add(path)
    return kept


def _under_test_dir(rel: str) -> bool:
    from office.preflight import _TEST_DIR_SUFFIX, _TEST_DIRS
    return any(d.lower() in _TEST_DIRS or _TEST_DIR_SUFFIX.search(d.lower())
               for d in Path(rel.replace("\\", "/")).parent.parts)


def named_tests(ledger_text: str | None) -> list[str]:
    """The distinct tests the ledger's medium and high fixes name, in ledger order."""
    from office.preflight import parse_ledger
    if not ledger_text:
        return []
    led, _ = parse_ledger(ledger_text)
    tests = []
    for f in led["findings"]:
        if f["kind"] == "fixed" and f["severity"] in ("high", "medium") and f["arg"]:
            test = f["arg"].split()[0]
            if test not in tests:
                tests.append(test)
    return tests
_PACKAGE_OPTIONS = ("--with", "-w", "--with-editable", "--from")  # uv/uvx options whose value is a package
def _words(check: str) -> list[str]:
    """Shell words of a check. Operators are their own tokens even when glued to a word: `pytest -q;echo`."""
    lex = shlex.shlex(check, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    return list(lex)
def _looks_like_selection(word: str) -> bool:
    """A path or node id that selects tests, as opposed to an unknown option's value (`--dist loadscope`)."""
    return ("/" in word or "::" in word or "." in word or "*" in word
            or word in ("tests", "test", "testing", "spec", "src"))
def _runner(task: dict) -> list[str] | None:
    """The pytest invocation the task's own checks use, minus test selection, or None."""
    for check in task.get("checks") or []:
        if not isinstance(check, str) or "validate.sh" in check or not _PYTEST.search(check):
            continue
        try:
            words = _words(check)
        except ValueError:
            continue
        # The pytest *command* word, not the value of an option that names a package to install:
        # `uv run --with pytest pytest ...` names it twice (#1072). Boolean flags (`--frozen`) take no value.
        commands = [i for i, w in enumerate(words) if (w == "pytest" or w.endswith("/pytest"))
                    and not (i > 0 and words[i - 1] in _PACKAGE_OPTIONS)]
        if not commands:
            continue
        start = commands[0]
        cmd_start = max([i + 1 for i, w in enumerate(words[:start]) if w in _SHELL_OPERATORS], default=0)
        kept, pending = words[cmd_start:start + 1], None
        for word in words[start + 1:]:
            if word in _SHELL_OPERATORS or word == "--":
                break
            if not word:
                continue
            if word.startswith("-") and word != "-":
                pending = None
                if word in _DROP_WITH_VALUE:
                    pending = "drop"
                elif (not word.startswith("--") and word[:2] in _DROP_WITH_VALUE) \
                        or word.split("=", 1)[0] in _DROP_WITH_VALUE:
                    continue
                else:
                    kept.append(word)
                    if word in _KEEP_WITH_VALUE:
                        pending = "keep"
                    elif word.startswith("--") and "=" not in word and word not in _FLAGS:
                        pending = "maybe"  # an option this list does not know may take a value
            else:  # a value of the option before it, or a path / node id that selects tests
                if pending == "keep" or (pending == "maybe" and not _looks_like_selection(word)):
                    kept.append(word)
                pending = None
        return kept
    return None
def _segments(check: str) -> list[tuple[str, list[str]]]:
    """Each simple command of a check with the repo-relative directory it runs in ("" is the root). A command after a
    `cd` that leaves the repository or cannot be read is left out."""
    found, outer, cwd, segment = [], [], "", []
    words = [w for line in check.replace("\\\n", " ").splitlines() for w in (*_words(line), ";")]
    for word in words:
        if not set(word) <= set(";&|()<>") or not word:
            segment.append(word)
            continue
        if set(word) & set("<>") and segment and segment[-1].isdigit():
            segment.pop()  # the descriptor of a redirect: `2>&1`
        if segment[:1] == ["cd"]:
            target = segment[1] if len(segment) == 2 else ""
            if cwd is not None and target and not target.startswith(("/", "-", "~")) and "$" not in target:
                cwd = posixpath.normpath(posixpath.join(cwd, target))
                cwd = None if cwd == ".." or cwd.startswith("../") else "" if cwd == "." else cwd
            else:
                cwd = None
        elif segment and cwd is not None:
            found.append((cwd, segment))
        segment = []
        for mark in word:  # a subshell keeps its own directory
            if mark == "(":
                outer.append(cwd)
            elif mark == ")" and outer:
                cwd = outer.pop()
    return found


def _node_command(segment: list[str]) -> tuple[list[str], list[str]] | None:
    """A `node --test` command without its test selection, reporters and coverage, and the selection, or None."""
    start = next((i for i, w in enumerate(segment) if w == "node" or w.endswith("/node")), None)
    if start is None:
        return None
    kept, rest, pending, is_test = segment[:start + 1], segment[start + 1:], None, False
    for i, word in enumerate(rest):
        if word == "--":
            selection = rest[i + 1:]
            break
        if word.startswith("-") and word != "-":
            pending = None
            name = word.split("=", 1)[0]
            if name in _NODE_DROP or name in _NODE_DROP_WITH_VALUE:
                is_test = is_test or word == "--test"
                pending = "drop" if word in _NODE_DROP_WITH_VALUE else None
                continue
            kept.append(word)
            if word in _NODE_KEEP_WITH_VALUE:
                pending = "keep"
            elif word.startswith("--") and "=" not in word:
                pending = "maybe"  # an option this list does not know may take a value
        elif pending == "keep" or (pending == "maybe" and not _looks_like_selection(word)):
            kept.append(word)
            pending = None
        elif pending == "drop":
            pending = None
        else:  # node stops reading its own options at the first file
            selection = [w for w in rest[i:] if not w.startswith("-")]
            break
    else:
        selection = []
    return ([*kept, "--test", "--test-reporter=tap"], selection) if is_test else None


def _expand(pattern: str) -> list[str]:
    """Shell and node brace alternatives: `*.{js,mjs}` is two patterns."""
    group = re.search(r"\{([^{}]*,[^{}]*)\}", pattern)
    if group is None:
        return [pattern]
    return [p for part in group.group(1).split(",")
            for p in _expand(pattern[:group.start()] + part + pattern[group.end():])]


def _selects(selection: list[str], file: str) -> bool:
    """Whether a `node --test` selection names the file: by path, by directory or by glob."""
    if not selection:
        return bool(_NODE_DEFAULT_TEST.search(file)) and not file.startswith("../")
    for pattern in (posixpath.normpath(p) for word in selection for p in _expand(word)):
        if pattern in (file, ".") or file.startswith(pattern + "/"):
            return True
        if fnmatch.fnmatchcase(file, pattern) or fnmatch.fnmatchcase(file, pattern.replace("**/", "")):
            return True
    return False


def _node_runner(task: dict, test: str) -> tuple[str, list[str]] | None:
    """(directory, command) of the task's `node --test` check that runs the named test, or None. A `.mjs` or `.cjs`
    test that no check selects uses the first such check: no other runner Office knows can load it."""
    file = posixpath.normpath(test.split("::", 1)[0])
    suffix = posixpath.splitext(file)[1].lower()
    if suffix not in _NODE_TESTS:
        return None
    first = None
    for check in task.get("checks") or []:
        if not isinstance(check, str):
            continue
        try:
            segments = _segments(check)
        except ValueError:
            continue
        for cwd, segment in segments:
            if (command := _node_command(segment)) is None:
                continue
            if _selects(command[1], posixpath.relpath(file, cwd or ".")):
                return cwd, command[0]
            first = first or (cwd, command[0])
    return first if suffix in (".mjs", ".cjs") else None


def _has_node_check(task: dict) -> bool:
    return _node_runner(task, "any.mjs") is not None


def _no_runner(task: dict, tests: list[str]) -> str:
    example = (f"node --test {tests[0].split('::', 1)[0]}" if Path(tests[0].split("::", 1)[0]).suffix.lower() in _NODE_TESTS
               else f"python -m pytest -q {tests[0]}")
    return (f"revert-and-fail proof: no check of this task can run the named test {', '.join(tests)}. Office runs a "
            "Python test with the task's pytest check, and a JavaScript test with the task's `node --test` check that "
            "selects it. Options: name a test that one of the task's checks runs; or, if this test is the right proof, "
            "ask with `office raise --kind question` for the check that runs it (the orchestrator adds it with "
            f"`office amend {task['id']} --add-check \"{example}\"`)")


def _case(test: str) -> str:
    """The test name of `file::suite::name`, or "" for a whole file."""
    return test.split("::")[-1] if "::" in test else ""


def _node_result(code: int, output: str, file: str, name: str, *, script: bool = False) -> int:
    """A `node --test` exit as pytest's: 0 passed, 1 a test failed, 4 no usable result. node exits 1 for a failed test,
    a file that cannot load and a missing file alike, and 0 for a file without tests, so the TAP report decides.
    `file` is the path node was given. `script` accepts a file that passes without a test() case: the restored run of a plain assertion script."""
    if code not in (0, 1):
        return code if code > 9 else 4  # node's own usage and startup errors; a signal or timeout stays as it is
    lines, results = output.splitlines(), []
    crashed_on_assertion = bool(_NODE_ASSERTION.search(output)) and not _NODE_LOAD_ERROR.search(output)
    for i, line in enumerate(lines):
        if not (found := _TAP_RESULT.match(line)):
            continue
        title, _, directive = (found.group(2) or "").partition(" # ")  # a # in the name itself is escaped
        if directive.upper().startswith(("SKIP", "TODO")):
            continue
        title, passed = re.sub(r"\\([\\#])", r"\1", title), found.group(1) == "ok"
        block = []
        if i + 1 < len(lines) and lines[i + 1].strip() == "---":
            for detail in lines[i + 2:]:
                if detail.strip() == "...":
                    break
                block.append(detail.strip())
        detail = "\n".join(block)
        if re.search("failureType: '(subtestsFailed|cancelledByParent)'", detail) or (passed and "type: 'suite'" in detail):
            continue  # its own tests, or its parent, decide
        # The row of the whole file is titled with its path, and a failed one has the exit code of its process. A test
        # may carry the same title, so a named case is always a test.
        whole_file = (f"/{title}".replace("\\", "/").endswith(f"/{file}") and title != name
                      and (passed or re.search(r"^exitCode: ", detail, re.M)))
        if whole_file:
            if passed and not script or not passed and not crashed_on_assertion:
                continue
        elif not passed and _NODE_LOAD_ERROR.search(detail):
            continue
        results.append((title, 0 if passed else 1))
    codes = {c for title, c in results if not name or title == name}
    return 1 if 1 in codes else 0 if 0 in codes and (code == 0 or name) else 4


def _link_node_modules(wt: Path, checkout: Path, files: list[str]) -> None:
    """Installed packages are not in git, so a disposable checkout borrows the task worktree's by one link per package.
    A workspace package is source of this repository, so its link leads to the checkout's own copy, reverted or not.
    Removing the checkout removes the links, never what they point at."""
    root, todo, done = wt.resolve(), {parent for f in files for parent in Path(f).parents}, set()

    def link(entry: Path, target: Path) -> None:
        if entry.name.startswith("@") and entry.is_dir() and not entry.is_symlink():
            target.mkdir()
            for scoped in entry.iterdir():
                link(scoped, target / scoped.name)
            return
        real = entry.resolve()
        if real.is_relative_to(root) and "node_modules" not in real.relative_to(root).parts:
            todo.add(real.relative_to(root))
            real = checkout / real.relative_to(root)
        os.symlink(real, target, target_is_directory=real.is_dir())

    while todo:
        rel = todo.pop()
        done.add(rel)
        source, target = wt / rel / "node_modules", checkout / rel / "node_modules"
        if source.is_dir() and target.parent.is_dir() and not os.path.lexists(target):
            try:
                target.mkdir()
                for entry in source.iterdir():
                    link(entry, target / entry.name)
            except OSError:  # Windows without the privilege: the test then reports its missing package
                return
        todo -= done


def _safe_test(checkout: Path, test: str) -> bool:
    file = test.split("::", 1)[0]
    if not file or file.startswith("-") or os.path.isabs(file) or ".." in Path(file).parts:
        return False
    try:
        (checkout / file).resolve().relative_to(checkout.resolve())
    except (OSError, ValueError, RuntimeError):
        return False
    return (checkout / file).is_file()
def _run(wt: Path, command: str, run: dict) -> tuple[int, str]:
    env = gates._check_env(run)
    env.pop("PYTEST_ADDOPTS", None)  # as gates._run_commands does for a pytest command: no ambient -k, -m or -n
    env.pop("PYTEST_PLUGINS", None)
    env.pop("NODE_TEST_CONTEXT", None)  # set inside a `node --test` run: a nested one would report to it
    return gates._run_check(command, wt, _MAX_SECONDS, env)
def _tail(output: str) -> str:
    lines = [line for line in str(output).strip().splitlines() if not _TAP_TOTALS.match(line)]
    return "\n".join(lines[-_TAIL_LINES:])[-3000:]
def _detail(command: str, checkout: Path, output: str) -> str:
    return f"\ncommand: {command}\ncheckout: {checkout}\noutput tail:\n{_tail(output)}"
def _environment_error(code: int) -> bool:
    return code in _ENVIRONMENT_EXITS or code in _PYTEST_ENVIRONMENT_EXITS
def _resolve_interpreter(runner: list[str], wt: Path, checkout: Path) -> list[str]:
    """A repo-relative interpreter the task's commit does not track (`.venv/bin/python`) lives in the task
    worktree only. A disposable checkout lacks it, so point the command at the worktree's copy (#1124)."""
    first = runner[0]
    if "/" in first and not os.path.isabs(first) and not (checkout / first).exists() and (wt / first).exists():
        return [str((wt / first).absolute()), *runner[1:]]
    return runner
def _paths_with_status(checkout: Path, base: str, head: str, paths_: list[str], status: str) -> list[str]:
    """The paths in `paths_` the task changes with git diff status `status` (A added, M modified, D deleted)."""
    if not paths_:
        return []
    out = subprocess.run(["git", "-C", str(checkout), "diff", "--name-only", "-z", "--no-renames",
                          f"--diff-filter={status}", base, head, "--", *paths_], capture_output=True, text=True, encoding="utf-8")
    return [p for p in out.stdout.split("\0") if p]  # -z: names are never quoted, so they match the changed list
def _shell_words(argv: list[str]) -> str:
    """argv of a check as a command line. A leading NAME=value stays an assignment, and `$NAME` still expands."""
    def quoted(word: str) -> str:
        return '"' + re.sub(r'([\\"`])', r"\\\1", word) + '"' if "$" in word else portable.shell_join([word])

    words, leading = [], True
    for word in argv:
        name, sep, value = word.partition("=")
        leading = leading and bool(sep) and name.isidentifier()
        words.append(f"{name}={quoted(value)}" if leading else quoted(word))
    return " ".join(words)


def _node_path(node: tuple[str, list[str]], test: str) -> str:
    return posixpath.relpath(test.split("::", 1)[0], node[0] or ".")


def _command(runner: list[str] | None, node: tuple[str, list[str]] | None, test: str, wt: Path, checkout: Path) -> str:
    if node is None:
        return portable.shell_join([*_resolve_interpreter(runner, wt, checkout), test])
    cwd, argv = node
    file = portable.shell_join([re.sub(r"([\[\]*?{}])", r"[\1]", _node_path(node, test))])  # node reads the path as a glob
    command = f"{_shell_words(argv)} {file}"
    return f"{portable.shell_join(['cd', cwd])} && {command}" if cwd else command


def prove(wt: Path, base: str, head: str, changed: list[str], runner: list[str] | None, tests: list[str],
          run: dict, node: dict[str, tuple[str, list[str]]] | None = None) -> dict:
    """`node` maps a named test to its `node --test` command; every other test runs with `runner`."""
    node = node or {}
    sources = _revertible(changed)
    parent = Path(tempfile.mkdtemp(prefix="office-proof-"))
    red_checkout, green_checkout = parent / "reverted", parent / "restored"
    attached = []
    try:
        for checkout in (red_checkout, green_checkout):
            made = subprocess.run(["git", "-C", str(wt), "worktree", "add", "--detach", str(checkout), head],
                                  capture_output=True, text=True, encoding="utf-8")
            if made.returncode:
                return {"ok": False, "status": "blocked",
                        "reason": "cannot isolate source for the proof: " + made.stderr[-300:]}
            attached.append(checkout)
        # A source the task adds stays in place. Deleting it would fail the test at collection on its import,
        # which proves nothing about the fix. Only sources the base already had are reverted.
        added = _paths_with_status(red_checkout, base, head, sources, "A")
        kept = set(added) | _untouchable(red_checkout, head, sources)
        reverted = [s for s in sources if s not in kept]
        # Only an added source can hold a fix the revert cannot reach; an added doc or data file never earns an exemption.
        added_sources = [a for a in added if a in _sources(changed)]
        if reverted:
            patch = subprocess.run(["git", "-C", str(red_checkout), "diff", "--binary", "--no-ext-diff",
                                    "--no-renames", base, head, "--", *reverted], capture_output=True)
            if patch.returncode or not patch.stdout:
                return {"ok": False, "status": "blocked", "reason": "cannot compute a reversible source-only diff"}
            undone = subprocess.run(["git", "-C", str(red_checkout), "apply", "--reverse", "--binary"],
                                    input=patch.stdout, capture_output=True)
            if undone.returncode:
                return {"ok": False, "status": "blocked",
                        "reason": "source-only revert failed: " + undone.stderr.decode(errors="replace")[-300:]}
        if node:
            for checkout in attached:
                _link_node_modules(wt, checkout, [*node, *changed])
        exempt = []
        for test in tests:
            if not _safe_test(green_checkout, test):
                return {"ok": False, "status": "blocked",
                        "reason": f"named test {test} is not a file of the submitted commit"}
            command = _command(runner, node.get(test), test, wt, green_checkout)
            red, red_out = _run(red_checkout, command, run)
            if test in node:
                red = _node_result(red, red_out, _node_path(node[test], test), _case(test))
            if red != _PYTEST_TEST_FAILED:
                if red == 0 and added_sources:
                    exempt.append(test)  # the fix may live in a file the revert cannot touch
                else:
                    if red == 0:
                        why = "passes without the fix"
                    elif _environment_error(red):
                        why = (f"exited {red}, an environment error that is not a test failure "
                               "(a collection error, a usage error or a missing command)")
                        if test in node:
                            why += "; for node also a file that cannot load or that runs no test() case"
                    else:
                        why = f"exited {red}, which is not a test failure (a timeout or an unusual exit)"
                    return {"ok": False, "status": "blocked",
                            "reason": f"revert-and-fail proof: {test} with the source reverted {why}"
                                      + _detail(command, red_checkout, red_out)}
            green, green_out = _run(green_checkout, command, run)
            if test in node:
                green = _node_result(green, green_out, _node_path(node[test], test), _case(test), script=True)
            if green != 0:
                what = (f"hit an environment error on the submitted commit (exited {green}, not a test result)"
                        if _environment_error(green) else f"fails on the submitted commit (exit {green})")
                return {"ok": False, "status": "blocked",
                        "reason": f"revert-and-fail proof: {test} {what}"
                                  + _detail(command, green_checkout, green_out)}
        if exempt:
            return {"ok": True, "status": "exempt",
                    "reason": "revert-and-fail proof exempt: fix may live in a file new in the task; "
                              f"revert-and-fail cannot prove it ({', '.join(exempt)} passes with the revert)"}
        return {"ok": True, "status": "passed",
                "reason": f"revert-and-fail proof: {', '.join(tests)} failed reverted and passed restored"}
    finally:
        for checkout in attached:
            subprocess.run(["git", "-C", str(wt), "worktree", "remove", "--force", str(checkout)],
                           capture_output=True, timeout=30)
        portable.rmtree(parent, ignore_errors=True)
def gate(con, run: dict, task: dict, wt: Path, base: str, head: str, changed: list[str],
         *, execute: bool) -> dict:
    """Prove once per exact commit and test set. Submit only trusts a recorded pass or exemption."""
    if not applicable(run) or not _sources(changed) or not task.get("scope"):
        return {"ok": True, "status": "not-required", "reason": "no non-test source change to revert"}
    tests = named_tests(submit._read_untracked_text(wt, briefs.LEDGER_FILE, briefs.LEDGER_MAX_CHARS))
    runner = _runner(task)
    node = {t: found for t in tests if (found := _node_runner(task, t))}
    unrunnable = [t for t in tests if t not in node and (
        runner is None or Path(t.split("::", 1)[0]).suffix.lower() in _NODE_TESTS)]
    # A Python or node module test is refused when the task has only the other kind of check. Without a pytest check any
    # other test may belong to a runner Office does not know (vitest), so it stays exempt as before.
    refused = [t for t in unrunnable if runner is not None or (
        Path(t.split("::", 1)[0]).suffix.lower() == ".py" and _has_node_check(task))]
    if refused:
        return {"ok": False, "status": "blocked", "reason": _no_runner(task, refused)}
    if not tests or len(unrunnable) == len(tests):
        why = ("the ledger names no test for a medium or high fix" if not tests
               else "the task's checks hold no pytest command or `node --test` command to run a named test with")
        return {"ok": True, "status": "exempt", "reason": f"revert-and-fail proof exempt: {why}"}
    if len(tests) > _MAX_TESTS:  # proving only some of them would let the rest pass unproven
        return {"ok": False, "status": "blocked",
                "reason": f"revert-and-fail proof: the ledger names {len(tests)} tests for medium or high fixes; "
                          f"the proof runs at most {_MAX_TESTS}, so name only the tests that prove each fix"}
    key = sha256_obj({"task": task["id"], "base": base, "head": head, "changed": sorted(changed),
                      "tests": tests, "runner": runner, "version": _VERSION, **({"node": node} if node else {})})
    row = con.execute("SELECT verdict, summary FROM gates WHERE run_id=? AND task_id=? AND kind='self_review_proof' "
                      "AND input_key=? AND status='done' AND verdict IN ('PASS', 'EXEMPT') "
                      "ORDER BY created_at DESC LIMIT 1", (run["id"], task["id"], key)).fetchone()
    if row:  # an exemption is recorded as EXEMPT, so a cached exemption is never reported as a pass
        return {"ok": True, "status": "passed" if row["verdict"] == "PASS" else "exempt", "reason": row["summary"]}
    if not execute:
        return {"ok": False, "status": "blocked", "reason": "run office preflight for the revert-and-fail proof"}
    result = prove(wt, base, head, changed, runner, [t for t in tests if t not in unrunnable], run, node)
    if result["ok"] and unrunnable:
        result = {**result, "status": "exempt",
                  "reason": f"{result['reason']}; exempt: no pytest or `node --test` check runs {', '.join(unrunnable)}"}
    if result["ok"]:
        passed = result["status"] == "passed"
        with db.transaction(con, run["id"]):
            con.execute("INSERT INTO gates(id, run_id, subject, task_id, kind, input_key, status, verdict, summary,"
                        " created_at, finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ("G" + uuid.uuid4().hex[:10], run["id"], task["id"], task["id"], "self_review_proof",
                         key, "done", "PASS" if passed else "EXEMPT", result["reason"], now_iso(), now_iso()))
            state.emit(con, run, "self_review.proof", result["reason"], task_id=task["id"],
                       payload={"commit": head, "passed": passed, "status": result["status"], "tests": tests})
    return result
