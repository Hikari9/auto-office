#!/usr/bin/env bash
# Full validation remains available; --pr runs contracts, safety smoke and affected tests.
# No GitHub Actions CI by maintainer decision (#120).
# The pre-push hook invokes --pr; bare invocation keeps the full regression gate.
# VALIDATE_BUILD=1 also builds the wheel and checks it carries the packaged resources.
# VALIDATE_WORKERS=1..8 sets the pytest workers: --pr defaults to 2, the full run to 8 with --dist worksteal.
# VALIDATE_SLOW=1 adds the slow and e2e tests (tests/slow_tests.txt) to the full run; --pr always includes selected ones.
set -euo pipefail
mode="full"
case "${1:-}" in
  --pr) mode="pr"; shift ;;
  --full) shift ;;
  "") ;;
  *) echo "Usage: scripts/validate.sh [--pr|--full]" >&2; exit 2 ;;
esac
if [ "$#" -ne 0 ]; then
  echo "Unexpected validate arguments: $*" >&2
  exit 2
fi
# Default 2 for --pr (selected tests are few) and 8 for the full run (docs/validation.md).
default_workers=8
[ "$mode" = "pr" ] && default_workers=2
workers="${VALIDATE_WORKERS:-$default_workers}"
case "$workers" in
  [1-8]) ;;
  *) echo "[VALIDATE] VALIDATE_WORKERS must be 1 to 8 (default $default_workers for this mode)" >&2; exit 2 ;;
esac
cd "$(git rev-parse --show-toplevel)"

# A git hook exports GIT_DIR, GIT_INDEX_FILE and friends. Tests that run git inside their
# own temp fixture repos would inherit them and commit onto the branch being pushed.
unset $(git rev-parse --local-env-vars)

# Scope test evidence to exactly the pushed commit. Dirty tracked code or
# untracked runnable sources could shadow the committed tree and falsely pass.
if [ "$mode" = "pr" ]; then
  input_paths=(src tests scripts adapters catalog config .githooks ':(top,glob)*.py' pytest.ini tox.ini setup.cfg pyproject.toml)
  untracked="$(git ls-files --others --exclude-standard -- "${input_paths[@]}")"
  ignored="$(git ls-files --others --ignored --exclude-standard -- "${input_paths[@]}" | \
    grep -Ev '(^|/)(__pycache__|\.pytest_cache)/|\.py[co]$|(^|/)\.DS_Store$' || true)"
  if ! git diff --quiet HEAD -- || [ -n "$untracked" ] || [ -n "$ignored" ]; then
    echo "[PR GATE] Refusing a dirty source/test tree; commit changes before validation" >&2
    exit 2
  fi
  if [ ! -d tests/contracts ] || [ -z "$(find tests/contracts -type f -name 'test_*.py' -print -quit)" ]; then
    echo "[PR GATE] tests/contracts is missing or has no test modules; refusing scoped validation" >&2
    exit 2
  fi
fi


# The tree under test, taken before any check runs: a commit that lands during
# the run must not be stamped as validated.
start_tree=""
[ -z "$(git status --porcelain -- . ':!dist')" ] && start_tree="$(git rev-parse 'HEAD^{tree}')"

# Same install as the old CI job: an editable package plus test deps, in a repo-local venv.
# A user-site install is not enough: some tests point HOME at a temp dir, which hides it.
# pip is configured for --user installs on some hosts, which a venv (and build's isolated env) rejects.
export PIP_USER=0
# A Windows (Git Bash) venv keeps its executables in Scripts/ as python.exe.
VBIN=.venv/bin VPY=.venv/bin/python3
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) VBIN=.venv/Scripts VPY=.venv/Scripts/python.exe ;; esac
if [ -x "$VPY" ] && ! "$VPY" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
  echo "== Recreating .venv with a supported Python"
  rm -rf .venv
fi
if [ ! -x "$VPY" ]; then
  echo "== Creating .venv"
  if command -v uv >/dev/null 2>&1; then
    uv venv --python '>=3.11' .venv
  else
    python3 -m venv .venv
  fi
fi
if ! "$VPY" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
  echo "[VALIDATE] Python 3.11 or newer is required" >&2
  exit 2
