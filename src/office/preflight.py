"""office preflight: read-only checks an executor runs before office submit.

Each check names what is wrong and the exact repair; preflight itself changes
nothing. The verdict line and exit code say what the caller does next:

  PREFLIGHT ready  exit 0   run office submit
  PREFLIGHT fix    exit 1   apply the listed repairs, then preflight again
  PREFLIGHT wait   exit 75  the task is paused but this session still holds it;
                            poll preflight until it is ready, then submit
  PREFLIGHT stop   exit 4   terminal for this session (lease lost, superseded,
                            cancelled, blocked on the orchestrator): emit the
                            status block and stop; never retry. Each distinct stop
                            (and a fix after the self-review round cap) is also an
                            orchestrator event, so `office wait` returns for it

A lost lease is never reacquired here. Only the orchestrator moves a task to a
new holder (office revoke / rerun); a worker that reclaims its own lease would
undo the takeover that revoked it.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath

from office import contract, briefs, db, discovery, lane_repair, paths, planfile, state, submit
from office.result import Result

EXIT = {"ready": 0, "fix": 1, "stop": 4, "wait": 75}
# Pauses the orchestrator resolves while the worker keeps its lease; anything
# else that pauses or blocks a task ends this session's part in it.
WAITABLE = ("plan defect", "contract amendment", "brief defect", "stacked after")


def _git(wt: Path, *args: str) -> str:
    return paths.git(wt, *args, check=False)


def _restack_unmerged(run: dict, wt: Path, restack: dict, res) -> list[str]:
    """Fix items for dependencies Office's restack could not merge (its merge conflicted and
    was aborted), whether or not this is a fix round: every one still missing from HEAD."""
    conflict = restack.get("conflict") or {}
    if not conflict.get("commit"):
        return []
    from office import gates
    head = _git(wt, "rev-parse", "HEAD")
    out = []
    for dep in restack.get("unmerged") or [conflict]:
        sha = dep.get("commit") or ""
        if subprocess.run(["git", "-C", str(wt), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode:
            res.lines.append(f"restack: dependency commit {sha[:12]} ({dep.get('task')} {dep.get('revision')}) is not in "
                             "this repository; ask the orchestrator")
            continue
        if not head or not gates._is_ancestor(run, sha, head):
            out.append(f"restack: merge {dep.get('task')} {dep.get('revision')} into this worktree (git merge {sha}); "
                       "Office's restack conflicted. Resolve, commit, rerun the checks")
    return out


def _contains(wt: Path, head: str, commit: str | None) -> bool:
    """Whether `head` holds `commit`; False when either is not known here."""
    return bool(head and commit) and paths.is_ancestor(wt, commit, head)


def _packet(run: dict, d: dict) -> dict:
    try:
        return json.loads((paths.run_dir(run["id"]) / "dispatches" / d["id"] / "packet.json").read_text())
    except (OSError, ValueError):
        return {}


_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")  # the whole sha: a prefix cannot vouch for HEAD
_ACCEPT_REF = re.compile(r"accept=([1-9][0-9]{0,5})")
_LOCATION = re.compile(r"(.+):[0-9]+(?:-[0-9]+)?")
_MUTATION = "mutation=failed"
_BLOCKERS = ("high", "medium")
_TEST_DIRS = ("test", "tests", "__tests__", "spec", "specs", "e2e")
_TEST_DIR_SUFFIX = re.compile(r"(?:[._-]tests?|uitests?)$")  # Calc.Tests/, AppUITests/
_TEST_NAME = re.compile(r"(^tests?\.|^test[_-]|[_-]tests?\.|\.tests?\.|[_.-]spec\.|\.cy\.)")
_TEST_STEM = re.compile(r"(?:[a-z0-9]Tests?|UITests?)\.")  # CalcTests.cs, FeatureUITests.swift
_NOT_TESTS = ("__init__.py", "conftest.py")
_NOT_CODE = (".md", ".markdown", ".txt", ".rst", ".json", ".yml", ".yaml", ".toml", ".lock", ".csv", ".snap", ".bin", ".xml",
             ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".pdf", ".html", ".log", ".ini", ".cfg", ".pyc", ".jsonl", ".tsv", ".sql", ".golden")
_DOC_EXTENSIONS = (".md", ".markdown", ".rst", ".txt", ".adoc")
_DOC_DIRS = ("docs", "doc")


def _is_doc_path(rel: str) -> bool:
    """True if rel looks like a documentation file or documentation directory."""
    if not rel:
        return False
    entry = rel.replace("\\", "/").strip()
    p = PurePosixPath(entry)
    if any(part.lower() in _DOC_DIRS for part in p.parts):
        return True
    if p.suffix.lower() in _DOC_EXTENSIONS:
        return True
    if p.stem.lower() in planfile._ROOT_DOC_FILES:
        return True
    return False


def _is_doc_task(scope: list[str], changed: list[str] | None = None) -> bool:
    """True when the task's scope (and any committed changes) touch only documentation."""
    if not scope and not changed:
        return False
    if scope and not all(_is_doc_path(s) for s in scope):
        return False
    if changed and not all(_is_doc_path(c) for c in changed):
        return False
    return True


def _is_independent_review(arg: str) -> bool:
    cleaned = " ".join(arg.strip().rstrip(".").split()).lower()
    return (cleaned in ("verified by independent review", "verified by independent reviewer")
            or cleaned.startswith(("verified by independent review:", "verified by independent review -",
                                   "verified by independent reviewer:", "verified by independent reviewer -")))


