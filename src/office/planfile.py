"""PLAN.md: the plan a planner authors, parsed into tasks.

The plan is content, not bookkeeping. It is Markdown with a few `key: value`
lines per task so a planner never writes JSON:

    ## Requirements
    done:
    - a user can reset their password
    blast_radius: repo
    lightweight: typo fix in one doc line, no behavior change   (optional, #424; needs an explicit low blast_radius)
    non_goals:
    - no SSO changes
    actions:
    - deploy preview | preconditions: tests pass
    checks: pytest -q
    run_gear: M   (optional recommendation; never lowers the intake gear or risk floor)
    run_gear_why: coupled auth and API changes across three packages
    end_state: e2e
    deploy_prod: vercel deploy --prod
    deploy_verify: curl -fsS https://example.test/health

    ## Tasks
    ### T1: Reset endpoint
    scope: src/auth/**, tests/auth/**
    shared: src/auth/gateManifest.ts
    depends: none
    checks: pytest -q tests/auth
    accept:
    - POST /reset returns 202 for a known email
    visual: none
    route: codex/gpt-6-luna@high, agy/gemini-3.8-flash@medium
    route_why: mechanical rename; the plan pins every edit
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from office import task_descriptors

TASK_HEADING = re.compile(r"^###\s+(T\d+)\s*[:.\-–]\s*(.+?)\s*$")
SECTION = re.compile(r"^##\s+(.+?)\s*$")
KEYVAL = re.compile(r"^([A-Za-z_][A-Za-z_ ]*?)\s*:\s*(.*)$")
# Run-level Requirements keys also accept hyphens (`non-goals:`); task fields do not.
REQ_KEYVAL = re.compile(r"^([A-Za-z_][A-Za-z_ -]*?)\s*:\s*(.*)$")
# Run-level Requirements fields; an indented `key:` line with one of these ends a wrapped list item.
REQUIREMENT_KEYS = frozenset({
    "goal", "done", "non_goals", "actions", "checks", "blast_radius", "irreversible",
    "size_class", "run_gear", "run_gear_why", "lightweight", "end_state", "deploy_preview", "deploy_prod", "deploy_verify",
})


def requirement_key(raw: str) -> str:
    """The one normalization for run-level Requirements keys: case, spaces and hyphens fold to `snake_case`."""
    return raw.strip().lower().replace(" ", "_").replace("-", "_")


BLAST = ("local", "repo", "production", "production-data")
SIZES = ("XS", "S", "M", "L", "XL")
# How far a run goes after its PRs (3.2): stop and ask, preview deploy only,
# merge only, or merge + prod deploy end to end.
END_STATES = ("ask", "preview", "merge", "e2e")
# A scope entry this prefix marks (written as `shared: <paths>` on a task) is an
# append-only registry several tasks may edit (an auth gate manifest, an
# endpoint list, a mock table). Two shared entries never overlap: leases and
# plan review do not serialize them, and the compose step merges the appends.
SHARED = "+"
LIST_KEYS = {"accept", "done", "non_goals", "non-goals", "actions", "checks", "notes", "interfaces", "phases", "questions"}
WRAPPED_TASK_LIST_KEYS = {"accept", "interfaces"}
TASK_FIELD_KEYS = LIST_KEYS | task_descriptors.PLAN_KEYS | {
    "scope", "shared", "depends", "visual", "route", "route_why", "lane", "converge", "accept_needs", "integration_risk",
}
VISUAL_KEYS = {"url", "start", "reference", "viewports", "states", "selectors", "strict", "affects", "ready", "auth",
               "deviations", "capture", "ready_timeout"}


# office writes the plan diagram into PLAN.md between these markers; the block
# is output, never plan content, so it is stripped before parsing and hashing.
DIAGRAM_BEGIN = "<!-- office:diagram"
DIAGRAM_END = "<!-- /office:diagram -->"
_DIAGRAM_BLOCK = re.compile(r"\n*<!-- office:diagram.*?<!-- /office:diagram -->\n*", re.S)


def strip_generated(text: str) -> str:
    return _DIAGRAM_BLOCK.sub("\n", text).rstrip("\n") + "\n" if DIAGRAM_BEGIN in text else text


@dataclass
class ParsedPlan:
    requirements: dict = field(default_factory=dict)
    tasks: list[dict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    run_checks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Structured scope problems, so a revision can keep what the accepted plan already had:
    # (task id, entry, error text) and (task a, task b, shared entry, error text).
    entry_problems: list[tuple] = field(default_factory=list)
    check_problems: list[tuple] = field(default_factory=list)
    pair_problems: list[tuple] = field(default_factory=list)


def _is_no_check(value: str) -> bool:
    return value.strip().lower() in ("none", "n/a")


_CHECK_PROGRAM = re.compile(
    r"(?:\S*/)?(?:pytest|python[\d.]*|uv|tox|nox|ruff|mypy|pyright|flake8|black|npm|npx|pnpm|yarn|bunx?|deno|node|tsc|eslint|"
    r"prettier|jest|vitest|playwright|make|just|cargo|go|git|bash|sh|docker|php|composer|ruby|bundle|rake|gradlew?|mvnw?|"
    r"dotnet|swift|xcodebuild|[\w-]+\.(?:sh|py|js|mjs))(?=\s|$)")
_QUOTED = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\"""", re.S)


def _joined_commands(command: str) -> tuple[str, bool] | None:
    """Why `command` looks like several checks on one line and whether that is sure, else None. The shell gives a
    comma outside quotes to the first program as text, so the commands after it never run (#1715). It is sure when a
    program that checks code follows the comma; other words can be text (`echo hello, world`)."""
    first, *after = re.split(r",\s+(?=\S)", _QUOTED.sub("x", command))
    if not after:
        return None
    why = (f"check {command!r} would run as one command: a comma does not separate checks; write one command per "
            "`checks:` line or `- ` bullet, or quote the comma if it belongs to the command")
    prints = first.split()[:1] in (["echo"], ["printf"])
    return why, not prints and any(_CHECK_PROGRAM.match(part) for part in after)


def _split_list(value: str) -> list[str]:
    value = value.strip()
    if not value or value.lower() in ("none", "-", "n/a"):
        return []
    return [v.strip() for v in re.split(r"[,;]", value) if v.strip()]