fi
# Reinstall only when the dependency declaration changed, so an existing .venv picks up new
# test deps (e.g. pytest-xdist) without being rebuilt on every run.
stamp="$("$VPY" -c 'import hashlib; print(hashlib.sha256(open("pyproject.toml", "rb").read()).hexdigest())')"
if [ "$(cat .venv/.validate-stamp 2>/dev/null)" != "$stamp" ]; then
  echo "== Installing package and test deps"
  # Use uv for the Hatchling/PEP 660 editable install and host pip configuration.
  if command -v uv >/dev/null 2>&1; then
    uv pip install -q --python "$VPY" -e '.[test]' build
  else
    "$VPY" -m pip install -q -e '.[test]' build
  fi
  echo "$stamp" > .venv/.validate-stamp
fi
export PATH="$PWD/$VBIN:$PATH"
# There, python3 may be missing or the Store stub: run the venv interpreter by absolute path.
[ "$VBIN" = .venv/bin ] || { VPY="$PWD/$VPY"; python3() { "$VPY" "$@"; }; }

# scripts/ is the retained 3.0 helper surface; its own tests run as that pinned helper.
export OFFICE_PINNED_LEGACY=1
# Inherited pytest configuration can silently filter collection even with
# --all (notably PYTEST_ADDOPTS='-m unit'). The gate owns its selection.
unset PYTEST_ADDOPTS PYTEST_PLUGINS

echo "== Ecosystem check"
python3 scripts/check_ecosystem.py

# PR selection still uses --all --slow so selected integration, legacy, slow and e2e tests are never
# hidden by the default tier filter. The full run leaves slow and e2e out unless VALIDATE_SLOW=1.
if [ "$mode" = "pr" ]; then
  selection_file="$(mktemp)"
  trap 'rm -f "$selection_file"' EXIT
  python3 scripts/select_pr_tests.py --output "$selection_file"
  selected_tests=()
  while IFS= read -r selected_test; do
    selected_tests+=("${selected_test%$'\r'}")  # a Windows Python writes CRLF
  done < "$selection_file"
  if [ "${#selected_tests[@]}" -eq 0 ]; then
    echo "[PR GATE] No tests selected; refusing empty scoped validation" >&2
    exit 2
  fi
  echo "== SCOPED PR tests: contract suite + safety smoke + changed-file affected tests"
  python3 -m pytest tests/contracts/ "${selected_tests[@]}" -q -n "$workers" --all --slow
elif [ "${VALIDATE_SLOW:-0}" = "1" ]; then
  echo "== Full test suite (unit, integration, legacy, slow, e2e; visual tests skip without Playwright)"
  python3 -m pytest tests/ -q -n "$workers" --dist worksteal --all --slow
else
  echo "== Full test suite (unit, integration, legacy; slow and e2e excluded, VALIDATE_SLOW=1 adds them; visual tests skip without Playwright)"
  python3 -m pytest tests/ -q -n "$workers" --dist worksteal --all
fi

echo "== Adapter validation"
for f in adapters/seed/*.yaml; do
  python3 -c 'import sys; from office.cli import main; sys.exit(main(["harness", "validate", "--file", sys.argv[1]]))' "$f"
done

if [ "${VALIDATE_BUILD:-0}" = "1" ]; then
  echo "== Build the distribution"
  rm -rf dist
  python3 -m build --wheel
  # Capture the listing once: grep -q exiting early would SIGPIPE zipfile under pipefail.
  listing="$(python3 -m zipfile -l dist/*.whl)"
  grep -q office/_resources/config/config.default.yaml <<<"$listing"
  grep -q office/_resources/docs/orchestrator-reference.md <<<"$listing"
  grep -q office/_resources/docs/onboarding.md <<<"$listing"
fi

echo "== Validation passed"
# Record the pass as a receipt keyed by the committed tree. No check reads it:
# the pre-push hook reruns this gate on every push, and landing attests from
# run evidence (verification_coverage.py). Only a clean tree is stamped, since
# otherwise the tree that passed is not the one being pushed.
if [ -n "$start_tree" ] && [ -z "$(git status --porcelain -- . ':!dist')" ] \
    && [ "$(git rev-parse 'HEAD^{tree}')" = "$start_tree" ]; then
  # Keep scoped and full receipts separate; scoped results must never
  # satisfy a full-suite validation stamp.
  if [ "$mode" = "pr" ]; then
    stamps="$(git rev-parse --git-common-dir)/office-pr-validated"
  else
    stamps="$(git rev-parse --git-common-dir)/office-validated"
  fi
  mkdir -p "$stamps" && touch "$stamps/$start_tree"
fi
