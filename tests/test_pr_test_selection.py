"""Regression coverage for Auto-Office's targeted PR selector (#854)."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

# scripts/validate.sh is the POSIX pre-push gate (bash, .venv/bin, `uv`); Windows runs the suite with pytest.
posix_gate = pytest.mark.skipif(sys.platform == "win32", reason="scripts/validate.sh is a POSIX bash gate")
# Windows file names cannot hold a line break, a carriage return or bytes that are not UTF-16.
posix_names = pytest.mark.skipif(sys.platform == "win32", reason="Windows forbids this file name")

from scripts.select_pr_tests import SAFETY_SMOKE, SelectionError, selection
import sys as _sys
from pathlib import Path as _P
_sys.path.insert(0, str(_P(__file__).resolve().parent / 'v31'))
from host_tools import write_launcher  # noqa: E402


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def pr_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for path, text in {
        "tests/test_version_single_source.py": "def test_version(): pass\n",
        "tests/v31/test_verification_coverage.py": "def test_coverage(): pass\n",
        "tests/v31/test_issue_563_artifact_integrity.py": "def test_artifact_integrity(): pass\n",
        "tests/test_pr_test_selection.py": "def test_selector(): pass\n",
        "tests/test_routing.py": "from office import routing\n",
        "tests/v31/test_routing_fallback.py": "from office.routing import dispatch\n",
        "tests/test_unrelated.py": "from office import irrelevant\n",
        "src/office/routing.py": "def dispatch(): pass\n",
        "README.md": "baseline\n",
    }.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    git(root, "add", ".")
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "baseline"], check=True)
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "checkout", "-qb", "feature")
    return root


def test_changed_runtime_module_selects_importers_but_not_all_tests(pr_repo):
    (pr_repo / "src/office/routing.py").write_text("def dispatch(): return 2\n")
    base, changed, chosen = selection(pr_repo)
    assert len(base) == 40
    assert changed == ["src/office/routing.py"]
    assert "tests/test_routing.py" in chosen
    assert "tests/v31/test_routing_fallback.py" in chosen
    assert "tests/test_unrelated.py" not in chosen
    assert all(p.startswith("tests/") and (pr_repo / p).is_file() for p in chosen)


@pytest.mark.parametrize("import_line", [
    "from office import contract, self_review_proof",
    "from office import (\n    contract,\n    self_review_proof,\n)",
    "from office import contract, self_review_proof as proof",
])
def test_changed_runtime_module_selects_later_from_office_import(pr_repo, import_line):
    (pr_repo / "tests/test_unrelated.py").write_text(import_line + "\n")
    (pr_repo / "tests/test_routing.py").write_text(
        '# from office import contract, self_review_proof\n'
        'from another_package import contract, self_review_proof\n'
        'from .office import contract, self_review_proof\n'
    )
    (pr_repo / "tests/v31/test_routing_fallback.py").write_text(
        'from office import self_review_proof_helper as self_review_proof\n'
    )
    source = pr_repo / "src/office/self_review_proof.py"
    source.write_text("def prove(): return False\n")
    _commit_all(pr_repo, "baseline multi-name imports")
    git(pr_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    source.write_text("def prove(): return True\n")

    reasons = {}
    _, changed, chosen = selection(pr_repo, reasons=reasons)
    assert changed == ["src/office/self_review_proof.py"]
    assert set(chosen) - set(SAFETY_SMOKE) == {"tests/test_unrelated.py"}
    assert reasons["tests/test_unrelated.py"] == {
        "bounded import dependency: src/office/self_review_proof.py",
    }


def _commit_all(root, message):
    git(root, "add", ".")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


def test_modified_test_module_is_selected(pr_repo):
    (pr_repo / "tests/test_unrelated.py").write_text("def test_new(): assert True\n")
    _, _, chosen = selection(pr_repo)
    assert "tests/test_unrelated.py" in chosen


def test_docs_change_still_checks_named_safety_smoke(pr_repo):
    (pr_repo / "README.md").write_text("new docs\n")
    _, changed, chosen = selection(pr_repo)
    assert changed == ["README.md"]
    assert set(SAFETY_SMOKE) <= set(chosen)


def test_version_invariant_runs_on_every_pr(pr_repo):
    (pr_repo / "README.md").write_text("new docs\n")
    _, _, chosen = selection(pr_repo)
    assert "tests/test_version_single_source.py" in chosen

@posix_names

def test_line_break_in_selected_test_path_fails_closed(pr_repo):
    # One name holds a newline and a pytest option; split at the newline it becomes an argument.
    (pr_repo / "tests" / "test_evil\n-k x.py").write_text("def test_evil(): pass\n")
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "line break name"], check=True)
    with pytest.raises(SelectionError, match="line break"):
        selection(pr_repo)


def _commit_index_path(pr_repo, path: str) -> None:
    """Commit a blob under a name the working tree may not hold (non-UTF-8 is refused on APFS)."""
    blob = subprocess.run(["git", "-C", str(pr_repo), "hash-object", "-w", "--stdin"],
                          input="def test_odd(): pass\n", capture_output=True, text=True,
                          check=True).stdout.strip()
    git(pr_repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "odd name"], check=True)

@posix_names

def test_carriage_return_in_selected_path_is_named_not_translated(pr_repo):
    _commit_index_path(pr_repo, "tests/test_c\rx.py")
    with pytest.raises(SelectionError, match="line break") as excinfo:
        selection(pr_repo)
    # Text mode would turn \r into \n, and the message would show that instead.
    assert repr("tests/test_c\rx.py") in str(excinfo.value)

@posix_names

def test_non_utf8_path_fails_closed_with_its_own_message(pr_repo):
    import os

    _commit_index_path(pr_repo, os.fsdecode(b"tests/test_bad\xff.py"))
    with pytest.raises(SelectionError, match="non-UTF-8"):
        selection(pr_repo)


def test_non_ascii_test_module_is_selected_not_quoted(pr_repo):
    # Newline git output quotes this path, so it would look like a non-test change.
    (pr_repo / "tests" / "test_café.py").write_text("def test_cafe(): pass\n")
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "non-ascii test"], check=True)
    _, changed, chosen = selection(pr_repo)
    assert changed == ["tests/test_café.py"]
    assert "tests/test_café.py" in chosen


def test_missing_safety_smoke_module_fails_closed(pr_repo):
    from scripts.select_pr_tests import SAFETY_SMOKE

    # Absent from the base as well, so the deleted-test guard does not fire first.
    git(pr_repo, "rm", "-q", SAFETY_SMOKE[0])
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "drop smoke"], check=True)
    git(pr_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (pr_repo / "README.md").write_text("new docs\n")
    with pytest.raises(SelectionError, match="Safety-smoke test modules are missing"):
        selection(pr_repo)


def test_safety_smoke_set_is_named_and_selected(pr_repo):
    from scripts.select_pr_tests import SAFETY_SMOKE

    (pr_repo / "README.md").write_text("new docs\n")
    reasons = {}
    _, _, chosen = selection(pr_repo, reasons=reasons)
    assert set(SAFETY_SMOKE) <= set(chosen)
    assert all("named safety smoke" in reasons[name] for name in SAFETY_SMOKE)


@posix_gate
@pytest.mark.parametrize("contracts", ["missing", "empty"])
def test_pr_shell_gate_fails_closed_without_contract_tests(pr_repo, contracts):
    import os

    script = Path(__file__).resolve().parents[1] / "scripts" / "validate.sh"
    dest = pr_repo / "scripts" / "validate.sh"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(script.read_text())
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "commit script"], check=True)
    if contracts == "empty":
        (pr_repo / "tests" / "contracts").mkdir()
    proc = subprocess.run(["bash", str(dest), "--pr"], cwd=pr_repo,
                          capture_output=True, text=True, env={**os.environ, "VALIDATE_WORKERS": "2"})
    assert proc.returncode == 2
    assert "tests/contracts is missing or has no test modules" in proc.stderr
    assert not (pr_repo / ".venv").exists()


def _install_shell_gate_fixture(pr_repo):
    import hashlib

    script = Path(__file__).resolve().parents[1] / "scripts" / "validate.sh"
    (pr_repo / "scripts").mkdir(exist_ok=True)
    (pr_repo / "scripts" / "validate.sh").write_text(script.read_text())
    for path in ("scripts/check_ecosystem.py", "scripts/select_pr_tests.py"):
        (pr_repo / path).write_text("pass\n")
    (pr_repo / "tests" / "conftest.py").write_text(
        'def pytest_addoption(parser):\n    parser.addoption("--all", action="store_true")\n    parser.addoption("--slow", action="store_true")\n')
    smoke = pr_repo / "tests" / "v31" / "test_verification_coverage.py"
    smoke.parent.mkdir(parents=True, exist_ok=True)
    smoke.write_text("def test_safety_smoke(): assert True\n")
    integrity = pr_repo / "tests" / "v31" / "test_issue_563_artifact_integrity.py"
    integrity.write_text("def test_safety_smoke(): assert True\n")
    selector_smoke = pr_repo / "tests" / "test_pr_test_selection.py"
    selector_smoke.write_text("def test_safety_smoke(): assert True\n")
    (pr_repo / "tests" / "test_affected.py").write_text("def test_affected(): assert True\n")
    contracts = pr_repo / "tests" / "contracts"
    contracts.mkdir()
    (contracts / "test_contract.py").write_text("def test_contract(): assert True\n")
    (pr_repo / "pyproject.toml").write_text("[project]\nname = 'gate-fixture'\n")
    (pr_repo / ".gitignore").write_text(".venv/\n")
    env_dir = pr_repo / ".venv" / "bin"
    env_dir.mkdir(parents=True)
    real_python = shlex.quote(sys.executable)
    fake_python = f'''#!/bin/bash
if [ "$1" = "-c" ]; then
  case "$2" in *hashlib*) exec {real_python} "$@" ;; esac
  [ -z "$PY_TOO_OLD" ]; exit $?
fi
case "$1" in
  scripts/check_ecosystem.py) exit 0 ;;
  scripts/select_pr_tests.py)
    if [ -n "$SELECTED_TESTS" ]; then printf '%s\\n' "$SELECTED_TESTS" > "$3"; else : > "$3"; fi
    exit 0 ;;
  -m)
    if [ -n "$PYTEST_ARGS_LOG" ]; then printf '%s\\n' "$@" > "$PYTEST_ARGS_LOG"; fi
    exec {real_python} "$@" ;;
esac
exit 99
'''
    write_launcher((env_dir / "python3"), fake_python)
    stamp = hashlib.sha256((pr_repo / "pyproject.toml").read_bytes()).hexdigest()
    (pr_repo / ".venv" / ".validate-stamp").write_text(stamp + "\n")
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "gate fixture"], check=True)
    return pr_repo / "scripts" / "validate.sh"

@posix_gate

def test_pr_shell_gate_executes_contracts_and_affected_selection(pr_repo):
    import os

    script = _install_shell_gate_fixture(pr_repo)
    selected_tests = "\n".join((*SAFETY_SMOKE, "tests/test_affected.py"))
    args_log = pr_repo / "pytest-args.log"
    proc = subprocess.run(["/bin/bash", str(script), "--pr"], cwd=pr_repo,
                          capture_output=True, text=True,
                          env={**os.environ, "VALIDATE_WORKERS": "1",
                               "SELECTED_TESTS": selected_tests,
                               "PYTEST_ARGS_LOG": str(args_log)})
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "SCOPED PR tests: contract suite" in proc.stdout
    assert "contract suite + safety smoke + changed-file affected tests" in proc.stdout
    assert re.search(r"\b6 passed\b", proc.stdout)
    pytest_args = args_log.read_text().splitlines()
    assert "tests/contracts/" in pytest_args
    assert (set(SAFETY_SMOKE) | {"tests/test_affected.py"}) <= set(pytest_args)

@posix_gate

def test_pr_shell_gate_handles_empty_selection_on_system_bash(pr_repo):
    import os

    script = _install_shell_gate_fixture(pr_repo)
    proc = subprocess.run(["/bin/bash", str(script), "--pr"], cwd=pr_repo,
                          capture_output=True, text=True,
                          env={**os.environ, "VALIDATE_WORKERS": "1"})
    assert proc.returncode == 2
    assert "No tests selected; refusing empty scoped validation" in proc.stderr


@posix_gate
@pytest.mark.parametrize("too_old", [False, True])
def test_pr_shell_gate_requests_any_supported_python_from_uv(pr_repo, too_old):
    import os
    import shutil

    script = _install_shell_gate_fixture(pr_repo)
    selected_tests = "\n".join((*SAFETY_SMOKE, "tests/test_affected.py"))
    python_stub = pr_repo / "python3.stub"
    shutil.copy2(pr_repo / ".venv" / "bin" / "python3", python_stub)
    if not too_old:
        # A too-old existing .venv is recreated instead; keep it for that case.
        shutil.rmtree(pr_repo / ".venv")
    fake_bin = pr_repo / "fake-bin"
    fake_bin.mkdir()
    uv = fake_bin / "uv"
    write_launcher(uv, '''#!/bin/bash
printf '%s\\n' "$*" >> "$UV_LOG"
if [ "$1" = "venv" ]; then
  mkdir -p .venv/bin
  cp "$PYTHON_STUB" .venv/bin/python3
  chmod +x .venv/bin/python3
  exit 0
fi
if [ "$1" = "pip" ]; then exit 0; fi
exit 99
''')
    env_log = pr_repo / "uv.log"
    proc = subprocess.run(["/bin/bash", str(script), "--pr"], cwd=pr_repo,
                          capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                               "PYTHON_STUB": str(python_stub), "UV_LOG": str(env_log),
                               "SELECTED_TESTS": selected_tests,
                               "PY_TOO_OLD": "1" if too_old else "",
                               "VALIDATE_WORKERS": "1"})
    assert "venv --python >=3.11 .venv" in env_log.read_text()
    if too_old:
        # The stub stays too old after recreation, so the gate must refuse rather than run.
        assert proc.returncode == 2, proc.stderr + proc.stdout
        assert "Recreating .venv with a supported Python" in proc.stdout
        assert "Python 3.11 or newer is required" in proc.stderr
        assert "SCOPED PR tests" not in proc.stdout
    else:
        assert proc.returncode == 0, proc.stderr + proc.stdout

@posix_gate

def test_build_resource_check_survives_early_grep_match(tmp_path):
    """grep -q exiting on the first match must not SIGPIPE the listing under pipefail."""
    import os

    lines = (Path(__file__).resolve().parents[1] / "scripts" / "validate.sh").read_text().splitlines()
    start = lines.index('if [ "${VALIDATE_BUILD:-0}" = "1" ]; then')
    body = "\n".join(lines[start + 1:lines.index("fi", start)])
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    listing = tmp_path / "listing.py"
    listing.write_text(
        "for name in ('office/_resources/config/config.default.yaml',\n"
        "             'office/_resources/docs/orchestrator-reference.md',\n"
        "             'office/_resources/docs/onboarding.md'):\n"
        "    print(name)\n"
        "for i in range(200000):\n"
        "    print('filler', i, 'x' * 40)\n")
    fake_python = fake_bin / "python3"
    write_launcher(fake_python, 
        "#!/bin/bash\n"
        'if [ "$1" = "-m" ] && [ "$2" = "build" ]; then mkdir -p dist && : > dist/x.whl; exit 0; fi\n'
        'if [ "$1" = "-m" ] && [ "$2" = "zipfile" ]; then exec '
        f"{shlex.quote(sys.executable)} {shlex.quote(str(listing))}; fi\n"
        "exit 99\n")
    proc = subprocess.run(["bash", "-c", f"set -euo pipefail\n{body}"], cwd=tmp_path,
                          capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"})
    assert proc.returncode == 0, proc.stderr


def test_missing_base_fails_closed(pr_repo):
    (pr_repo / "README.md").write_text("new docs\n")
    with pytest.raises(SelectionError, match="rev-parse"):
        selection(pr_repo, "refs/remotes/origin/not-real")


def test_no_changes_cannot_attest_scoped_gate(pr_repo):
    with pytest.raises(SelectionError, match="No changed files"):
        selection(pr_repo)


def test_deleted_test_refuses_to_silently_lose_coverage(pr_repo):
    (pr_repo / "tests/test_unrelated.py").unlink()
    with pytest.raises(SelectionError, match="test file was deleted"):
        selection(pr_repo)


@pytest.mark.parametrize("destination", ["docs/test_unrelated.py", "tests/helper.py"])
def test_renamed_test_refuses_to_silently_lose_coverage(pr_repo, destination):
    (pr_repo / destination).parent.mkdir(parents=True, exist_ok=True)
    git(pr_repo, "mv", "tests/test_unrelated.py", destination)
    with pytest.raises(SelectionError, match="test file was deleted"):
        selection(pr_repo)


def test_test_infrastructure_requires_full_validation(pr_repo):
    (pr_repo / "tests/conftest.py").write_text("# changed fixtures\n")
    git(pr_repo, "add", "tests/conftest.py")
    with pytest.raises(SelectionError, match="Test infrastructure changed"):
        selection(pr_repo)


def test_pytest_configuration_requires_full_validation(pr_repo):
    (pr_repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-k smoke'\n")
    git(pr_repo, "add", "pyproject.toml")
    with pytest.raises(SelectionError, match="Test configuration changed"):
        selection(pr_repo)


def test_unmapped_script_fails_closed(pr_repo):
    path = pr_repo / "scripts/new_runtime.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text("pass\n")
    git(pr_repo, "add", "scripts/new_runtime.py")
    with pytest.raises(SelectionError, match="No tests mapped"):
        selection(pr_repo)


def test_ignored_test_cannot_replace_committed_coverage(pr_repo):
    (pr_repo / ".gitignore").write_text("tests/test_new_runtime.py\n")
    (pr_repo / "tests/test_importer.py").write_text("from office import new_runtime\n")
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "tracked importer"], check=True)
    git(pr_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (pr_repo / "tests/test_new_runtime.py").write_text("def test_fake(): pass\n")
    (pr_repo / "src/office/new_runtime.py").write_text("pass\n")
    git(pr_repo, "add", "src/office/new_runtime.py")
    _, _, chosen = selection(pr_repo)
    assert "tests/test_new_runtime.py" not in chosen
    assert "tests/test_importer.py" in chosen


def test_many_indirect_importers_are_bounded(pr_repo):
    (pr_repo / "src/office/routing.py").write_text("def dispatch(): return 2\n")
    for idx in range(30):
        p = pr_repo / f"tests/test_extra_{idx:02d}.py"
        p.write_text("from office import routing\n")
    _, _, chosen = selection(pr_repo)
    extras = [p for p in chosen if p.startswith("tests/test_extra_")]
    assert len(extras) <= 1
    assert "tests/test_routing.py" in chosen
    assert "tests/v31/test_routing_fallback.py" in chosen


def test_uses_merge_base_so_updated_main_does_not_add_unrelated_tests(pr_repo):
    (pr_repo / "src/office/routing.py").write_text("def dispatch(): return 3\n")
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-qm", "feature"], check=True)
    # An unrelated commit on main should not become part of the feature diff.
    git(pr_repo, "checkout", "main")
    (pr_repo / "README.md").write_text("main advanced\n")
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-qm", "main"], check=True)
    git(pr_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(pr_repo, "checkout", "feature")
    _, changed, _ = selection(pr_repo)
    assert changed == ["src/office/routing.py"]


def test_unmapped_runtime_file_fails_closed(pr_repo):
    path = pr_repo / "src/office/new_runtime_subsystem.py"
    path.write_text("def subtle_bug(): return False\n")
    git(pr_repo, "add", "src/office/new_runtime_subsystem.py")
    with pytest.raises(SelectionError, match="No tests mapped to changed runtime module"):
        selection(pr_repo)


@posix_gate
@pytest.mark.parametrize("kind", ["tracked", "untracked_source", "root_conftest", "ignored_test"])
def test_pr_shell_gate_rejects_uncommitted_inputs_before_install(pr_repo, kind):
    import os
    script = Path(__file__).resolve().parents[1] / "scripts" / "validate.sh"
    dest = pr_repo / "scripts" / "validate.sh"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(script.read_text())
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", "commit script"], check=True)
    if kind == "tracked":
        (pr_repo / "README.md").write_text("dirty\n")
    elif kind == "untracked_source":
        (pr_repo / "src/office/untracked.py").write_text("SECRET = True\n")
    elif kind == "root_conftest":
        (pr_repo / "conftest.py").write_text("def pytest_collection_modifyitems(items): items.clear()\n")
    else:
        git(pr_repo, "config", "core.excludesFile", str(pr_repo / "exclude"))
        (pr_repo / "exclude").write_text("tests/test_ignored.py\n")
        (pr_repo / "tests/test_ignored.py").write_text("def test_fake(): pass\n")
    proc = subprocess.run(["bash", str(dest), "--pr"], cwd=pr_repo,
                          capture_output=True, text=True, env={**os.environ, "VALIDATE_WORKERS": "2"})
    assert proc.returncode == 2
    assert "Refusing a dirty source/test tree" in proc.stderr
    assert not (pr_repo / ".venv").exists()


def test_curated_distribution_builder_is_explicitly_covered():
    from scripts.select_pr_tests import SPECIAL
    assert "tests/contracts/test_plugin_distribution.py" in SPECIAL["scripts/build_plugin_distribution.py"]


def test_builder_change_selects_its_contract_module(pr_repo):
    contract = "tests/contracts/test_plugin_distribution.py"
    # The selector reads test modules from HEAD, so the contract module must be on the base branch.
    git(pr_repo, "checkout", "-q", "main")
    (pr_repo / "tests/contracts").mkdir(parents=True, exist_ok=True)
    (pr_repo / contract).write_text("def test_contract(): pass\n")
    git(pr_repo, "add", contract)
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "contract on base"], check=True)
    git(pr_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(pr_repo, "checkout", "-q", "feature")
    git(pr_repo, "merge", "-q", "--ff-only", "main")
    (pr_repo / "scripts").mkdir(exist_ok=True)
    (pr_repo / "scripts/build_plugin_distribution.py").write_text("def check(): return []\n")
    git(pr_repo, "add", "scripts/build_plugin_distribution.py")
    _, changed, chosen = selection(pr_repo)
    assert changed == ["scripts/build_plugin_distribution.py"]
    assert "tests/contracts/test_plugin_distribution.py" in chosen
    assert all((pr_repo / p).is_file() for p in chosen)


def _commit_all(pr_repo, message: str) -> None:
    git(pr_repo, "add", ".")
    subprocess.run(["git", "-C", str(pr_repo), "-c", "user.name=t", "-c",
                    "user.email=t@t", "commit", "-qm", message], check=True)


def test_hyphenated_script_selects_its_underscore_test(pr_repo):
    (pr_repo / "scripts").mkdir()
    (pr_repo / "scripts/agy-usage.py").write_text("print('agy')\n")
    (pr_repo / "tests/test_agy_usage.py").write_text("def test_agy(): pass\n")
    _commit_all(pr_repo, "hyphenated script and test")
    _, changed, chosen = selection(pr_repo)
    assert "scripts/agy-usage.py" in changed
    assert "tests/test_agy_usage.py" in chosen


def test_unmatched_hyphenated_script_still_fails_closed(pr_repo):
    (pr_repo / "scripts").mkdir()
    (pr_repo / "scripts/orphan-usage.py").write_text("print('x')\n")
    _commit_all(pr_repo, "unmatched hyphenated script")
    with pytest.raises(SelectionError, match="No tests mapped to changed runtime module scripts/orphan-usage.py"):
        selection(pr_repo)


# --- slow and e2e tier (tests/slow_tests.txt) ---------------------------------------------------------------

def _load_module(name: str, path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_TESTS_DIR = Path(__file__).resolve().parent
_conftest = _load_module("_office_tests_conftest", _TESTS_DIR / "conftest.py")
_manifest_tool = _load_module("_office_slow_manifest", _TESTS_DIR.parent / "scripts" / "slow_test_manifest.py")
_real_load = _conftest.load_slow_manifest


class _Item:
    def __init__(self, nodeid: str, *marks: str):
        self.nodeid = nodeid
        self.marks = set(marks)
        self.fixturenames: list[str] = []
        self.name = nodeid.rsplit("::", 1)[-1]
        self.module = type("M", (), {"__name__": "tests.test_fake"})

    def add_marker(self, marker):
        self.marks.add(marker.name)

    def get_closest_marker(self, name):
        return object() if name in self.marks else None


class _Config:
    def __init__(self, *, all=False, slow=False, markexpr=""):
        self.options = {"--all": all, "--slow": slow, "markexpr": markexpr}
        self.deselected: list = []
        owner = self
        self.hook = type("H", (), {"pytest_deselected": staticmethod(lambda items: owner.deselected.extend(items))})

    def getoption(self, name):
        return self.options[name]


def _select(monkeypatch, tmp_path, config: _Config, manifest: str = "slow 1.0 t.py::listed\n"):
    path = tmp_path / "slow_tests.txt"
    path.write_text(manifest, encoding="utf-8")
    monkeypatch.setattr(_conftest, "load_slow_manifest", lambda: _real_load(path))
    items = [_Item("t.py::plain"), _Item("t.py::integ", "integration"), _Item("t.py::leg", "legacy"),
             _Item("t.py::marked_slow", "slow"), _Item("t.py::marked_e2e", "e2e"), _Item("t.py::listed")]
    _conftest.pytest_collection_modifyitems(config, items)
    return {i.nodeid.split("::")[1] for i in items}



@pytest.mark.parametrize("flags, kept", [
    ({}, {"plain"}),
    ({"all": True}, {"plain", "integ", "leg"}),
    ({"all": True, "slow": True}, {"plain", "integ", "leg", "marked_slow", "marked_e2e", "listed"}),
    ({"slow": True}, {"plain", "marked_slow", "marked_e2e", "listed"}),
    ({"markexpr": "slow"}, {"plain", "integ", "leg", "marked_slow", "marked_e2e", "listed"}),
], ids=["default", "all", "all-and-slow", "slow-only", "own-marker-expression"])
def test_tiers_keep_slow_and_e2e_out_unless_slow_is_given(monkeypatch, tmp_path, flags, kept):
    assert _select(monkeypatch, tmp_path, _Config(**flags)) == kept


def test_a_manifest_line_marks_its_test_with_the_listed_marker(monkeypatch, tmp_path):
    config = _Config(all=True, slow=True)
    path = tmp_path / "slow_tests.txt"
    path.write_text("e2e 9.0 t.py::listed\n", encoding="utf-8")
    monkeypatch.setattr(_conftest, "load_slow_manifest", lambda: _real_load(path))
    item = _Item("t.py::listed")
    _conftest.pytest_collection_modifyitems(config, [item])
    assert "e2e" in item.marks and "slow" not in item.marks


def test_manifest_parsing_keeps_parameter_ids_with_spaces_and_skips_comments(tmp_path):
    path = tmp_path / "slow_tests.txt"
    path.write_text("# header\n\nslow 3.2 a.py::test_x[one two]\n  # indented comment\ne2e 8.0 b.py::C::test_y\n",
                    encoding="utf-8")
    assert _real_load(path) == {"a.py::test_x[one two]": "slow", "b.py::C::test_y": "e2e"}
    assert _real_load(tmp_path / "missing.txt") == {}


def test_a_malformed_manifest_line_stops_collection_with_its_line_number(tmp_path):
    path = tmp_path / "slow_tests.txt"
    path.write_text("# ok\nslow 1.0 a.py::t\nfast 2.0 a.py::u\n", encoding="utf-8")
    with pytest.raises(pytest.UsageError, match=r"slow_tests.txt:3"):
        _real_load(path)


def test_checked_in_manifest_lists_only_real_markers_and_existing_modules():
    entries = _real_load()
    assert entries, "tests/slow_tests.txt is empty: regenerate it with scripts/slow_test_manifest.py"
    assert set(entries.values()) <= {"slow", "e2e"}
    missing = {n.split("::")[0] for n in entries if not (_TESTS_DIR.parent / n.split("::")[0]).is_file()}
    assert not missing, f"manifest names modules that do not exist: {sorted(missing)}"


def _junit(path: Path, *cases: tuple[str, str, float]) -> Path:
    body = "".join(f'<testcase classname="{c}" name="{n}" time="{t}"/>' for c, n, t in cases)
    path.write_text(f'<testsuites><testsuite>{body}</testsuite></testsuites>', encoding="utf-8")
    return path


def test_manifest_tool_lists_only_tests_at_or_above_the_threshold_and_classifies_lifecycles(tmp_path):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_flow.py").write_text(
        "def test_lifecycle(env):\n    start_inline(env)\n    env.office('dispatch', 'T1')\n\n"
        "def test_busy():\n    sum(range(10))\n\n"
        "def test_quick():\n    pass\n")
    junit = _junit(tmp_path / "j.xml", ("tests.test_flow", "test_lifecycle", 12.0), ("tests.test_flow", "test_busy", 2.5),
                   ("tests.test_flow", "test_quick", 0.1), ("tests.test_flow", "test_busy", 3.5),
                   ("tests.test_gone", "test_ghost", 99.0))
    durations = _manifest_tool.read_durations([junit], root)
    assert durations == {"tests/test_flow.py::test_lifecycle": 12.0, "tests/test_flow.py::test_busy": 3.5,
                         "tests/test_flow.py::test_quick": 0.1}, "a test seen twice keeps its longest time; unknown modules are dropped"
    rows = [line for line in _manifest_tool.build(durations, 2.0, root).splitlines() if not line.startswith("#")]
    assert rows == ["slow 3.5 tests/test_flow.py::test_busy", "e2e 12.0 tests/test_flow.py::test_lifecycle"]


def test_manifest_tool_check_flags_a_stale_file(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_a.py").write_text("def test_a():\n    pass\n")
    junit = _junit(tmp_path / "j.xml", ("tests.test_a", "test_a", 5.0))
    out = tmp_path / "slow_tests.txt"
    monkeypatch.setattr(_manifest_tool, "ROOT", root)
    assert _manifest_tool.main([str(junit), "--output", str(out), "--check"]) == 1
    assert _manifest_tool.main([str(junit), "--output", str(out)]) == 0
    assert _manifest_tool.main([str(junit), "--output", str(out), "--check"]) == 0
    assert "slow 5.0 tests/test_a.py::test_a" in out.read_text()


@posix_gate
def test_validate_rejects_worker_counts_outside_one_to_eight():
    script = Path(__file__).resolve().parents[1] / "scripts" / "validate.sh"
    for bad in ("0", "9", "many"):
        proc = subprocess.run(["/bin/bash", str(script), "--full"], capture_output=True, text=True,
                              env={**os.environ, "VALIDATE_WORKERS": bad})
        assert proc.returncode == 2 and "VALIDATE_WORKERS must be 1 to 8" in proc.stderr, (bad, proc.stderr)


@posix_gate
@pytest.mark.parametrize("env_extra, expected, absent", [
    ({}, ["-n", "8", "--dist", "worksteal", "--all"], ["--slow"]),
    ({"VALIDATE_SLOW": "1", "VALIDATE_WORKERS": "5"}, ["-n", "5", "--dist", "worksteal", "--all", "--slow"], []),
], ids=["full-default", "full-with-slow"])
def test_full_run_defaults_to_eight_workers_and_adds_slow_only_on_request(pr_repo, env_extra, expected, absent):
    script = _install_shell_gate_fixture(pr_repo)
    for unimportable in ("tests/test_routing.py", "tests/v31/test_routing_fallback.py", "tests/test_unrelated.py"):
        (pr_repo / unimportable).unlink()
    args_log = pr_repo / "pytest-args.log"
    env = {k: v for k, v in os.environ.items() if k not in ("VALIDATE_WORKERS", "VALIDATE_SLOW")}
    proc = subprocess.run(["/bin/bash", str(script), "--full"], cwd=pr_repo, capture_output=True, text=True,
                          env={**env, "PYTEST_ARGS_LOG": str(args_log), **env_extra})
    assert proc.returncode == 0, proc.stderr + proc.stdout
    args = args_log.read_text().splitlines()
    assert args[args.index("-n"):args.index("-n") + 4] == expected[:4]
    assert all(flag in args for flag in expected) and not any(flag in args for flag in absent)


@posix_gate
def test_pr_gate_keeps_two_workers_and_runs_selected_slow_tests(pr_repo):
    script = _install_shell_gate_fixture(pr_repo)
    args_log = pr_repo / "pytest-args.log"
    env = {k: v for k, v in os.environ.items() if k != "VALIDATE_WORKERS"}
    proc = subprocess.run(["/bin/bash", str(script), "--pr"], cwd=pr_repo, capture_output=True, text=True,
                          env={**env, "PYTEST_ARGS_LOG": str(args_log), "SELECTED_TESTS": "tests/test_affected.py"})
    assert proc.returncode == 0, proc.stderr + proc.stdout
    args = args_log.read_text().splitlines()
    assert args[args.index("-n") + 1] == "2" and "--all" in args and "--slow" in args and "--dist" not in args