def parse(text: str) -> ParsedPlan:
    text = strip_generated(text)
    plan = ParsedPlan()
    section = None
    task: dict | None = None
    list_key: str | None = None
    task_item_indent: int | None = None
    in_visual = False
    req: dict = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if not line.strip():
            task_item_indent = None  # a blank line ends a soft wrap
            continue
        if line.strip().startswith("<!--"):
            continue
        m = SECTION.match(line)
        if m and not line.startswith("###"):
            section = m.group(1).strip().lower()
            task, list_key, task_item_indent, in_visual = None, None, None, False
            if section not in ("requirements", "questions", "tasks"):
                plan.warnings.append(f"`## {m.group(1).strip()}` (line {lineno}) does not reach the executors: put what a "
                                     "task must follow in that task's block")
            continue
        m = TASK_HEADING.match(line)
        if m:
            task = {"id": m.group(1), "title": m.group(2), "scope": [], "depends": [], "interfaces": [],
                    "accept": [], "checks": None, "visual": None, "descriptor": {}, "notes": [], "line": lineno}
            plan.tasks.append(task)
            section = "tasks"
            list_key, task_item_indent, in_visual = None, None, False
            continue
        stripped = line.strip()
        indented = raw.startswith((" ", "\t"))
        indent = len(raw[:len(raw) - len(raw.lstrip(" \t"))].expandtabs(4)) if indented else 0
        if stripped.startswith(("- ", "* ")):
            item = stripped[2:].strip()
            if section == "questions":
                plan.questions.append(item)
            elif task is not None and list_key:
                _append(task, list_key, item)
                task_item_indent = indent if list_key in WRAPPED_TASK_LIST_KEYS else None
            elif task is None and section == "requirements" and list_key:
                req.setdefault(list_key, []).append(item)
            continue
        in_req = section == "requirements" and task is None
        m = (REQ_KEYVAL if in_req else KEYVAL).match(stripped)
        if (section == "requirements" and task is None and
                list_key and indented and
                isinstance(req.get(list_key), list) and req[list_key] and
                (m is None or
                 requirement_key(m.group(1)) not in REQUIREMENT_KEYS)):
            # Markdown soft-wrapped list item: preserve the full user requirement.
            req[list_key][-1] += " " + stripped
            continue
        key = (requirement_key(m.group(1)) if in_req else m.group(1).strip().lower().replace(" ", "_")) if m else None
        if (task is not None and list_key in WRAPPED_TASK_LIST_KEYS and task_item_indent is not None
                and indent > task_item_indent and key not in TASK_FIELD_KEYS):
            # Only this bullet owns its indented prose, including text containing a colon.
            # A recognized task field still starts a new field at any indentation.
            task[list_key][-1] += " " + stripped
            continue
        task_item_indent = None
        if not m:
            if task is not None:
                task["notes"].append(stripped)
            elif in_req:
                plan.warnings.append(f"Requirements line {lineno} does not reach the executors: it is neither a "
                                     f"`key: value` line nor a list item ({stripped[:60]!r})")
            continue
        value = m.group(2).strip()
        if task is not None and in_visual and indented and key in VISUAL_KEYS:
            task["visual"][key] = value
            continue
        in_visual = False
        if task is not None:
            list_key = key if (not value and key in LIST_KEYS) else None
            if key in ("scope", "shared"):
                for e in _split_list(value):
                    task.setdefault("entry_lines", {})[(SHARED + e.lstrip(SHARED)) if key == "shared" else e] = lineno
            if key == "scope":
                task["scope"] = _split_list(value) + [s for s in task["scope"] if is_shared(s)]
                task["scope_none"] = _is_no_check(value)  # `none`: no file scope (a comment or issue edit)
            elif key == "shared":
                task["scope"] += [SHARED + p.lstrip(SHARED) for p in _split_list(value)]
            elif key == "depends":
                task["depends"] = _split_list(value)
            elif key == "interfaces":
                task["interfaces"] = _split_list(value)
                if task["interfaces"]:  # the split breaks a signature at its commas: the brief needs it whole (#1750)
                    task["interfaces_text"] = value
                list_key = "interfaces" if not value else None
            elif key == "checks":
                task["checks"] = task["checks"] or []  # a repeated line adds: no check is dropped unsaid (#1666)
                if value and not _is_no_check(value):
                    task["checks"].append(value)
            elif key == "accept":
                if value:
                    task["accept"].append(value)
            elif key == "visual":
                if value.lower() in ("none", "n/a", "no"):
                    task["visual"] = {"none": True}
                else:
                    task["visual"] = {"url": value} if value else {}
                    in_visual = True
            elif key in task_descriptors.PLAN_KEYS:
                try:
                    task["descriptor"][key] = task_descriptors.parse_field(key, value)
                except ValueError as exc:
                    plan.errors.append(f"{task['id']} (line {lineno}): {exc}")
            elif key == "route":
                # The planner's executor route: primary, then fallbacks (#300).
                task["route"] = _split_list(value)
            elif key == "route_why":
                task["route_why"] = value
            elif key == "lane":
                # #337: tasks naming one lane converge together.
                task["lane"] = value.strip()
            elif key == "converge":
                # #337: lanes naming one shared boundary get one more review together.
                task["converge"] = _split_list(value)
            elif key == "accept_needs":
                # #422: the lane's acceptance depends on these tasks' results in other lanes.
                task["accept_needs"] = _split_list(value)
            elif key == "integration_risk":
                # #422: the planner marks the composed outcome high risk to integrate.
                task["integration_risk"] = value.strip().lower()
            elif key == "phases":
                if value:
                    task.setdefault("phases", []).append(value)
            elif key == "notes":
                if value:
                    task["notes"].append(value)
            else:
                task["notes"].append(f"{key}: {value}")
            continue
        if section == "requirements":
            if key == "lightweight":
                # #424: kept even when empty, so validation can demand the rationale.
                req["lightweight"], list_key = value, None
                continue
            if key not in REQUIREMENT_KEYS:
                plan.warnings.append(f"Requirements line {lineno} does not reach the executors: `{m.group(1).strip()}:` is no "
                                     "field Office reads")
            list_key = key if not value else None
            if value:
                if key == "checks":
                    if not _is_no_check(value):
                        plan.run_checks.append(value)
                else:
                    req[key] = value
            continue
    plan.requirements = _requirements(req, plan)
    for t in plan.tasks:
        if t["visual"] == {}:
            t["visual"] = None
            plan.warnings.append(f"{t['id']}: empty visual block ignored")
    _validate(plan)
    return plan


def _append(task: dict, key: str, item: str) -> None:
    if key == "checks":
        if task["checks"] is None:
            task["checks"] = []
        task["checks"].append(item)
    elif key in ("accept",):
        task["accept"].append(item)
    elif key == "interfaces":
        task["interfaces"].append(item)
    elif key == "phases":
        task.setdefault("phases", []).append(item)
    else:
        task["notes"].append(item)