def _one_line(text: str, limit: int = 160) -> str:
    text = "".join(c if c.isprintable() else " " for c in text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _parse_disposition(raw: str, severity: str = "") -> tuple[dict | None, str]:
    """(disposition, "") or (None, why it is malformed). `fixed` takes an optional test path, then
    `mutation=failed` (the test failed with the fix reverted), `dismissed` a reason, `contract-conflict`
    the ACCEPT line it would break; the rest take nothing."""
    kind, _, arg = raw.strip().partition(" ")
    arg = arg.strip()
    if kind not in briefs.LEDGER_DISPOSITIONS:
        return None, f"disposition must be one of {', '.join(briefs.LEDGER_DISPOSITIONS)}"
    if kind == "fixed":
        words = arg.split()
        if words and words[0].startswith("mutation="):
            return None, f"`fixed` names the test path before {_MUTATION}"
        if any(w.startswith("mutation=") and w != _MUTATION for w in words):
            return None, f"the mutation result must be `{_MUTATION}`: revert the fix, the test must fail, restore it"
        if severity != "low":
            if _is_independent_review(arg):
                pass
            elif len(words) > 2:
                return None, f"`fixed` takes `<test path> {_MUTATION}`"
            elif len(words) == 2 and words[1] != _MUTATION:
                return None, f"the mutation result must be `{_MUTATION}`: revert the fix, the test must fail, restore it"
    if kind in ("open", "out-of-scope") and arg:
        return None, f"`{kind}` takes no argument"
    if kind == "dismissed" and not arg:
        return None, "`dismissed` needs a reason"
    if kind == "contract-conflict" and not _ACCEPT_REF.fullmatch(arg):
        return None, "`contract-conflict` needs accept=<n>, the ACCEPT line it would break"
    if kind == "fixed":
        arg = " ".join(arg.split())  # one space between the words, as the checks read them
    return {"kind": kind, "arg": arg}, ""


def parse_ledger(text: str) -> tuple[dict, list[str]]:
    """The ledger as {commit, round, lenses, findings} plus one error per line that is not in the
    format briefs.ledger_lines() states. A bad line is an error, never skipped; blank lines are the only
    lines that carry nothing."""
    led: dict = {"commit": None, "round": None, "lenses": {}, "findings": []}
    errors: list[str] = []
    for n, raw in enumerate(text.lstrip("\ufeff").split("\n"), 1):
        line = raw.strip()
        if not line:
            continue

        def bad(why: str) -> None:
            errors.append(f"line {n}: {why}: {_one_line(line, 80)}")

        word, _, rest = line.partition(" ")
        rest = rest.strip()
        if word == "COMMIT":
            if led["commit"] is not None:
                bad("second COMMIT line")
            elif not _SHA.fullmatch(rest):
                bad("COMMIT needs the full sha of HEAD (40 hex digits)")
            else:
                led["commit"] = rest.lower()
        elif word == "ROUND":
            if led["round"] is not None:
                bad("second ROUND line")
            elif not re.fullmatch(r"[0-9]{1,2}", rest) or not 1 <= int(rest) <= briefs.MAX_REVIEW_ROUNDS:
                bad(f"ROUND must be 1-{briefs.MAX_REVIEW_ROUNDS}")
            else:
                led["round"] = int(rest)
        elif word == "LENS":
            name, _, status = rest.partition(" ")
            verb, _, reason = status.strip().partition(" ")
            if name not in briefs.LEDGER_LENSES:
                bad(f"LENS must be one of {', '.join(briefs.LEDGER_LENSES)}")
            elif name in led["lenses"]:
                bad(f"second LENS line for {name}")
            elif verb == "reviewed" and not reason.strip():
                led["lenses"][name] = None
            elif verb == "skipped" and reason.strip():
                led["lenses"][name] = reason.strip()
            else:
                bad("LENS needs `reviewed` or `skipped <reason>`")
        elif word == "FINDING":
            left, sep, disp_raw = rest.rpartition(" | ")
            head, sep2, summary = left.partition(" | ")
            sev, _, tail = head.strip().partition(" ")
            lens, _, location = tail.strip().partition(" ")
            location = location.strip()
            disp, why = _parse_disposition(disp_raw, severity=sev) if sep and sep2 else (None, "")
            if not (sep and sep2):
                bad("FINDING needs `<severity> <lens> <file:line> | <summary> | <disposition>`")
            elif sev not in briefs.LEDGER_SEVERITIES:
                bad(f"severity must be one of {', '.join(briefs.LEDGER_SEVERITIES)}")
            elif lens not in briefs.LEDGER_LENSES:
                bad(f"the finding's lens must be one of {', '.join(briefs.LEDGER_LENSES)}")
            elif not _LOCATION.fullmatch(location) or " " in location:
                bad("location must be one word, file:line")
            elif not summary.strip():
                bad("FINDING needs a summary")
            elif disp is None:
                bad(why)
            else:
                led["findings"].append({"severity": sev, "lens": lens, "location": location,
                                        "summary": summary.strip(), "line": n, **disp})
        else:
            bad("unknown line (expected COMMIT, ROUND, LENS or FINDING)")
    return led, errors


def _test_file_exists(wt: Path, rel: str) -> bool:
    rel = rel.split("::", 1)[0]  # a pytest node id names its file first
    if os.path.isabs(rel):
        return False
    try:
        target = (wt / rel).resolve()
        target.relative_to(wt.resolve())
        return target.is_file()
    except (OSError, ValueError, RuntimeError):  # OSError: a name too long to stat; RuntimeError: a symlink loop before 3.13
        return False


def _is_test_path(rel: str) -> bool:
    """A file that can hold a test: named like one or under a test directory, and not a doc, data or
    package-marker file. A Rust source file counts only through a `::tests::<name>` id (inline tests)."""
    file, _, node = rel.replace("\\", "/").partition("::")
    path = PurePosixPath(file)
    if path.suffix.lower() in _NOT_CODE or path.name in _NOT_TESTS:
        return False
    if path.suffix == ".rs" and node.split("::")[0] in ("test", "tests"):
        return True
    return bool(_TEST_NAME.search(path.name.lower()) or _TEST_STEM.search(path.name)
                or any(d.lower() in _TEST_DIRS or _TEST_DIR_SUFFIX.search(d.lower()) for d in path.parent.parts))


def _finding_file(wt: Path, location: str) -> str | None:
    """The worktree-relative file a `file:line` location names; None when it lies outside the worktree."""
    file = _LOCATION.fullmatch(location).group(1)
    if os.path.isabs(file):
        try:
            file = str(Path(file).resolve().relative_to(wt.resolve()))
        except (OSError, ValueError, RuntimeError):
            return None
    file = posixpath.normpath(file.replace("\\", "/"))
    return None if file == ".." or file.startswith("../") else file


def _names_a_test(wt: Path, rel: str) -> bool:
    """The name looks like a test's and so does what it resolves to (a test-named symlink to calc.py is
    not one), and a `file::name` id names something the file contains."""
    file, sep, node = rel.partition("::")
    try:
        target = (wt / file).resolve().relative_to(wt.resolve())
        if not (_is_test_path(rel) and _is_test_path(target.as_posix() + sep + node)):
            return False
        if not sep:
            return True
        name = node.split("::")[-1].split("[")[0]
        return bool(name) and name in (wt / target).read_text(encoding="utf-8", errors="replace")[:2_000_000]
    except (OSError, ValueError, RuntimeError):
        return False


def _committed(wt: Path, rel: str) -> bool:
    """HEAD holds the file: a staged or untracked copy is not committed, and a name with glob characters
    is read literally (ls-files would treat `test_a[1].py` as a pattern)."""
    return bool(paths.git(wt, "rev-parse", "--verify", "-q", f"HEAD:{posixpath.normpath(rel.split('::', 1)[0])}", check=False).strip())


def _same_file(a: Path, b: Path) -> bool:
    """One file under two names: true on a case-insensitive checkout, false for a distinct file on a case-sensitive one."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _in_scope(wt: Path, rel: str, scope: list[str]) -> bool:
    """On a case-insensitive checkout `CALC.PY` opens the tracked, in-scope `calc.py`: judge the name git
    tracks. On a case-sensitive one it is a different file, and the name as written decides."""
    if planfile.path_in_scope(rel, scope):
        return True
    if not (wt / rel).exists() or paths.git(wt, "ls-files", "-z", "--", f":(literal){rel}", check=False):
        return False  # no such file, or git tracks exactly this name: it is not another casing of one
    real = [f for f in paths.git(wt, "ls-files", "-z", check=False).split("\0") if f.lower() == rel.lower()]
    return any(planfile.path_in_scope(f, scope) and _same_file(wt / rel, wt / f) for f in real)


def check_ledger(text: str, head: str, accept: list[str], scope: list[str], wt: Path,
                 tier: str = "deep", changed: list[str] | None = None) -> tuple[list[str], list[str]]:
    """(stop, fix) lines for a ledger's text. Every line of `fix` names its repair. Only the inline
    tier may skip a lens (the brief's other tiers cover all four); the focused tier of a new run takes two lenses and
    one round. `head` is the full sha, `scope` the
    task's SCOPE: a finding of any severity is out-of-scope only when its file is outside it."""
    from office import self_review_subagents
    led, errors = parse_ledger(text)
    stop: list[str] = []
    fix = [f"ledger {e}" for e in errors]
    if led["commit"] is None:
        fix.append("ledger: no COMMIT line; name HEAD " + head[:12])
    elif led["commit"] != head.strip().lower():
        # #806: print enough of both shas to tell them apart, never two identical-looking values.
        shown = 12 if led["commit"][:12] != head.strip().lower()[:12] else 40
        fix.append(f"ledger: names commit {led['commit'][:shown]} but HEAD is {head.strip()[:shown]}; the review is "
                   "stale: re-review what changed, then update COMMIT")
    if led["round"] is None:
        fix.append("ledger: no ROUND line")
    if tier == briefs.FOCUSED:
        if (led["round"] or 1) > briefs.FOCUSED_REVIEW_ROUNDS:
            fix.append(f"ledger: self-review is one round: use ROUND {briefs.FOCUSED_REVIEW_ROUNDS} and stop reviewing")
        platform = self_review_subagents.platform_relevant(changed if changed is not None else scope)
        for lens in ("edge-cases", "test-strength", "platform"):
            if lens not in led["lenses"]:
                fix.append(f"ledger: lens {lens} has no line: add `LENS {lens} reviewed` or `LENS {lens} skipped <reason>`")
            elif led["lenses"][lens] is not None and (lens != "platform" or platform):
                fix.append(f"ledger: lens {lens} must be reviewed" if lens != "platform" else
                           "ledger: platform must be reviewed: the diff touches platform or build files")
    else:
        for lens in briefs.LEDGER_LENSES:
            if lens not in led["lenses"]:
                fix.append(f"ledger: lens {lens} has no line: add `LENS {lens} reviewed` or `LENS {lens} skipped <reason>`")
            elif led["lenses"][lens] is not None and tier != "inline":
                fix.append(f"ledger: lens {lens} is skipped, but the {tier} tier reviews all four lenses: review it and "
                           f"write `LENS {lens} reviewed`")
    cap = briefs.FOCUSED_REVIEW_ROUNDS if tier == briefs.FOCUSED else briefs.MAX_REVIEW_ROUNDS
    last_round = (led["round"] or 1) >= cap
    for f in led["findings"]:
        what = f"line {f['line']}: {f['severity']} {_one_line(f['location'], 80)} {_one_line(f['summary'])}"
        if f["kind"] == "contract-conflict":
            n = int(_ACCEPT_REF.fullmatch(f["arg"]).group(1))
            if n > len(accept):
                fix.append(f"ledger {what}: accept={n} but the brief has {len(accept)} ACCEPT lines")
            else:
                stop.append(f"contract-conflict: {what} would break ACCEPT {n}: \"{_one_line(accept[n - 1])}\"; "
                            "do not change the contract yourself: report it")
        elif f["kind"] == "open" and f["severity"] in _BLOCKERS and last_round:
            stop.append(f"self-review: round {cap} ended with a finding still open ({what}); "
                        "the round cap is spent: report it")
        elif f["kind"] == "open":
            fix.append(f"ledger {what} is open: fix it and mark it `fixed <test path> {_MUTATION}`, or mark it "
                       "`dismissed <reason>` or `out-of-scope`")
        elif f["kind"] == "out-of-scope":
            file = _finding_file(wt, f["location"])
            if file is not None and _in_scope(wt, file, scope):
                proof = f"fixed <test path> {_MUTATION}" if f["severity"] in _BLOCKERS else "fixed"
                fix.append(f"ledger {what} is marked out-of-scope, but {_one_line(file, 80)} is inside SCOPE: fix it and "
                           f"mark it `{proof}`, or `dismissed <reason>`")
        elif f["kind"] == "fixed" and f["severity"] in _BLOCKERS:
            if _is_independent_review(f["arg"]):
                file = _finding_file(wt, f["location"])
                is_doc_fix = file is not None and _is_doc_path(file)
                if _is_doc_task(scope, changed) and is_doc_fix:
                    continue
                if not _is_doc_task(scope, changed):
                    fix.append(f"ledger {what} is marked fixed without a test path: code tasks require a test path: "
                               f"write the test, prove it fails without the fix, then `fixed <test path> {_MUTATION}`")
                else:
                    fix.append(f"ledger {what} is marked fixed without a test path: only doc fixes can be verified "
                               f"by independent review: write the test, prove it fails without the fix, then `fixed <test path> {_MUTATION}`")
                continue
            test, _, proof = f["arg"].partition(" ")
            if not test:
                fix.append(f"ledger {what} is marked fixed without a test path: write the test, prove it fails "
                           f"without the fix, then `fixed <test path> {_MUTATION}`")
            elif not _test_file_exists(wt, test):
                fix.append(f"ledger {what} names test {_one_line(test, 80)}, which is not a file in this worktree")
            elif not _committed(wt, test):
                fix.append(f"ledger {what} names test {_one_line(test, 80)}, which HEAD does not contain: commit it")
            elif not _names_a_test(wt, test):
                fix.append(f"ledger {what} names {_one_line(test, 80)}, which is not a test file: name the test that "
                           "proves the fix")
            elif proof != _MUTATION:
                fix.append(f"ledger {what} has no mutation proof: revert the fix, run {_one_line(test, 80)}, confirm it "
                           f"fails, restore the fix, then `fixed {_one_line(test, 80)} {_MUTATION}`")
    return stop, fix


def _in_scope_changes(wt: Path, task: dict, changed: list[str]) -> tuple[list[str], list[str]]:
    """(committed, pending) in-scope files: `changed` is the committed diff, pending is every uncommitted
    edit or new file. Neither lists the ledger. A task with no file scope has none."""
    if not task["scope"]:
        return [], []
    pending = _git(wt, "diff", "--name-only", "-z", "HEAD").split("\0") \
        + _git(wt, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    def mine(files):
        return sorted({f for f in files if f and f != briefs.LEDGER_FILE and planfile.path_in_scope(f, task["scope"])})
    return mine(changed), mine(pending)


def ledger_verdict(wt: Path, task: dict, changed: list[str], head: str, tier: str = "deep", *,
                   submission: bool = False, require: bool = False) -> tuple[list[str], list[str]]:
    """(stop, fix) for the task's self-review ledger; both empty when none is owed. The ledger names
    HEAD, so uncommitted in-scope work is a preflight fix. Submit captures that work and applies only
    the ledger's stop/fix verdict. A submission with no ledger passes only when `require` is false (a run
    pinned before #421, or a declared exemption); otherwise in-scope work with no ledger is a fix (#421)."""
    name = briefs.LEDGER_FILE
    if paths.git(wt, "ls-files", "--", name, check=False).strip() or paths.git(wt, "ls-tree", "HEAD", "--", name, check=False).strip():
        return [], [f"ledger: {name} is committed or staged; leave it untracked: git rm --cached {name} (commit "
                    "that removal), then update the ledger's COMMIT"]
    committed, pending = _in_scope_changes(wt, task, changed)
    if not submission and not committed and not pending:
        return [], []
    uncommitted = [f"ledger: uncommitted in-scope changes ({', '.join(pending[:6])}): commit them first, the "
                   "ledger names HEAD"] if pending and not submission else []
    text = submit._read_untracked_text(wt, name, briefs.LEDGER_MAX_CHARS)
    if text is None and os.path.lexists(wt / name):
        return [], uncommitted + [f"ledger: {name} must be a regular untracked file (not a symlink or hard link)"]
    if text is None:
        if submission and not (require and (committed or pending)):
            return [], []
        return [], uncommitted + [f"ledger: no {name}; run the SELF-REVIEW and write it in this worktree root in "
                                  "the format the brief gives"]
    if len(text) > briefs.LEDGER_MAX_CHARS:
        return [], uncommitted + [f"ledger: {name} is over {briefs.LEDGER_MAX_CHARS} characters; keep one short line "
                                  "per finding"]
    stop, fix = check_ledger(text, head, task["accept"] or [], task["scope"] or [], wt, tier, changed)
    return stop, uncommitted + fix


def _sed_backups(wt: Path) -> list[str]:
    """Untracked `<file>-e` next to a tracked `<file>`: BSD sed took `-e` as the
    -i backup suffix, so a GNU-style `sed -i -e` edit was not what it looked like."""
    tracked = set(_git(wt, "ls-files", "-z").split("\0"))
    others = _git(wt, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return sorted(f for f in others if f.endswith("-e") and f[:-2] in tracked)


def ledger_round(wt: Path) -> int | None:
    """The round the worktree's self-review ledger names, or None without a readable one."""
    text = submit._read_untracked_text(wt, briefs.LEDGER_FILE, briefs.LEDGER_MAX_CHARS)
    return parse_ledger(text)[0]["round"] if text else None


def committed_changes(wt: Path, base: str, head: str, dep_bases: list[str]) -> list[str]:
    """Files the task committed: base..head, narrowed to those that also differ from every dependency base."""
    changed = [f for f in _git(wt, "diff", "--name-only", "-z", base, head).split("\0") if f]
    for b in dep_bases:
        if b != base:
            also = set(_git(wt, "diff", "--name-only", "-z", b, head).split("\0"))
            changed = [f for f in changed if f in also]
    return changed


def review_changes(con, task: dict, wt: Path, base: str, head: str, dep_bases: list[str]) -> list[str]:
    """The committed changes the producer self-review covers: `committed_changes`, or none when HEAD's tree is
    the tree of the task's accepted revision. Resubmitting the accepted work unchanged (say, after an amendment
    demoted the task) is empty work, which owes no ledger (#781). Uncommitted edits still count as pending."""
    rid = task.get("accepted_revision_id")
    row = (con.execute("SELECT tree_sha, commit_sha, base_commit FROM revisions WHERE id=?", (rid,)).fetchone()
           if rid else None)
    if row and row["tree_sha"] and _git(wt, "rev-parse", f"{head}^{{tree}}").strip() == row["tree_sha"]:
        return []
    if row and row["base_commit"] and _same_patch(wt, row["base_commit"], row["commit_sha"], base, head):
        # A restack moved the base under the accepted work but the task's own change is the same patch: the
        # accepted self-review still covers it, so the ack-only rerun owes no new ledger (#1127).
        return []
    return committed_changes(wt, base, head, dep_bases)


def _patch_id(wt: Path, base: str, head: str) -> str:
    """git's stable patch id for base..head, or "" when there is no diff or git cannot compute it."""
    diff = paths.git(wt, "diff", "--no-renames", "--binary", base, head, check=False)
    if not diff:
        return ""
    # --verbatim: whitespace is part of the change (Python indentation); an older git without it fails closed.
    out = paths.git(wt, "patch-id", "--verbatim", check=False, input_text=diff + "\n")
    return out.split()[0] if out else ""


def _same_patch(wt: Path, old_base: str, old_head: str, base: str, head: str) -> bool:
    if (old_base, old_head) == (base, head):
        return False  # the tree comparison above already decided this one
    old = _patch_id(wt, old_base, old_head)
    return bool(old) and old == _patch_id(wt, base, head)


def ledger_gate(con, run: dict, task: dict, d: dict, wt: Path, base: str, head: str,
                dep_bases: list[str], *, stop: list[str], fix: list[str],
                submission: bool = False, require: bool = False) -> tuple[list[str], list[str], bool]:
    """Check the ledger against the committed diff and signal the orchestrator when required.

    `stop` and `fix` are preflight's other findings, so both commands choose the
    same signal verdict and reasons without duplicating the ledger gate.
    """
    changed = review_changes(con, task, wt, base, head, dep_bases)
    tier = briefs.run_self_review_tier(run)
    ledger_stop, ledger_fix = ledger_verdict(
        wt, task, changed, head, tier,
        submission=submission, require=require)
    all_stop = stop + ledger_stop
    all_fix = fix + ledger_fix
    signaled = bool(all_stop or (all_fix and (ledger_round(wt) or 0) >= (
        briefs.FOCUSED_REVIEW_ROUNDS if tier == briefs.FOCUSED else briefs.MAX_REVIEW_ROUNDS)))
    if signaled:
        verdict = "stop" if all_stop else "fix"
        # Only an open finding line is what the rounds were for; any other repair is said as what it is (#1732).
        reasons = all_stop or [(_CAP_REPAIR if item.startswith("ledger line ") else _LEDGER_REPAIR) + item for item in all_fix]
        _signal(con, run, task["id"], d, verdict, reasons)
    return ledger_stop, ledger_fix, signaled


_CAP_REPAIR = "self-review round cap spent with repairs outstanding: "
_LEDGER_REPAIR = "a repair is needed before submit: "


def _quoted(text: str) -> str:
    """Reason text made safe to embed in a double-quoted `office prompt` argument."""
    return _one_line(text, 160).replace('"', "'")


def _repair_next(dispatch_id: str, item: str) -> str:
    """The prompt that fixes the one repair a spent self-review round cap or a failed proof left outstanding.
    The generic `fixed <test> mutation=failed` advice fits only a finding line (#1130)."""
    def prompt(text: str) -> str:
        return f'office prompt {dispatch_id} -- "{text}, run `office preflight`, then `office submit`"'
    if "revert-and-fail proof" in item:
        if "no check of this task can run" in item:
            return prompt("no task check can run the named test: name a test that one of the task's checks runs (or add "
                          "the check first with office amend --add-check)")
        if "environment error" in item:
            return prompt("the proof run hit an environment error, not a test failure: fix the environment the named "
                          "test needs (or name a test that runs here)")
        return prompt("the revert-and-fail proof failed: make the named test fail with the source reverted and pass "
                      "restored")
    if item.startswith("ledger: names commit"):
        return prompt("the ledger COMMIT is stale: re-review what changed since, then update COMMIT to HEAD")
    if item.startswith(("ledger: lens", "ledger: platform must be")):
        return prompt("review the lens the ledger names and write `LENS <name> reviewed`")
    if item.startswith("ledger: no ") and briefs.LEDGER_FILE in item:
        return prompt(f"write {briefs.LEDGER_FILE} in the worktree root after the last commit")
    if item.startswith("ledger: uncommitted"):
        return prompt(f"commit the in-scope changes first ({_quoted(item[len('ledger: '):])})")
    if item.startswith("ledger: "):  # name the refusal itself, never a generic placeholder (#1130)
        return prompt(f"repair the ledger: {_quoted(item[len('ledger: '):])}")
    if _MUTATION in item:
        return prompt(f"mark the line `fixed <test> {_MUTATION}` (or dispose it via `office prompt`)")
    return prompt("repair the ledger line the reason names")


def _signal_next(task_id: str, dispatch_id: str, reason: str, amend_ids: str | None = None,
                 step: tuple[str, str] | None = None) -> str:
    """The command the orchestrator runs for a stopped worker, by what stopped it. `amend_ids` is the scope an
    amendment names when it is not the task: a lane repair's members. `step` is `lane_repair.amend_step`, for a change
    to the contract itself."""
    amend = amend_ids or task_id
    if reason.startswith("contract-conflict"):
        first, target = step or ("", amend)
        return (f'{first}office amend {target} --contract -- "<change the ACCEPT line>", or office prompt {dispatch_id} -- '
                '"<decision>" if the finding is wrong')
    if reason.startswith("findings:"):  # a fix round with nothing to fix: a prompt records neither findings nor a delta
        rerun = f"office revoke {task_id} then office rerun {task_id} --fresh once findings are recorded"
        if amend != task_id:  # a lane repair: an amendment of its members never reaches it (#1719)
            return rerun
        return f'office amend {amend} -- "<what to fix>" (delivered to the session), or {rerun}'
    if reason.startswith("superseded"):  # a stale session ended itself; the current holder continues
        return f"none: {task_id} has a newer session; office status shows it"
    for prefix in (_CAP_REPAIR, _LEDGER_REPAIR):
        if reason.startswith(prefix):
            return _repair_next(dispatch_id, reason[len(prefix):])
    if reason.startswith("self-review: round"):  # an open medium or high finding at the round cap (#1130)
        # The worker reported it as told; the orchestrator decides, so the hint names the finding and the choices.
        found = re.search(r"\((line \d+:.*)\); the round cap", reason)
        what = _quoted(found.group(1)) if found else "the open finding"
        return (f'office prompt {dispatch_id} -- "<your decision on {what}: fix it with a test and mark it '
                f'`fixed <test> {_MUTATION}`, or mark it `dismissed <reason>`>, run `office preflight`, '
                f'then `office submit`", or office revoke {task_id} then office rerun {task_id} --fresh')
    if "revert-and-fail proof" in reason:
        return _repair_next(dispatch_id, reason)
    if reason.startswith("self-review"):
        return f'office prompt {dispatch_id} -- "<decision>", or office revoke {task_id} then office rerun {task_id} --fresh'
    return f"office status; then office rerun {task_id} --resume|--fresh or office revoke {task_id}"


def _signal(con, run: dict, task_id: str | None, d: dict, verdict: str, reasons: list[str]) -> None:
    """Preflight's one side effect: an orchestrator event per distinct reason it stopped for. The
    worktree is never touched."""
    with db.transaction(con, run["id"]):
        task = state.get_task(con, run["id"], task_id) if task_id else None
        amend_ids = lane_repair.amend_scope(con, run, task) if task else None
        step = lane_repair.amend_step(con, run, task) if task else None
        for reason in reasons:
            state.signal_orchestrator(con, run, source=f"preflight {verdict}", task_id=task_id, dispatch_id=d["id"],
                                      reason=reason,
                                      next_step=_signal_next(task_id or "<task>", d["id"], reason, amend_ids, step))


def preflight(con, run: dict, cwd: Path) -> Result:
    res = Result()
    stop: list[str] = []
    fix: list[str] = []
    wait: list[str] = []

    d = submit._worktree_dispatch(con, run, cwd)
    env_dispatch = os.environ.get("OFFICE_DISPATCH_ID")
    if d is None and env_dispatch:
        d = state.get_dispatch(con, env_dispatch)
        if d is not None and d["run_id"] != run["id"]:
            d = None  # another run's dispatch is not this worker
    if d is None or d["role"] != "executor":
        found = discovery.task_worktree(con, cwd)
        res.lines = ["PREFLIGHT stop", "role: no executor dispatch owns this directory"]
        res.next = (f"cd {found[1]['worktree']} and run office preflight there" if found
                    else "run office preflight from your task worktree; if you are not an executor, do not submit")
        res.exit_code = EXIT["stop"]
        if d is not None:
            _signal(con, run, d.get("task_id"), d, "stop", [res.lines[1]])
        return res
    task = state.get_task(con, run["id"], d["task_id"])
    ddir = paths.run_dir(run["id"]) / "dispatches" / d["id"]
    wt = Path(d["worktree"]).resolve()
    res.data = {"task": task["id"], "dispatch": d["id"], "worktree": str(wt)}

    # 1. Role and identity. A shell env cannot be repaired from a child process,
    # so the repair is the line to prefix to office submit in the same shell.
    role = os.environ.get("OFFICE_ROLE")
    source = f". {shlex.quote(str(ddir / 'agent.env'))}"  # a bare C:\... loses its backslashes in Git Bash
    if role != "executor" or (env_dispatch and env_dispatch != d["id"]):
        fix.append(f"role: OFFICE_ROLE={role or 'unset'}, dispatch={env_dispatch or 'unset'}; "
                   f"submit in one command: {source} && office submit")
    res.data["source"] = source
    here = paths.repo_identity(cwd)
    if here is None or here[0] != wt:
        fix.append(f"worktree: submit refuses outside the task worktree; cd {wt}")

    # 2. Ownership. Superseded or lease-lost is terminal for this session.
    if task["current_dispatch_id"] != d["id"]:
        stop.append(f"superseded: {task['id']} now belongs to dispatch {task['current_dispatch_id']}")
    else:
        from office import dispatch as dispatch_mod
        if dispatch_mod.live_lease(con, run["id"], d["lease_id"]) is None:
            stop.append(f"lease-lost: {task['id']} lease {d['lease_id']} was revoked or taken over")

    # 3. Task state.
    status, reason = task["status"], task.get("pause_reason") or ""
    if status in ("paused", "blocked", "cancelled") and not submit.self_blocked(task):
        if status == "paused" and reason.startswith(WAITABLE) and not stop:
            wait.append(f"paused: {task['id']} {reason}")
        else:
            stop.append(f"{status}: {task['id']} {reason}".rstrip())

    # 4. An amendment delivered to this session is work to apply and acknowledge, and a fix round must
    # have work: open findings, or an amendment. A relaunch of a task that never submitted has no
    # fix round (no prior revision) but still carries its amendment.
    packet = _packet(run, d)
    amendments = con.execute("SELECT amendment_id, status FROM deliveries WHERE run_id=? AND task_id=? AND dispatch_id=? "
                             "AND status IN ('queued','delivered','applied') ORDER BY target_version",
                             (run["id"], task["id"], d["id"])).fetchall()
    fix_rev = (con.execute("SELECT applied_version FROM revisions WHERE run_id=? AND task_id=? AND id=?",
                           (run["id"], task["id"], packet["fix_of"])).fetchone() if packet.get("fix_of") else None)
    if fix_rev is not None:
        # An ack-only session that ended applied its amendment for this task: the rerun inherits that work, so a
        # delivery above the fix_of revision's applied version counts as this round's amendment.
        amendments += con.execute("SELECT amendment_id, status FROM deliveries WHERE run_id=? AND task_id=? "
                                  "AND dispatch_id IS NOT ? AND status='applied' AND target_version>? "
                                  "ORDER BY target_version",
                                  (run["id"], task["id"], d["id"], fix_rev["applied_version"] or 0)).fetchall()
    for a in amendments:
        if a["status"] == "applied":
            res.lines.append(f"amendment: {a['amendment_id']} applied")
        else:
            fix.append(f"amendment: {a['amendment_id']} is delivered to you but not acknowledged: apply it, then "
                       f"office ack {a['amendment_id']}")
    fix += _restack_unmerged(run, wt, packet.get("restack") or {}, res)
    if packet.get("fix_of"):
        rows = con.execute("SELECT code, severity, location, summary FROM findings WHERE run_id=? AND task_id=? "
                           "AND " + contract.TASK_WORK_FINDINGS + " ORDER BY created_at NULLS FIRST", (run["id"], task["id"])).fetchall()
        res.lines += [f"finding: {r['code']} [{r['severity']}] {r['location'] or ''} {r['summary']}" for r in rows]
        restack = packet.get("restack") or {}
        if restack.get("merged") or restack.get("conflict"):
            # A restack-only round (`office rerun` after a dependency moved) is work of its own:
            # the merged dependency must be built, checked and resubmitted (#331).
            merged = ", ".join(f"{m['task']} {m['revision']}" for m in restack.get("merged") or [])
            # The packet never changes after launch: whether the merge is done is read from HEAD (#1756).
            conflict, now = restack.get("conflict"), _git(wt, "rev-parse", "HEAD")
            still_open = conflict and not all(_contains(wt, now, dep.get("commit"))
                                              for dep in restack.get("unmerged") or [conflict])
            res.lines.append("restack: "
                             + (f"this round brings the worktree onto {merged}; " if merged else "")
                             + ("resolve the merge conflict first; " if still_open else "")
                             + "rerun the checks and resubmit")
        elif not rows and not amendments and (fix_rev is None or task.get("accepted_revision_id") == packet["fix_of"]):
            stop.append(f"findings: fix round for {packet['fix_of']} but no open findings or amendments are recorded; "
                        f"the orchestrator resolves it with: office amend {task['id']} -- \"<what to fix>\" (delivered "
                        f"to this session), or office revoke {task['id']} then office rerun {task['id']} --fresh once "
                        "findings are recorded")
        elif not rows and not amendments:
            # A revoked or ended session left the revision unaccepted with nothing open against it: the rerun may
            # resubmit the tree as it is.
            res.lines.append(f"resubmit: {packet['fix_of']} is not accepted and has no open findings; resubmit the tree "
                             "as it is, or with your changes")

    # 5. Scope: tracked edits outside the contract are refused at submit.
    head = _git(wt, "rev-parse", "HEAD")
    # The committed diff: the self-review ledger vouches for HEAD.
    base, dep_bases = submit.attribution(con, run, task, d, head)
    # Submit captures uncommitted edits too, so scope is judged on the worktree as it is now.
    touched = [f for f in _git(wt, "diff", "--no-renames", "--name-only", "-z", base).split("\0") if f]
    for b in dep_bases:
        also = set(_git(wt, "diff", "--no-renames", "--name-only", "-z", b).split("\0"))
        touched = [f for f in touched if f in also]
    outside = [f for f in touched if not planfile.path_in_scope(f, task["scope"]) and not submit._harness_path(f)]
    if outside:
        listed = " ".join(outside[:10])
        fix.append(f"scope: tracked edits outside SCOPE: {listed}; revert tool-stamped ones with "
                   f"git checkout {base[:12]} -- <file>, or ask: office submit --request-scope <file> -- \"<reason>\"")
    res.data["outside_scope"] = outside

    # 5b. Scope-none evidence: submit refuses a file it already ingested.
    if not task["scope"]:
        ev = submit._read_evidence(wt)
        if ev and ev[2] in submit._ingested_digests(con, run, task["id"]):
            fix.append(f"evidence: {briefs.EVIDENCE_FILE} repeats evidence already submitted for {task['id']}; "
                       "write it fresh for this submission")

    # 6. Silent BSD sed failures.
    backups = _sed_backups(wt)
    if backups:
        fix.append(f"sed: BSD sed wrote backup files {' '.join(backups[:10])}: a `sed -i -e` edit used `-e` as the "
                   "backup suffix; check git diff that each edit landed, delete the backups, and rebuild anything "
                   "generated from those files")
    res.data["sed_backups"] = backups

    # 7. Self-review ledger: the brief's SELF-REVIEW block says what it holds.
    ledger_stop, ledger_fix, _ = ledger_gate(con, run, task, d, wt, base, head, dep_bases,
                                             stop=stop, fix=fix)
    stop += ledger_stop
    fix += ledger_fix
    if not (stop or fix or wait):
        from office import self_review_proof
        proof = self_review_proof.gate(con, run, task, wt, base, head,
                                       review_changes(con, task, wt, base, head, dep_bases), execute=True)
        if not proof["ok"]:
            fix.append("self-review: " + proof["reason"])
        res.data["self_review_proof"] = proof

    res.data["head"] = head
    verdict = "stop" if stop else "fix" if fix else "wait" if wait else "ready"
    if verdict == "ready":
        with db.transaction(con, run["id"]):
            state.clear_preflight_stalls(con, run, task_id=task["id"], dispatch_id=d["id"])
    res.lines = [f"PREFLIGHT {verdict}"] + [f"stop: {s}" for s in stop] + [f"fix: {f}" for f in fix] \
        + [f"wait: {w}" for w in wait] + res.lines
    res.data["verdict"] = verdict
    res.exit_code = EXIT[verdict]
    res.next = {
        "ready": f"{source} && office submit",
        "fix": "apply each fix above, then office preflight",
        "wait": "poll office preflight every 60s (Monitor or a sleep loop) until it prints ready, then submit; "
                "stop if it prints stop",
        "stop": "do not retry; end with the STATUS block (SUBMIT=refused: <the stop line>) and stop",
    }[verdict]
    return res
