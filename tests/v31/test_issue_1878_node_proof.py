"""#1878: the revert-and-fail proof runs a named node test with the task's `node --test` check, and .mjs and .cjs are
source files it reverts."""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from office import briefs, contract, preflight, self_review_proof

NEW_RUN = {"id": "r", "gear": "M", "risk_json": None, "gates": {"review_contract": contract.CONVERGENCE}}
PYTEST = f"{Path(sys.executable).as_posix()} -m pytest -q -p no:cacheprovider tests/test_py.py"
NODE = "node --test tests/calc.test.mjs"
BAD = "export const add = (a, b) => a - b;\n"
GOOD = "export const add = (a, b) => a + b;\n"
HEADER = "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
MJS_TEST = HEADER + "import { add } from '../calc.mjs';\ntest('adds', () => assert.equal(add(2, 3), 5));\n"
PY_TEST = "from calc import f\n\ndef test_f():\n    assert f() == 1\n"
WRAPPER = ("import subprocess\n\ndef test_node():\n"
           "    assert subprocess.run(['node', '--test', 'tests/calc.test.mjs']).returncode == 0\n")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def _git(wt: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(wt), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(wt: Path, files: dict, message: str) -> str:
    for name, text in files.items():
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text, encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", message)
    return _git(wt, "rev-parse", "HEAD")


def _gate(tmp_path: Path, base_files: dict, head_files: dict, checks: list[str], *named: str, con=None) -> dict:
    wt = tmp_path / "wt"
    if not wt.exists():
        wt.mkdir()
        _git(wt, "init", "-q")
        _git(wt, "config", "user.email", "t@example.test")
        _git(wt, "config", "user.name", "t")
        _commit(wt, {"README.md": "# Repo\n", ".gitignore": "node_modules\n", **base_files}, "base")
        _commit(wt, head_files, "work")
    base, head = _git(wt, "rev-parse", "HEAD~1"), _git(wt, "rev-parse", "HEAD")
    (wt / briefs.LEDGER_FILE).write_text("\n".join(
        [f"COMMIT {head}", "ROUND 1", *(f"LENS {n} reviewed" for n in ("edge-cases", "test-strength", "platform")),
         *(f"FINDING medium edge-cases calc.mjs:1 | wrong | fixed {t} mutation=failed" for t in named)]) + "\n")
    if con is None:
        con = _db()
    task = {"id": "T1", "scope": ["**"], "checks": checks}
    return self_review_proof.gate(con, NEW_RUN, task, wt, base, head, sorted(head_files), execute=True)


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:", isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE gates(id, run_id, subject, task_id, kind, input_key, status, verdict, summary, "
                "created_at, finished_at)")
    return con


@pytest.fixture(autouse=True)
def _no_events(monkeypatch):
    monkeypatch.setattr(self_review_proof.state, "emit", lambda *a, **k: None)


# ------------------------------------------------------------------ the reported case