def _requirements(req: dict, plan: ParsedPlan) -> dict:
    actions = []
    for entry in req.get("actions", []) if isinstance(req.get("actions"), list) else []:
        action, _, pre = entry.partition("|")
        pre = pre.split(":", 1)[1] if ":" in pre else pre
        actions.append({"action": action.strip(), "preconditions": [p.strip() for p in pre.split(";") if p.strip()]})
    if req.get("run_gear_why") and not req.get("run_gear"):
        plan.warnings.append("requirements `run_gear_why:` without `run_gear:` is ignored")
    checks = req.get("checks") if isinstance(req.get("checks"), list) else []
    plan.run_checks.extend(c for c in checks if not _is_no_check(c))
    return {
        "goal": req.get("goal"),
        "done_criteria": req.get("done") if isinstance(req.get("done"), list) else [],
        "blast_radius": req.get("blast_radius"),
        "irreversible": req.get("irreversible"),
        "size_class": req.get("size_class"),
        "run_gear": ({"gear": (str(req["run_gear"]).split() or [""])[0].upper(),
                      "why": str(req.get("run_gear_why") or "").strip()} if req.get("run_gear") else None),
        "lightweight": ({"rationale": str(req["lightweight"]).strip()} if "lightweight" in req else None),
        "non_goals": (req.get("non_goals") or []),
        "named_actions": actions,
        "end_state": req.get("end_state"),
        "deploy": {k: req[f"deploy_{k}"] for k in ("preview", "prod", "verify") if req.get(f"deploy_{k}")},
    }


def _unsafe_force_push_instruction(instruction: str) -> bool:
    """Reject manual pushes; Office-owned PR sync manages task refs."""
    from office import shell_safety
    return shell_safety.unsafe_manual_push(instruction, prose=True)


def _unsafe_force_push_in_plan(task: dict) -> str | None:
    from office import shell_safety
    for instruction in [*(task.get("notes") or []), *(task.get("accept") or []),
                        *(task.get("interfaces") or [])]:
        if _unsafe_force_push_instruction(instruction):
            return instruction
    # These fields run as shell commands, not prose, so the strict scan applies.
    for command in (task.get("checks") or []):
        if shell_safety.unsafe_manual_push(command):
            return command
    visual = task.get("visual") or {}
    if visual.get("start") and shell_safety.unsafe_manual_push(visual["start"]):
        return visual["start"]
    return None


_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_MAX_DEPLOY_NESTING = 4


def _deploy_substitutions(command: str) -> tuple[str, list[str]] | None:
    """`command` with each `$(...)` and backtick body replaced by `$SUBST`, and those bodies.
    None when a `$(` never closes. Quoting is ignored, so a quoted body is scanned too."""
    from office import shell_safety
    out: list[str] = []
    bodies: list[str] = []
    i = 0
    while i < len(command):
        if command[i] == "\\":
            out.append(command[i:i + 2])
            i += 2
        elif command.startswith("$(", i):
            end = shell_safety._close_paren(command, i + 2)
            if end is None:
                return None
            bodies.append(command[i + 2:end])
            out.append("$SUBST")
            i = end + 1
        elif command[i] == "`" and (end := command.find("`", i + 1)) >= 0:
            bodies.append(command[i + 1:end])
            out.append("$SUBST")
            i = end + 1
        else:
            out.append(command[i])
            i += 1
    return "".join(out), bodies


def _deploy_simple_commands(text: str) -> list[list[str]]:
    """The simple commands of `text` as word lists; redirects and their targets are dropped.
    Raises ValueError on a quote that never closes."""
    lexer = shlex.shlex(text.replace("\n", ";"), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    redirect_target = False
    for token in lexer:
        if set(token) <= set(";&|()"):
            commands.append([])
            redirect_target = False
        elif set(token) <= set("<>&") and set(token) & set("<>"):
            redirect_target = True
        elif redirect_target:
            redirect_target = False
        else:
            commands[-1].append(token)
    return [c for c in commands if c]


def _git_subcommand_index(words: list[str], git: int) -> int | None:
    """Index of the subcommand of the `git` word at `git`, past its global options."""
    from office import shell_safety
    j = git + 1
    while j < len(words) and words[j].startswith("-"):
        j += 2 if words[j] in shell_safety._GLOBAL_WITH_VALUE else 1
    return j if j < len(words) else None


def _deploy_words_problem(words: list[str], depth: int) -> tuple[bool, str] | None:
    """(is_push, construct) when one simple command of a deploy line is not provably free of a git push."""
    from office import shell_safety
    while words and _ASSIGNMENT.match(words[0]):
        words = words[1:]  # NAME=value only sets a variable; a value that runs code was scanned as a substitution
    if not words or words[0] in ("[", "[["):
        return None
    head = PurePosixPath(words[0]).name
    if head in ("alias", "function"):  # it changes what a later command means, so no piece can be judged alone
        return False, f"`{head}`, which can rename a later command"
    if head in _SHELL_NAMES:
        return _deploy_shell_problem(words, depth)
    git = [(i, j) for i, w in enumerate(words) if PurePosixPath(w).name == "git"
           and (j := _git_subcommand_index(words, i)) is not None]
    # `git ls-remote` only reads the remote, and a built-in subcommand cannot be aliased to a push.
    subcommands = {j for _, j in git}
    scanned = [("fetch" if k in subcommands and w == "ls-remote" else w) for k, w in enumerate(words)]
    if not shell_safety.unsafe_manual_push(shlex.join(scanned)):
        return None
    if any(words[j] == "push" for j in subcommands):
        return True, "git push"
    if any(ch in head for ch in "$`*?[]{}~"):
        return False, f"a command name computed at runtime ({words[0]!r})"
    if head in ("eval", "source", "."):
        return False, f"`{head}` of text the guard cannot read"
    if git:
        return False, f"a git subcommand ({words[git[0][1]]!r}) that could be an alias for push"
    return False, f"a construct the guard cannot verify in {shlex.join(words)!r}"


def _deploy_shell_problem(words: list[str], depth: int) -> tuple[bool, str] | None:
    """`sh -c <script>` is scanned as the script. A script file or stdin is opaque."""
    k = 1
    while k < len(words):
        word = words[k]
        if word.startswith("--"):
            k += 1
        elif word[:1] in ("-", "+") and len(word) > 1:
            if word[0] == "-" and "c" in word[1:]:
                if k + 1 >= len(words):
                    return False, f"{words[0]} -c with no script"
                return _deploy_problem(words[k + 1], depth + 1)
            k += 2 if ("o" in word or "O" in word) else 1
        else:
            break
    return False, f"{words[0]} reading a script file or stdin the guard cannot read"


def _deploy_problem(command: str, depth: int = 0) -> tuple[bool, str] | None:
    if depth > _MAX_DEPLOY_NESTING:
        return False, f"shell nesting deeper than {_MAX_DEPLOY_NESTING} levels"
    split = _deploy_substitutions(command)
    if split is None:
        return False, "a `$(` that never closes"
    text, bodies = split
    for body in bodies:
        if problem := _deploy_problem(body, depth + 1):
            return problem
    try:
        commands = _deploy_simple_commands(text)
    except ValueError:
        return False, "a quote that never closes"
    return next(filter(None, (_deploy_words_problem(words, depth) for words in commands)), None)


def deploy_command_problem(label: str, command: str) -> str | None:
    """Why a `deploy_<label>` command is refused, or None. A deploy command is shell the guard
    scans like any other, but a read-only one (a `gh api` GET, `curl`, `git ls-remote`, wrapped in
    `sh -c` and using command substitution) passes: each substitution body and `sh -c` script is
    scanned in turn, and a push anywhere in them still refuses. A refusal names the construct."""
    from office import shell_safety
    if not shell_safety.unsafe_manual_push(command):
        return None
    problem = _deploy_problem(command)
    if problem is None:
        return None
    is_push, construct = problem
    if is_push:
        return _push_refusal(f"deploy_{label}", command)
    return (f"deploy_{label} {command!r} is refused: it uses {construct}, and the push guard cannot verify the "
            "command is read-only; write it without that")


def _unsafe_force_push_requirement(plan: ParsedPlan) -> str | None:
    """The run-level Requirements refusal text, or None."""
    req = plan.requirements
    from office import shell_safety
    entries = [*(req.get("done_criteria") or [])]
    # non_goals is a prohibition, never a command authorization.
    entries += [f"{entry.get('action') or ''} {' '.join(entry.get('preconditions') or [])}"
                for entry in req.get("named_actions") or []]
    unsafe = next((e for e in entries if _unsafe_force_push_instruction(e)), None)
    if unsafe:
        return _push_refusal("line", unsafe)
    unsafe = next((cmd for cmd in plan.run_checks if shell_safety.unsafe_manual_push(cmd)), None)
    if unsafe:
        return _push_refusal("line", unsafe)
    deploy = req.get("deploy") or {}
    return next((p for label, cmd in deploy.items() if isinstance(cmd, str)
                 and (p := deploy_command_problem(label, cmd))), None)


def _push_refusal(where: str, text: str) -> str:
    return (f"unsafe manual git push with unverified remote ownership in {where} {text!r}: it runs git push "
            "or a command the guard cannot verify; use the Office-owned task PR workflow")


def _validate(plan: ParsedPlan) -> None:
    ids = [t["id"] for t in plan.tasks]
    if not plan.tasks:
        plan.errors.append("no tasks: add `### T1: <title>` blocks under `## Tasks`")
    dup = {i for i in ids if ids.count(i) > 1}
    for d in sorted(dup):
        plan.errors.append(f"{d}: duplicate task id")
    known = set(ids)
    unsafe_requirement = _unsafe_force_push_requirement(plan)
    if unsafe_requirement:
        plan.errors.append(f"run-level Requirements: {unsafe_requirement}")
    # A warning only: an accepted plan's run-level checks are not at hand here, and an old one must not stop an amendment.
    plan.warnings += [f"run-level Requirements: {found[0]}" for c in plan.run_checks if (found := _joined_commands(c))]
    for t in plan.tasks:
        for command in t["checks"] or []:
            if found := _joined_commands(command):
                err = f"{t['id']} (line {t['line']}): {found[0]}"
                (plan.errors if found[1] else plan.warnings).append(err)
                plan.check_problems.append((t["id"], command, err))
        if not t["scope"] and not t.get("scope_none"):
            plan.errors.append(f"{t['id']} (line {t['line']}): missing `scope:` (paths this task may write)")
        for entry in t["scope"]:
            problem = _entry_problem(entry)
            if problem:
                # Each entry is matched as one path or glob: a note after it never matches (#416).
                line = (t.get("entry_lines") or {}).get(entry, t["line"])  # the scope:/shared: line itself
                err = f"{t['id']} (line {line}): {ENTRY_ERROR} {entry!r} {problem}"
                plan.errors.append(err)
                plan.entry_problems.append((t["id"], entry, err))
        forbidden_push = _unsafe_force_push_in_plan(t)
        if forbidden_push:
            plan.errors.append(f"{t['id']}: unsafe manual git push with unverified remote ownership in line "
                               f"{forbidden_push!r}: it runs git push or a command the guard cannot verify; "
                               "remove it and use the Office-owned task PR workflow")
        if not t["accept"]:
            plan.errors.append(f"{t['id']} (line {t['line']}): missing `accept:` criteria")
        if t["checks"] is None:
            plan.errors.append(f"{t['id']} (line {t['line']}): missing `checks:` (a command, or `none` for no deterministic check)")
        for dep in t["depends"]:
            if dep not in known:
                plan.errors.append(f"{t['id']}: depends on unknown task {dep}")
            if dep == t["id"]:
                plan.errors.append(f"{t['id']}: depends on itself")
        for need in t.get("accept_needs") or []:
            if need not in known or need == t["id"]:
                plan.errors.append(f"{t['id']}: accept_needs names unknown or own task {need}")
        if t.get("integration_risk") not in (None, "", "high", "normal"):
            plan.errors.append(f"{t['id']}: integration_risk must be high or normal")
        if t["visual"] is not None and not t["visual"].get("none") and not t["visual"].get("url"):
            plan.errors.append(f"{t['id']}: visual block needs `url:`")
    for t in plan.tasks:
        d = t["descriptor"]
        if d.get("task_size") and not d.get("task_size_rationale"):
            plan.warnings.append(f"{t['id']}: `task_size:` has no `task_size_rationale:`; Office records a generic one")
        elif d.get("task_size_rationale") and not d.get("task_size"):
            plan.warnings.append(f"{t['id']}: `task_size_rationale:` without `task_size:` is replaced by the inferred one")
    if _has_cycle({t["id"]: t["depends"] for t in plan.tasks}):
        plan.errors.append("task dependencies contain a cycle")
    r = plan.requirements
    if r.get("blast_radius") and r["blast_radius"] not in BLAST:
        plan.errors.append(f"requirements blast_radius must be one of {', '.join(BLAST)}")
    if r.get("size_class") and r["size_class"] not in SIZES:
        plan.errors.append(f"requirements size_class must be one of {', '.join(SIZES)}")
    if r.get("run_gear"):
        if r["run_gear"]["gear"] not in SIZES:
            plan.errors.append(f"requirements run_gear must be one of {', '.join(SIZES)}")
        if not 12 <= len(r["run_gear"]["why"]) <= 500 or task_descriptors.unsafe_text(r["run_gear"]["why"]):
            plan.errors.append("requirements `run_gear:` needs a `run_gear_why:` line with concrete reasons "
                               "(12-500 characters, no control characters)")
    if r.get("irreversible") and str(r["irreversible"]).lower() not in ("yes", "no", "true", "false"):
        plan.errors.append("requirements irreversible must be yes or no")
    if r.get("lightweight") is not None and not r["lightweight"]["rationale"]:
        plan.errors.append("requirements `lightweight:` needs a one-line rationale (why this work is trivial and low risk)")
    end = r.get("end_state")
    if end and end not in END_STATES:
        plan.errors.append(f"requirements end_state must be one of {', '.join(END_STATES)}")
    for a, b, entry in _unordered_shared_trees(plan.tasks):
        err = (f"{a} and {b} may run in parallel but share the directory {entry.lstrip(SHARED)!r}; a shared directory "
               f"is allowed only for tasks ordered by `depends` (add `depends: {a}` to {b}, or share files)")
        plan.errors.append(err)
        plan.pair_problems.append((a, b, entry, err))
    for a, b in _parallel_overlaps(plan.tasks):
        plan.warnings.append(f"{a} and {b} may run in parallel but their scopes overlap; leases will serialize them")
    for t in plan.tasks:
        t.pop("entry_lines", None)  # only for messages; stored tasks keep their shape


_PLACEHOLDER_SENTINELS = {"manual", "none", "n/a", "na", "skip", "skipped", "no deploy", "not applicable",
                          "tbd", "tba", "todo", "pending", "later", "deferred", "nothing", "no", "-", "--"}
# A deploy value that opens with one of these words is prose, never a program name.
_PLACEHOLDER_LEADS = {"manual", "manually", "handoff", "hand", "human", "operator", "tbd", "tba", "todo", "n/a", "na",
                      "none", "skip", "skipped", "pending", "deferred", "not", "no", "nothing", "n.a", "later"}
_PROSE_KEYWORD = re.compile(r"\b(manual(ly)?|hand[- ]?off|hand[- ]?over|by hand|human|operator|tbd|todo|n/a|"
                            r"not applicable|no deploy|ops|runbook|release manager|admin|someone|somebody|"
                            r"approval|after merge|slack|ticket)\b", re.I)
# Real program names whose first word is never ordinary English.
_KNOWN_COMMANDS = frozenset("""
npm pnpm yarn npx bun bunx uv uvx python python3 pip pip3 pipx poetry hatch tox nox pytest conda twine maturin
ruby rake gem rails thor bundler cargo rustup docker podman nerdctl compose docker-compose podman-compose
kubectl helm kustomize skaffold minikube k3d k3s oc argocd argo flux istioctl linkerd tkn
terraform tofu terragrunt packer vagrant ansible ansible-playbook chef knife puppet salt pulumi cdk cdktf nomad vault
git gh glab hub svn hg vercel flyctl heroku aws aws-vault gcloud gsutil bq az azd swa func firebase supabase prisma
alembic sh bash zsh dash fish node deno office mvn mvnw gradle gradlew ant sbt lein dotnet php composer artisan
wp drush serverless sls wrangler netlify surge amplify expo eas fastlane railway doctl kamal pm2 forever
systemctl supervisorctl nginx apachectl caddy ssh scp sftp lftp rsync rclone s3cmd curl wget http httpie openssl
tar zip unzip cp mv rm mkdir touch chmod chown ln cat tee sed awk grep jq yq xargs parallel nohup nice timeout
sudo doas env tmux screen turbo nx lerna rush bazel cmake ninja capistrano fab invoke pyinfra gunicorn
echo cd printf pwd export unset trap alias umask ulimit sleep true false
""".split()) | {"[", "[[", ".", ":"}
# Real programs (or builtins) that are also ordinary English words: prose can open with them
# ("make sure ops deploys it", "just deploy manually"), so they need an argument shaped like a command.
_AMBIGUOUS_COMMANDS = frozenset("""
make just go task time test render fly cap bundle sam nix mage set wait read type kill command exit return
source exec eval
""".split())
# Commands that run their (first non-flag) argument as another command.
_WRAPPER_COMMANDS = frozenset("sudo doas env nohup nice timeout xargs time exec command".split())
_STOPWORDS = frozenset("""
a an the it this that these those sure sense way note ops later now then soon first next once when while
if after before until and or but so to for of on in at by with without up out off over again also just only
""".split())
_SCRIPT_EXT = (".sh", ".bash", ".zsh", ".py", ".rb", ".js", ".mjs", ".cjs", ".ts", ".pl", ".ps1", ".bat", ".cmd",
               ".php", ".exe", ".go", ".mk", ".yml", ".yaml", ".json", ".toml", ".env")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FLAG = re.compile(r"^--?[A-Za-z0-9]")
_SLASH_PROSE = {"and/or", "n/a", "yes/no", "either/or", "he/she", "his/her", "w/o", "w/", "b/c", "i/o", "ci/cd"}
_PATH = re.compile(r"^(?:\.{0,2}/|~/?)\S*$|^[\w.@+~-]+(?:/[\w.@+~${}-]*)+$")
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_.+-]*$")