@needs_node
def test_a_node_test_is_proven_with_the_node_check_beside_a_pytest_check(tmp_path):
    result = _gate(tmp_path, {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": MJS_TEST},
                   [PYTEST, NODE], "tests/calc.test.mjs")
    assert (result["ok"], result["status"]) == (True, "passed"), result["reason"]


@needs_node
def test_one_ledger_may_name_a_node_test_and_a_pytest_test(tmp_path):
    result = _gate(tmp_path, {"calc.mjs": BAD, "calc.py": "def f():\n    return 0\n"},
                   {"calc.mjs": GOOD, "calc.py": "def f():\n    return 1\n", "tests/calc.test.mjs": MJS_TEST,
                    "tests/test_py.py": PY_TEST}, [NODE, PYTEST], "tests/calc.test.mjs", "tests/test_py.py")
    assert result["status"] == "passed", result["reason"]


@needs_node
@pytest.mark.parametrize("suffix", [".mjs", ".cjs"])
def test_a_changed_module_is_source_that_the_revert_takes_back(tmp_path, suffix):
    bad, good, load = ((BAD, GOOD, f"import {{ add }} from '../calc{suffix}';\n") if suffix == ".mjs" else
                       ("exports.add = (a, b) => a - b;\n", "exports.add = (a, b) => a + b;\n",
                        "import calc from '../calc.cjs';\nconst { add } = calc;\n"))
    checks = ["node --test tests/"]
    proven = HEADER + load + "test('adds', () => assert.equal(add(2, 3), 5));\n"
    result = _gate(tmp_path, {f"calc{suffix}": bad}, {f"calc{suffix}": good, "tests/calc.test.mjs": proven},
                   checks, "tests/calc.test.mjs")
    assert result["status"] == "passed", result["reason"]


@needs_node
def test_a_node_test_that_passes_without_the_fix_is_refused(tmp_path):
    weak = HEADER + "import { add } from '../calc.mjs';\ntest('adds', () => assert.ok(add));\n"
    result = _gate(tmp_path, {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": weak},
                   [PYTEST, NODE], "tests/calc.test.mjs")
    assert not result["ok"] and "passes without the fix" in result["reason"]


@needs_node
@pytest.mark.parametrize("named", ["tests/calc.test.mjs", "tests/test_wrapper.py"])
def test_a_fix_in_a_module_the_task_adds_is_exempt_with_its_reason(tmp_path, named):
    """The second comment of #1878: the added .mjs module was not counted, so the proof blocked instead."""
    result = _gate(tmp_path, {"other.py": "A = 0\n"},
                   {"other.py": "A = 1\n", "calc.mjs": GOOD, "tests/calc.test.mjs": MJS_TEST, "tests/test_wrapper.py": WRAPPER},
                   [PYTEST, NODE], named)
    assert (result["ok"], result["status"]) == (True, "exempt"), result["reason"]
    assert "file new in the task" in result["reason"]


def test_every_javascript_module_suffix_is_source():
    changed = [f"a{s}" for s in (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")]
    assert self_review_proof._sources(changed) == sorted(changed)


# ------------------------------------------------------------------ what counts as a test failure

@needs_node
@pytest.mark.parametrize("bad, test_text", [
    ("export const other = 1;\n", MJS_TEST),
    (BAD, HEADER + "import { add } from '../calc.mjs';\nif (add(2, 3) !== 5) await import('no-such-package-1878');\n"),
], ids=["missing-export", "module-not-found"])
def test_a_load_error_is_not_a_test_failure(tmp_path, bad, test_text):
    result = _gate(tmp_path, {"calc.mjs": bad}, {"calc.mjs": GOOD, "tests/calc.test.mjs": test_text}, [NODE],
                   "tests/calc.test.mjs")
    assert not result["ok"] and "environment error" in result["reason"]
    assert "output tail" in result["reason"]


@needs_node
def test_a_plain_assertion_script_proves_its_fix(tmp_path):
    script = "import assert from 'node:assert/strict';\nimport { add } from '../calc.mjs';\nassert.equal(add(2, 3), 5);\n"
    result = _gate(tmp_path, {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": script}, [NODE],
                   "tests/calc.test.mjs")
    assert result["status"] == "passed", result["reason"]


@needs_node
def test_a_named_case_must_itself_fail(tmp_path):
    two = MJS_TEST + "test('loads', () => {});\n"
    files = {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": two}
    assert _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs::adds")["status"] == "passed"
    assert _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs::suite::adds")["status"] == "passed"
    assert "passes without the fix" in _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs::loads")["reason"]
    assert "environment error" in _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs::absent")["reason"]


@needs_node
@pytest.mark.parametrize("named", ["tests/calc.test.mjs", "tests/calc.test.mjs::calc.test.mjs"])
def test_a_test_titled_like_its_file_still_proves_the_fix(tmp_path, named):
    titled = MJS_TEST.replace("'adds'", "'calc.test.mjs'")
    result = _gate(tmp_path, {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": titled}, [NODE], named)
    assert result["status"] == "passed", result["reason"]


BLOCK = "  ---\n  failureType: 'testCodeFailure'\n{}  ...\n"
CRASH = "#   code: 'ERR_ASSERTION',\n"


@pytest.mark.parametrize("code, output, name, expected", [
    (1, "not ok 1 - adds\n" + BLOCK.format(""), "", 1),
    (1, "not ok 1 - tests/a.mjs\n" + BLOCK.format("  exitCode: 1\n"), "", 4),
    (1, CRASH + "not ok 1 - a.mjs\n" + BLOCK.format("  exitCode: 1\n"), "", 1),
    (1, "# // expects ERR_ASSERTION\n# SyntaxError: x\nnot ok 1 - tests/a.mjs\n" + BLOCK.format("  exitCode: 1\n"), "", 4),
    (1, "Could not find 'a.mjs'\n", "", 4),
    (1, "    not ok 1 - inner\n" + BLOCK.format("") + "not ok 1 - /x/tests/a.mjs\n" + BLOCK.format("  exitCode: 1\n"), "inner", 1),
    (0, "ok 1 - tests/a.mjs\n", "", 4),
    (0, "ok 1 - /x/tests/a.mjs\n", "", 4),
    (1, "not ok 1 - tests/a.mjs\n" + BLOCK.format(""), "", 1),
    (1, "not ok 1 - a.mjs\n" + BLOCK.format(""), "a.mjs", 1),
    (0, "TAP version 13\n1..0\n", "", 4),
    (0, "ok 1 - a # SKIP\n", "", 4),
    (0, "    ok 1 - a # SKIP\nok 1 - s\n  ---\n  type: 'suite'\n  ...\n", "", 4),
    (0, "not ok 1 - a # TODO later\nok 2 - b\n", "", 0),
    (0, "ok 1 - issue \\# 5\n", "issue # 5", 0),
    (1, "ok 1 - a\nnot ok 2 - b\n" + BLOCK.format(""), "a", 0),
    (9, "node: bad option\n", "", 4),
    (124, "timed out", "", 124),
    (127, "node: command not found", "", 127),
])
def test_the_report_decides_what_a_node_exit_means(code, output, name, expected):
    assert self_review_proof._node_result(code, output, "tests/a.mjs", name) == expected


@needs_node
@pytest.mark.parametrize("test_text", [
    "// nothing here\n",
    "import { describe, test } from 'node:test';\ndescribe('s', () => { test('adds', { skip: true }, () => {}); });\n",
], ids=["no-test", "all-skipped"])
def test_a_run_without_a_test_earns_no_exemption(tmp_path, test_text):
    result = _gate(tmp_path, {}, {"calc.mjs": GOOD, "tests/calc.test.mjs": test_text}, [NODE], "tests/calc.test.mjs")
    assert not result["ok"] and "runs no test() case" in result["reason"]


@needs_node
@pytest.mark.parametrize("bad, test_text", [
    ("export const other = 1;\n",
     HEADER + "import { add } from '../calc.mjs'; // expects ERR_ASSERTION\ntest('adds', () => assert.equal(add(2, 3), 5));\n"),
    ("import 'no-such-package-1878';\n" + BAD,
     "import { before, describe, test } from 'node:test';\ndescribe('s', () => {\n"
     "  before(async () => { await import('../calc.mjs'); });\n  test('x', () => {});\n});\n"),
    ("import 'no-such-package-1878';\n" + BAD,
     HEADER + "test('adds', async () => assert.equal((await import('../calc.mjs')).add(2, 3), 5));\n"),
], ids=["text-names-the-code", "in-a-hook", "in-a-test"])
def test_a_load_error_in_disguise_is_not_a_test_failure(tmp_path, bad, test_text):
    result = _gate(tmp_path, {"calc.mjs": bad}, {"calc.mjs": GOOD, "tests/calc.test.mjs": test_text}, [NODE],
                   "tests/calc.test.mjs")
    assert not result["ok"] and "environment error" in result["reason"], result["reason"]


# ------------------------------------------------------------------ which check runs the test

TAP = ["--test", "--test-reporter=tap"]


@pytest.mark.parametrize("checks, test, expected", [
    (["node --test"], "tests/a.test.mjs", ("", ["node", *TAP])),
    (["node --test other.mjs", "node --import ./hook.mjs --test tests/*.mjs"], "tests/a.mjs",
     ("", ["node", "--import", "./hook.mjs", *TAP])),
    (["node --test other.mjs"], "tests/a.mjs", ("", ["node", *TAP])),
    (["node --test 2>&1 | tee log"], "tests/a.test.js", ("", ["node", *TAP])),
    (["node --test other.js"], "tests/a.test.js", None),
    (["node --test 'src/**/*.test.{js,mjs}'"], "src/a.test.js", ("", ["node", *TAP])),
    (["node --test 'src/**/*.test.{js,mjs}'"], "src/x/y/a.test.js", ("", ["node", *TAP])),
    (["node --test ./tests"], "tests/deep/a.js", ("", ["node", *TAP])),
    (["node --test --test-name-pattern adds --test-reporter spec --experimental-test-coverage --test-shard=1/2 t/a.js"],
     "t/a.js", ("", ["node", *TAP])),
    (["node -r ./env.cjs --test-timeout 900 --env-file=.env --test t/a.js"], "t/a.js",
     ("", ["node", "-r", "./env.cjs", "--test-timeout", "900", "--env-file=.env", *TAP])),
    (["pnpm i && cd app && TZ=UTC node --test test/*.js && echo ok"], "app/test/a.js", ("app", ["TZ=UTC", "node", *TAP])),
    (["(cd app && pnpm build); node --test tests/a.js"], "tests/a.js", ("", ["node", *TAP])),
    (["cd app && (cd sub && pnpm build) && node --test test/a.js"], "app/test/a.js", ("app", ["node", *TAP])),
    (["set -e\ncd app\nnode --test \\\n  test/a.js"], "app/test/a.js", ("app", ["node", *TAP])),
    (["cd /elsewhere && node --test a.mjs"], "a.mjs", None),
    (["cd ../other && node --test a.mjs"], "a.mjs", None),
    (["node tools/run.mjs --test", "npx vitest run"], "a.test.mjs", None),
    (["node --test 'unclosed", None], "a.mjs", None),
    (["node --test"], "tests/test_a.py", None),
])
def test_the_check_that_runs_the_named_test_is_chosen(checks, test, expected):
    assert self_review_proof._node_runner({"checks": checks}, test) == expected


@needs_node
def test_a_check_in_a_directory_and_a_bracketed_path_run_there(tmp_path):
    test_text = HEADER + ("import { readFileSync } from 'node:fs';\nimport { add } from '../../calc.mjs';\n"
                          "test('adds', () => assert.equal(readFileSync('here.txt', 'utf8') + add(2, 3), 'app5'));\n")
    result = _gate(tmp_path, {"app/calc.mjs": BAD, "app/here.txt": "app"},
                   {"app/calc.mjs": GOOD, "app/test/[id]/a.test.mjs": test_text}, ["cd app && node --test"],
                   "app/test/[id]/a.test.mjs")
    assert result["status"] == "passed", result["reason"]


@needs_node
def test_installed_packages_are_borrowed_and_survive_the_proof(tmp_path):
    uses = HEADER + "import five from 'five';\nimport { add } from '../calc.mjs';\ntest('adds', () => assert.equal(add(2, 3), five));\n"
    files = {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": uses}
    first = _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs")
    assert not first["ok"]  # the package is not installed yet
    package = tmp_path / "wt" / "node_modules" / "five"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"name": "five", "type": "module", "exports": "./index.js"}')
    (package / "index.js").write_text("export default 5;\n")
    result = _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs")
    assert result["status"] == "passed", result["reason"]
    assert sorted(p.name for p in package.iterdir()) == ["index.js", "package.json"]


@needs_node
def test_a_workspace_package_is_the_reverted_one(tmp_path):
    """A package manager links a workspace package into node_modules: the proof must load the checkout's own copy."""
    uses = HEADER + "import { add } from '@w/core';\ntest('adds', () => assert.equal(add(2, 3), 5));\n"
    manifest = '{"name": "@w/core", "type": "module", "exports": "./index.mjs"}'
    files = {"core/index.mjs": BAD, "core/package.json": manifest}, {"core/index.mjs": GOOD, "tests/calc.test.mjs": uses}
    assert not _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs")["ok"]  # not installed yet
    scope = tmp_path / "wt" / "node_modules" / "@w"
    scope.mkdir(parents=True)
    (scope / "core").symlink_to(Path("../../core"), target_is_directory=True)
    result = _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs")
    assert result["status"] == "passed", result["reason"]
    assert (scope / "core" / "index.mjs").read_text() == GOOD


@needs_node
def test_assignments_and_variables_of_the_check_still_work(tmp_path):
    uses = HEADER + ("import { add } from '../calc.mjs';\n"
                     "test('adds', () => assert.equal(process.env.LABEL + globalThis.hooked + add(2, 3), 'a b15'));\n")
    result = _gate(tmp_path, {"calc.mjs": BAD, "hook.mjs": "globalThis.hooked = 1;\n"},
                   {"calc.mjs": GOOD, "tests/calc.test.mjs": uses},
                   ['LABEL="a b" node --import "$PWD/hook.mjs" --test tests/calc.test.mjs'], "tests/calc.test.mjs")
    assert result["status"] == "passed", result["reason"]


# ------------------------------------------------------------------ no check can run it

@pytest.mark.parametrize("checks, test", [([PYTEST], "tests/calc.test.mjs"), ([NODE], "tests/test_py.py")])
def test_a_test_no_check_can_run_is_refused_with_the_options(tmp_path, checks, test):
    result = _gate(tmp_path, {"calc.mjs": BAD},
                   {"calc.mjs": GOOD, "tests/calc.test.mjs": MJS_TEST, "tests/test_py.py": PY_TEST}, checks, test)
    assert not result["ok"] and result["status"] == "blocked"
    for part in ("no check of this task can run the named test", test, "name a test that one of the task's checks runs",
                 "office raise", "office amend T1 --add-check"):
        assert part in result["reason"]
    hint = preflight._signal_next("T1", "D1", result["reason"])
    assert hint.startswith("office prompt D1") and "no task check can run the named test" in hint


def test_a_task_with_neither_kind_of_check_stays_exempt(tmp_path):
    result = _gate(tmp_path, {"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": MJS_TEST}, ["npx vitest run"],
                   "tests/calc.test.mjs")
    assert (result["ok"], result["status"]) == (True, "exempt")


@needs_node
def test_a_test_of_another_runner_is_named_beside_a_proven_one(tmp_path):
    result = _gate(tmp_path, {"calc.mjs": BAD},
                   {"calc.mjs": GOOD, "tests/calc.test.mjs": MJS_TEST, "tests/view.test.ts": "// vitest\n"},
                   [NODE, "npx vitest run"], "tests/calc.test.mjs", "tests/view.test.ts")
    assert (result["ok"], result["status"]) == (True, "exempt")
    assert "calc.test.mjs failed reverted" in result["reason"] and "tests/view.test.ts" in result["reason"]


@needs_node
def test_the_recorded_result_is_reused_only_for_the_same_node_command(tmp_path, monkeypatch):
    con, files = _db(), ({"calc.mjs": BAD}, {"calc.mjs": GOOD, "tests/calc.test.mjs": MJS_TEST})
    assert self_review_proof._VERSION != "main-proof-8"
    assert _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs", con=con)["status"] == "passed"
    monkeypatch.setattr(self_review_proof, "prove", lambda *a: {"ok": False, "status": "blocked", "reason": "ran again"})
    assert _gate(tmp_path, *files, [NODE], "tests/calc.test.mjs", con=con)["status"] == "passed"
    assert _gate(tmp_path, *files, ["node --no-warnings --test tests/calc.test.mjs"], "tests/calc.test.mjs",
                 con=con)["reason"] == "ran again"