def _is_path(token: str) -> bool:
    if token.lower() in _SLASH_PROSE or token.endswith((":", ",", ")", ";")):
        return False
    if token.lower().endswith(_SCRIPT_EXT) and re.fullmatch(r"[\w.@+~/${}-]+", token):
        return True
    return bool(_PATH.match(token)) and token not in ("/", "~")


def _evidence(rest: list[str], quotes: bool = False) -> bool:
    """Strong, punctuation-independent signs that the remaining words are arguments to a program."""
    for tok in rest:
        if (_FLAG.match(tok) or _ENV_ASSIGN.match(tok) or _is_path(tok) or tok in ("&&", "||", "|", ">", ">>", "<")
                or tok.startswith(("$", "`")) or (quotes and tok[:1] in ("'", '"'))):
            return True
    return False


def _command_shaped(words: list[str]) -> bool:
    """True only when the first word can be a program the shell would run (#662)."""
    first = words[0]
    while first[:1] in ("(", "{", "!") and len(first) > 1:
        first = first[1:]  # `(cd app && make)`, `{make; }`
    if first in ("(", "{", "!"):
        return len(words) > 1 and _command_shaped(words[1:])
    words = [first, *words[1:]]
    low = first.lower()
    rest = words[1:]
    if low in _PLACEHOLDER_LEADS or low.rstrip(":,.;!-") in _PLACEHOLDER_LEADS:
        return False
    if _ENV_ASSIGN.match(first):
        return True
    if re.match(r"^\$(?:\(|\{|[A-Za-z_])", first):
        return True
    if _is_path(first):
        return True
    if first in _AMBIGUOUS_COMMANDS:
        if first in _WRAPPER_COMMANDS:
            inner = [t for t in rest if not (_FLAG.match(t) or _ENV_ASSIGN.match(t) or re.fullmatch(r"\d+[smhd]?", t))]
            return not inner or (inner[0].lower() not in _STOPWORDS and _command_shaped(inner))
        if not rest:
            return first not in ("wait", "read", "type")
        if _evidence(rest, quotes=first in ("source", "eval", "test", "set", "exec")):
            return True
        if first in ("test", "set", "wait", "read", "type", "kill", "command", "return", "exit", "source", "eval", "exec"):
            return False  # builtins without a flag/path/quoted argument read as sentences
        if rest[0].lower() in _STOPWORDS or not re.fullmatch(r"[\w.:@-]+", rest[0]):
            return False
        return len(rest) == 1 or not _PROSE_KEYWORD.search(" ".join(rest))
    if first == "cd":  # `cd app && make` yes; `cd to the server and deploy` no
        return len(rest) <= 1 or rest[1] in ("&&", "||", ";") or rest[0].endswith(";")
    if first in ("export", "unset", "alias", "trap"):
        return not rest or _evidence(rest)
    if first in _KNOWN_COMMANDS:
        return True
    # An unfamiliar executable name counts only when it is plainly a tool: lowercase, no sentence
    # punctuation, and followed by a flag, a path (hyphenated or digit names only), or nothing
    # (hyphenated, underscored or digit names only).
    if _TOOL_NAME.match(first) and not _PROSE_KEYWORD.search(first) and first not in _STOPWORDS:
        decorated = "-" in first or "_" in first or any(c.isdigit() for c in first)
        if rest and (_FLAG.match(rest[0]) or (decorated and _is_path(rest[0]))):
            return True
        if not rest and decorated:
            return True
    return False


def manual_deploy_placeholder(command: object) -> bool:
    """True when a deploy value is a manual handoff or other prose, never a shell command (#662).

    deploy commands run with shell=True, so the value is classified structurally and
    fails closed: it is a command only when its first word is command-shaped (a path,
    an env assignment, a known program or builtin, or a plainly tool-named word followed
    by a flag or path). Parentheses, quotes, colons and the like are never evidence of a
    command, so no punctuation can turn prose into one. A real command that merely
    contains the word manual or handoff (`make manual`, `./scripts/manual-deploy.sh`)
    stays valid."""
    if not isinstance(command, str):
        return False
    text = command.strip()
    if not text:
        return False
    low = re.sub(r"\s+", " ", text.lower()).rstrip(".!")
    if low in _PLACEHOLDER_SENTINELS:
        return True
    return not _command_shaped(text.split())


def end_state_problems(end: str | None, deploy: dict, repo=None) -> tuple[list[str], list[str]]:
    """(errors, warnings) for an end state and its deploy commands, checked on
    the merged requirements (start flags plus the plan). `repo` (default: the
    repository of the working directory) is where a command's paths are looked up."""
    errors, warnings = [], []
    if end == "preview" and not deploy.get("preview"):
        errors.append("end_state preview needs `deploy_preview: <command>`")
    if end == "e2e" and not deploy.get("prod"):
        errors.append("end_state e2e needs `deploy_prod: <command>`")
    if end in ("preview", "e2e") and not deploy.get("verify"):
        warnings.append("no `deploy_verify:` command; the deploy is recorded without verification")
    # A plan may name its manual handoff as deploy_prod: or deploy_verify:.
    # Reject that plan before approval; landing must never execute the prose.
    fields = ("preview", "verify") if end == "preview" else ("prod", "verify") if end == "e2e" else ()
    for key in fields:
        if manual_deploy_placeholder(deploy.get(key)):
            errors.append(f"end_state {end}: deploy_{key} is a manual handoff, not an executable command; "
                          "use a real deploy command or choose a non-deploy end state and hand off")
    from pathlib import Path
    from office import land, paths
    if repo is None and (ident := paths.repo_identity()):
        repo = ident[0]
    if repo is not None and deploy:
        repo = Path(repo)
        warnings.extend(land.deploy_path_warnings(repo, {f"deploy_{k}": v for k, v in deploy.items()},
                                                  land.env_files(land.config_for(repo))))
    return errors, warnings


def _has_cycle(graph: dict[str, list[str]]) -> bool:
    state: dict[str, int] = {}

    def visit(n: str) -> bool:
        if state.get(n) == 1:
            return True
        if state.get(n) == 2:
            return False
        state[n] = 1
        for m in graph.get(n, []):
            if m in graph and visit(m):
                return True
        state[n] = 2
        return False

    return any(visit(n) for n in graph)


def ancestors(graph: dict[str, list[str]], node: str) -> set[str]:
    seen, stack = set(), list(graph.get(node, []))
    while stack:
        n = stack.pop()
        if n not in seen:
            seen.add(n)
            stack.extend(graph.get(n, []))
    return seen


def dependants(graph: dict[str, list[str]], node: str) -> set[str]:
    out = set()
    changed = True
    while changed:
        changed = False
        for n, deps in graph.items():
            if n not in out and (node in deps or out.intersection(deps)):
                out.add(n)
                changed = True
    return out


def is_shared(pattern: str) -> bool:
    return pattern.startswith(SHARED)


ENTRY_ERROR = "scope/shared entry"
# Whitespace, backticks and a colon mean prose rode along with the path
# (`x.csv (append-only: ...)`). Parentheses and brackets alone are path
# characters (Next.js route groups `(app)`, dynamic segments `[slug]`).
_NOT_PATH = re.compile(r"[\s`:]")


def _entry_problem(entry: str) -> str | None:
    """Why a scope or shared entry is not one path or glob, or None."""
    bare = entry.lstrip(SHARED)
    if "[[]" in bare or "[]]" in bare or "\\[" in bare:  # matched as written, so an escape never matches (#1752)
        return ("escapes a bracket, but brackets here are plain path characters; write the path as it is on disk "
                "(`src/app/[id]/page.tsx`)")
    if not bare or _NOT_PATH.search(bare) or bare.count("(") != bare.count(")") or bare.count("[") != bare.count("]") \
            or re.search(r"[^/\[()][(\[]", bare):
        # Brackets are path characters when they open a segment or follow another bracket
        # (`(group)/`, `[slug]/`, `[[...slug]]`, `(..)(..)photo`); `x.csv(A3)` is a note.
        return ("is not a path or glob; list bare paths or globs (no notes) and put limits "
                "(e.g. 'only the importer entry') in `accept:`")
    return None


# Suffixless names that are conventionally files wherever they sit.
_BUILD_FILES = {"makefile", "gnumakefile", "dockerfile", "containerfile", "procfile", "jenkinsfile", "gemfile",
                "rakefile", "brewfile", "vagrantfile", "justfile", "podfile", "fastfile", "appfile", "caddyfile",
                "pipfile", "snakefile", "earthfile", "tiltfile", "taskfile"}
# Root-level suffixless names that are conventionally files, any case (README, Readme, LICENSE, ...).
_ROOT_DOC_FILES = {"readme", "license", "licence", "copying", "authors", "changelog", "notice", "codeowners",
                   "owners", "contributors", "version", "history"}
# Suffixless names that are files at any depth (`docs/CODEOWNERS`, `.github/CODEOWNERS`).
_ANYWHERE_FILES = {"codeowners"}
# Extensionless dot-names that are files; any other extensionless dot-name (`.vercel`, `.terraform`,
# `src/.generated`) is a directory, the safe side. Names ending in `rc` or `ignore` are files too.
_DOT_FILES = {".gitignore", ".gitattributes", ".gitmodules", ".gitkeep", ".keep", ".npmignore", ".npmrc", ".yarnrc",
              ".nvmrc", ".node-version", ".python-version", ".ruby-version", ".tool-versions", ".editorconfig",
              ".prettierrc", ".prettierignore", ".eslintrc", ".eslintignore", ".eslintcache", ".stylelintrc", ".babelrc",
              ".browserslistrc", ".dockerignore", ".env", ".envrc", ".mailmap", ".htaccess", ".markdownlint",
              ".mocharc", ".swcrc", ".vercelignore", ".coveragerc", ".flake8", ".pylintrc", ".nojekyll", ".bashrc",
              ".zshrc", ".profile", ".clang-format", ".clang-tidy", ".gcloudignore", ".slugignore", ".helmignore",
              ".yamllint", ".hadolint", ".shellcheckrc", ".pre-commit-config", ".lintstagedrc", ".huskyrc",
              ".commitlintrc", ".releaserc", ".czrc", ".npmrc", ".pnpmfile", ".watchmanconfig", ".flowconfig",
              ".buckconfig", ".bazelrc", ".bazelversion", ".terraform-version", ".sdkmanrc", ".jshintrc", ".jscsrc"}


def entry_is_dir(bare: str) -> bool:
    """Whether a scope or shared entry (without `+`) names a directory. Without the
    filesystem this is a naming rule: a trailing `/` or `**`, a `*.d` name, an extensionless
    dot-name that is not a known dotfile (`.github`, `.vercel`), and any suffixless name except known
    build files (`Makefile`, `src/Makefile`), `CODEOWNERS`, and root-level docs in any case
    (`README`, `Readme`, `LICENSE`). Known dotfiles (`.npmignore`, `.flake8`), `*.json`
    globs and suffixed names are files. `docs/README` is a directory."""
    if bare.endswith("/") or "**" in bare:
        return True
    last = bare.rsplit("/", 1)[-1]
    low = last.lower()
    if last.endswith(".d"):
        return True
    if last.startswith("."):
        if "." in last[1:]:
            return False  # .env.local, .eslintrc.json
        return not (low in _DOT_FILES or low.endswith("rc") or low.endswith("ignore"))
    if "." in last:
        return False
    if low in _BUILD_FILES or low in _ANYWHERE_FILES:
        return False
    return not ("/" not in bare and low in _ROOT_DOC_FILES)


def shared_tree(entry: str) -> bool:
    """A `shared:` entry naming a directory rather than registry files: a trailing `/`, a
    `**`, or a last segment with no file suffix (`src/reg`, `src/*`). A file glob such as
    `locales/*.json` names append-only files and stays parallel-safe."""
    return is_shared(entry) and entry_is_dir(entry.lstrip(SHARED))


def _unordered_shared_trees(tasks: list[dict]):
    """(a, b, entry) for each pair of tasks that could run at once while one shares a
    directory the other also lists or overlaps. A shared file is append-only and may be
    edited in parallel; a shared directory may be shared only by tasks a `depends` path
    orders, so its editors never run together."""
    graph = {t["id"]: t["depends"] for t in tasks}
    for i, a in enumerate(tasks):
        for b in tasks[i + 1:]:
            if a["id"] in ancestors(graph, b["id"]) or b["id"] in ancestors(graph, a["id"]):
                continue
            seen = set()
            for x, y in ((a, b), (b, a)):
                for e in x["scope"]:
                    if e not in seen and shared_tree(e) and scopes_overlap([e], y["scope"]):
                        seen.add(e)
                        yield a["id"], b["id"], e


def grandfather_entries(parsed: "ParsedPlan", prev_tasks: list[dict] | None) -> None:
    """A revision of an accepted plan keeps an entry or check the earlier version
    already had: its error becomes a warning, so a run accepted before that
    validation can still be amended. New or changed ones stay errors."""
    prev = {t["id"]: set(t.get("scope") or []) for t in prev_tasks or []}
    old = {err for tid, entry, err in parsed.entry_problems if entry in prev.get(tid, ())}
    checks = {t["id"]: t.get("checks") or [] for t in prev_tasks or []}
    old |= {err for tid, command, err in parsed.check_problems if command in checks.get(tid, ())}
    try:
        before = {(frozenset((a, b)), e) for a, b, e in _unordered_shared_trees(
            [{"id": t["id"], "depends": t.get("depends") or [], "scope": t.get("scope") or []} for t in prev_tasks or []])}
    except (KeyError, TypeError):
        before = set()
    old |= {err for a, b, e, err in parsed.pair_problems if (frozenset((a, b)), e) in before}
    for err in [e for e in parsed.errors if e in old]:
        parsed.warnings.append(err + " (kept: the accepted plan already had it)")
    parsed.errors[:] = [e for e in parsed.errors if e not in old]


def literal_prefix(pattern: str) -> str:
    m = re.search(r"[*?]", pattern)  # brackets are path characters in scope entries
    return pattern[: m.start()] if m else pattern


def _incompatible_glob_suffixes(a: str, b: str) -> bool:
    """Conservatively prove two file globs cannot name the same path (#540).

    Only reject overlap when *both* globs have nonempty fixed trailing text
    after the last wildcard. A shared filename must end with both suffixes;
    incompatible suffixes make that impossible. Unknown patterns still overlap.
    """
    if not any(c in a for c in "*?") or not any(c in b for c in "*?"):
        return False
    end_a = max(a.rfind("*"), a.rfind("?"))
    end_b = max(b.rfind("*"), b.rfind("?"))
    suffix_a, suffix_b = a[end_a + 1:], b[end_b + 1:]
    return bool(suffix_a and suffix_b and
                not (suffix_a.endswith(suffix_b) or suffix_b.endswith(suffix_a)))


def scopes_overlap(a: list[str], b: list[str]) -> bool:
    for pa in a:
        for pb in b:
            if is_shared(pa) and is_shared(pb) and not (shared_tree(pa) or shared_tree(pb)):
                continue  # both append to a shared registry file; compose resolves it
            if _incompatible_glob_suffixes(pa.lstrip(SHARED), pb.lstrip(SHARED)):
                continue
            la, lb = literal_prefix(pa.lstrip(SHARED)), literal_prefix(pb.lstrip(SHARED))
            if la.startswith(lb) or lb.startswith(la):
                return True
    return False


def _parallel_overlaps(tasks: list[dict]):
    graph = {t["id"]: t["depends"] for t in tasks}
    for i, a in enumerate(tasks):
        for b in tasks[i + 1:]:
            ordered = a["id"] in ancestors(graph, b["id"]) or b["id"] in ancestors(graph, a["id"])
            if not ordered and scopes_overlap(a["scope"], b["scope"]):
                yield a["id"], b["id"]


def path_in_scope(path: str, scope: list[str]) -> bool:
    import fnmatch
    for raw in scope:
        pattern = raw.lstrip(SHARED)
        if pattern.endswith("/**"):
            if path == pattern[:-3] or path.startswith(pattern[:-2]):
                return True
        # Brackets are path characters (`[slug]`), never a glob class.
        literal = re.sub(r"[\[\]]", lambda m: "[[]" if m.group() == "[" else "[]]", pattern)
        if fnmatch.fnmatchcase(path, literal) or path == pattern:
            return True
        # A directory entry (`src/auth/`, `src/auth`, `src/app/[slug]/`) owns everything under it,
        # compared literally so brackets are path characters, not a glob class (#334). A shared
        # directory is valid only for tasks ordered by `depends` (plan validation), and it
        # counts in the overlap check, so its tasks never hold leases together.
        if pattern and not re.search(r"[*?]", pattern) and (not is_shared(raw) or shared_tree(raw)) \
                and path.startswith(pattern.rstrip("/") + "/"):
            return True
    return False


# ------------------------------------------------------------------ structured task edits

EDIT_LIST_KEYS = ("accept", "checks")
EDIT_SET_KEYS = ("depends", "scope", "interfaces")


def _norm(s: str) -> str:
    return " ".join(str(s).split()).lower()


def _drop_match(items: list[str], text: str, key: str, tid: str) -> str:
    """The one entry of `items` that `text` names: exact (whitespace/case-insensitive), else the only one containing it."""
    exact = [i for i in items if _norm(i) == _norm(text)]
    hits = exact or [i for i in items if _norm(text) and _norm(text) in _norm(i)]
    if len(hits) != 1:
        raise ValueError(f"{text!r} names {len(hits)} of {tid}'s {key} entries (current: "
                         + ("; ".join(i[:60] for i in items) or "none") + ")")
    return hits[0]


def edit_task(text: str, task_id: str, *, add_accept=(), drop_accept=(), add_checks=(), drop_checks=(),
              set_fields: dict | None = None) -> str:
    """PLAN.md `text` with structured edits applied to one task's block: entries added to or dropped from
    its `accept:` / `checks:` lists, and `depends`/`scope`/`interfaces` replaced. The edited key is
    rewritten in the canonical form; every other line is kept. Raises ValueError when the edit names
    a task or entry the plan does not have."""
    parsed = next((t for t in parse(text).tasks if t["id"] == task_id), None)
    if parsed is None:
        raise ValueError(f"the plan has no task {task_id}")
    lines = text.split("\n")
    start = next(i for i, ln in enumerate(lines) if (m := TASK_HEADING.match(ln)) and m.group(1) == task_id)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("#") and re.match(r"#{2,3}\s", lines[i])),
               len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1  # keep the blank separator after the block
    edits: dict[str, list[str]] = {}
    for key, add, drop in (("accept", add_accept, drop_accept), ("checks", add_checks, drop_checks)):
        if not (add or drop):
            continue
        items = list(parsed[key] or [])
        for d in drop:
            items.remove(_drop_match(items, d, key, task_id))
        items += [a.strip() for a in add if a.strip() and a.strip() not in items]
        edits[key] = (["accept:", *[f"- {i}" for i in items]] if key == "accept" else
                      (["checks:", *[f"- {i}" for i in items]] if items else ["checks: none"]))
    for key, value in (set_fields or {}).items():
        if key not in EDIT_SET_KEYS:
            raise ValueError(f"cannot set {key!r}; settable keys are {', '.join(EDIT_SET_KEYS)}")
        if not value.strip():
            raise ValueError(f"--set {key} needs a value; write `none` to clear it")
        edits[key] = [f"{key}: {value.strip()}"]
    block = lines[start + 1:end]
    for key, new in edits.items():
        out, i, placed = [], 0, False
        while i < len(block):
            if re.match(rf"{key}\s*:", block[i], re.I):
                i += 1
                while i < len(block) and block[i].strip().startswith(("- ", "* ")):
                    i += 1
                if not placed:
                    out += new
                    placed = True
                continue
            out.append(block[i])
            i += 1
        block = out if placed else out + new
    return "\n".join(lines[:start + 1] + block + lines[end:])
