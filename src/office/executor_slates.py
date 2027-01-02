"""Issue #809: version-pinned size floors and advisory ideal executor routes.

This is not a registry. Preferred routes remain subject to catalog, trust,
capability, quota, discovery, and exact invocation qualification gates.
"""
from __future__ import annotations

import hashlib
import math
import subprocess
from functools import lru_cache
from pathlib import Path
from string import Formatter

import yaml

from office import model_lineages, paths, planfile, shipped_catalog

SIZES = ("XS", "S", "M", "L", "XL")
FRONTEND_SIZES = ("M", "L")
RUNG_FIELDS = ("executor_preferred", "worker_preferred", "executor_frontend")
EFFORTS = frozenset(("none", "low", "medium", "high", "xhigh", "max"))


class ExecutorPolicyError(ValueError):
    """Invalid or unresolved executor policy; routing must fail closed."""


class _UniqueSafeLoader(yaml.SafeLoader):
    pass


def _unique_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                f"unhashable key {key!r}", key_node.start_mark) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                f"duplicate key {key!r}", key_node.start_mark)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def _catalog_tuple(catalog: dict, model_id: str, effort: str, harness: str | None,
                   source: Path, scope: str) -> tuple[list[str], list[str]]:
    known = [row for row in catalog.get("models", []) if row.get("model_id") == model_id and
             row.get("effort") == effort and
             (harness is None or row.get("invocation_harness") == harness)]
    key = (model_id, effort, harness)
    if not known:
        raise ExecutorPolicyError(f"{source}: {scope} references nonexistent catalog tuple {key}")
    resolved = [shipped_catalog.key(row) for row in known]
    dispatchable = [shipped_catalog.key(row) for row in known if row.get("dispatchable") is not False]
    return resolved, dispatchable


def _expand_lineages(data: dict, catalog: dict, root: Path | None, source: Path) -> set[str]:
    """Replace each lineage `model_id` with concrete generations, in place; returns the generations restrictions bind.

    A preference takes the newest generation its harness serves. A restriction binds every generation, so
    registering a successor never frees its predecessor.
    """
    manifest = None

    def generations_manifest() -> dict:
        nonlocal manifest
        if manifest is None:
            manifest = model_lineages.load(Path(root) / "catalog/lineages.yaml" if root is not None else None)
        return manifest

    for field in ("executor_preferred", "worker_preferred", "planner_preferred", "executor_frontend"):
        for size, entries in (data.get(field) or {}).items() if isinstance(data.get(field), dict) else ():
            for item in entries if isinstance(entries, list) else ():
                if not isinstance(item, dict) or not model_lineages.is_lineage_ref(item.get("model_id")):
                    continue
                model = model_lineages.newest_served(
                    item["model_id"], item.get("harness"), catalog.get("models", []), generations_manifest(),
                    effort=item.get("effort"))
                if model is None:
                    raise ExecutorPolicyError(f"{source}: {field}.{size}: no released generation of "
                                              f"{item['model_id']} is served by {item.get('harness') or 'any harness'}")
                item["model_id"] = model
    registered: set[str] = set()
    for field in ("model_restrictions", "worker_model_restrictions"):
        if not isinstance(data.get(field), list):
            continue
        bound = []
        for r in data[field]:
            if isinstance(r, dict) and model_lineages.is_lineage_ref(r.get("model_id")):
                models = model_lineages.generations(r["model_id"], generations_manifest())
                registered.update(models)
                bound.extend({**r, "model_id": model} for model in models)
            else:
                bound.append(r)
        data[field] = bound
    return registered


def load_policy(root: Path | None = None) -> dict:
    """Load and resolve policy against shipped catalog facts in the same snapshot."""
    source = (Path(root) if root is not None else paths.resources_root()) / "catalog/executor-policy.yaml"
    try:
        raw = source.read_bytes()
        data = yaml.load(raw, Loader=_UniqueSafeLoader)
        catalog = shipped_catalog.load(root)
    except (OSError, yaml.YAMLError, shipped_catalog.CatalogError) as exc:
        raise ExecutorPolicyError(f"{source}: cannot load executor policy/catalog: {exc}") from exc
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ExecutorPolicyError(f"{source}: unsupported executor-policy schema")
    for name in ("policy_version", "benchmark_index"):
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise ExecutorPolicyError(f"{source}: {name} must be a nonempty string")
    try:
        registered = _expand_lineages(data, catalog, root, source)
    except (OSError, yaml.YAMLError, model_lineages.LineageError) as exc:
        raise ExecutorPolicyError(f"{source}: cannot expand lineage references: {exc}") from exc
    floors = data.get("floors")
    if not isinstance(floors, dict) or set(floors) != set(SIZES) or any(
            type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in floors.values()):
        raise ExecutorPolicyError(f"{source}: floors must specify finite nonnegative values for XS-XL")
    preference_fields = [("executor_preferred", SIZES), ("planner_preferred", ("M", "L", "XL"))]
    if "worker_preferred" in data:
        preference_fields.append(("worker_preferred", SIZES))
    if "executor_frontend" in data:
        preference_fields.append(("executor_frontend", FRONTEND_SIZES))
    for field, sizes in preference_fields:
        slates = data.get(field)
        if not isinstance(slates, dict) or set(slates) != set(sizes):
            raise ExecutorPolicyError(f"{source}: {field} must provide exactly {', '.join(sizes)}")
        for size, entries in slates.items():
            if not isinstance(entries, list) or not entries:
                raise ExecutorPolicyError(f"{source}: {field}.{size} must be nonempty")
            if field in RUNG_FIELDS and any(isinstance(row, dict) and "rung" in row for row in entries) \
                    and not all(isinstance(row, dict) and "rung" in row for row in entries):
                raise ExecutorPolicyError(f"{source}: {field}.{size} mixes rungs and flat entries")
            seen = set()
            last_rung = 0
            for item in entries:
                if (not isinstance(item, dict) or not {"model_id", "effort"} <= set(item) or
                        set(item) - {"model_id", "effort", "harness", "conditional", "rung", "lead", "frontend_only"} or
                        any(k in item and (item[k] is not True or field != "executor_frontend")
                            for k in ("lead", "frontend_only")) or
                        not isinstance(item.get("model_id"), str) or not item["model_id"].strip() or
                        not isinstance(item.get("effort"), str) or item["effort"] not in EFFORTS or
                        ("conditional" in item and not isinstance(item["conditional"], bool)) or
                        (item.get("harness") is not None and (not isinstance(item["harness"], str) or
                                                              not item["harness"].strip()))):
                    raise ExecutorPolicyError(f"{source}: invalid {field}.{size} route")
                if "rung" in item:
                    rung = item["rung"]
                    if field not in RUNG_FIELDS or type(rung) is not int or rung < 1 or (
                            (last_rung and rung not in (last_rung, last_rung + 1)) or
                            (not last_rung and rung != 1)):
                        raise ExecutorPolicyError(f"{source}: invalid {field}.{size} preference rung")
                    last_rung = rung
                elif field in RUNG_FIELDS and last_rung:
                    raise ExecutorPolicyError(f"{source}: {field}.{size} mixes rungs and flat entries")
                key = (item["model_id"], item["effort"], item.get("harness"))
                if key in seen:
                    raise ExecutorPolicyError(f"{source}: duplicate {field}.{size} route {key}")
                seen.add(key)
                try:
                    item["_resolved_routes"], item["_dispatchable_routes"] = _catalog_tuple(
                        catalog, item["model_id"], item["effort"], item.get("harness"), source, f"{field}.{size}")
                except ExecutorPolicyError:
                    if item.get("conditional") is not True:
                        raise
                    item["_resolved_routes"], item["_dispatchable_routes"] = [], []
    restriction_fields = ["model_restrictions"]
    if "worker_model_restrictions" in data:
        restriction_fields.append("worker_model_restrictions")
    for field in restriction_fields:
        restrictions = data.get(field)
        if not isinstance(restrictions, list):
            raise ExecutorPolicyError(f"{source}: {field} must be a list")
        catalog_models = {row.get("model_id") for row in catalog.get("models", [])} | registered
        for r in restrictions:
            if (not isinstance(r, dict) or not isinstance(r.get("model_id"), str) or
                    not isinstance(r.get("reason"), str) or
                    (("allowed_sizes" in r) == ("allowed_harnesses" in r))):
                raise ExecutorPolicyError(f"{source}: invalid model restriction")
            if r["model_id"] not in catalog_models:
                raise ExecutorPolicyError(f"{source}: model restriction references unknown catalog model {r['model_id']!r}")
            try:
                fields = {field for _, field, _, _ in Formatter().parse(r["reason"]) if field is not None}
                if not fields <= {"size"}:
                    raise ValueError("unsupported format field")
                r["reason"].format(size="XS")
            except (IndexError, KeyError, ValueError) as exc:
                raise ExecutorPolicyError(f"{source}: invalid model restriction reason template") from exc
            if "allowed_sizes" in r and (not isinstance(r["allowed_sizes"], list) or any(x not in SIZES for x in r["allowed_sizes"])):
                raise ExecutorPolicyError(f"{source}: invalid allowed_sizes")
            if "allowed_harnesses" in r and (not isinstance(r["allowed_harnesses"], list) or any(not isinstance(x, str) or not x for x in r["allowed_harnesses"])):
                raise ExecutorPolicyError(f"{source}: invalid allowed_harnesses")
            # Optional per-size effort lanes inside allowed_sizes (#1555: Opus is medium-only at L).
            if "size_efforts" in r and (
                    not isinstance(r["size_efforts"], dict) or "allowed_sizes" not in r
                    or any(s not in r["allowed_sizes"] for s in r["size_efforts"])
                    or any(not isinstance(v, list) or not v or any(not isinstance(e, str) or not e for e in v)
                           for v in r["size_efforts"].values())):
                raise ExecutorPolicyError(f"{source}: invalid size_efforts")
    exceptions = data.get("floor_exceptions")
    if not isinstance(exceptions, list):
        raise ExecutorPolicyError(f"{source}: floor_exceptions must be a list")
    for x in exceptions:
        if (not isinstance(x, dict) or any(not isinstance(x.get(k), str) or not x[k] for k in
                ("name", "model_id", "effort", "size", "role", "score_evidence", "authorization")) or
                x["size"] not in SIZES or x["effort"] not in EFFORTS or x["role"] != "executor" or
                x["score_evidence"] not in ("missing", "numeric-below-floor") or
                not isinstance(x.get("not_waived"), list) or not x["not_waived"] or
                any(not isinstance(item, str) or not item for item in x["not_waived"]) or
                (x.get("harness") is not None and (not isinstance(x["harness"], str) or not x["harness"]))):
            raise ExecutorPolicyError(f"{source}: invalid floor exception")
        if x["score_evidence"] == "numeric-below-floor" and (
                type(x.get("minimum_score")) not in (int, float) or not math.isfinite(x["minimum_score"]) or
                x["minimum_score"] >= floors[x["size"]]):
            raise ExecutorPolicyError(f"{source}: numeric exception must have a finite below-floor minimum")
        x["_resolved_routes"], x["_dispatchable_routes"] = _catalog_tuple(
            catalog, x["model_id"], x["effort"], x.get("harness"), source, f"floor_exceptions.{x['name']}")
    data["_provenance"] = {"source": str(source), "sha256": hashlib.sha256(raw).hexdigest()}
    return data


POLICY = load_policy()

# FLOOR_EXCEPTION stays the Argon medium L exception; the other missing-score exceptions are read through floor_exception().
_ARGON_FLOOR_EXCEPTION = next(
    row for row in POLICY["floor_exceptions"] if row["name"] == "argon-medium-l-intelligence-floor")
FLOOR_EXCEPTION = {key: _ARGON_FLOOR_EXCEPTION[key] for key in ("model_id", "effort", "role", "size")}
FLOOR_EXCEPTION_METADATA = {key: value for key, value in _ARGON_FLOOR_EXCEPTION.items()
                            if key not in FLOOR_EXCEPTION}


def __getattr__(name: str):
    """Legacy read compatibility; these views are derived from the loaded policy, never stored tables."""
    if name == "INDEX":
        return POLICY["benchmark_index"]
    if name == "FLOORS":
        return POLICY["floors"]
    if name == "VERSION":
        return POLICY["policy_version"]
    if name == "IDEAL":
        return {size: tuple((row["model_id"], row["effort"], row.get("harness")) for row in rows)
                for size, rows in POLICY["executor_preferred"].items()}
    if name == "PLANNER_BY_GEAR":
        return {size: tuple((row["model_id"], row["effort"], row.get("harness")) for row in rows)
                for size, rows in POLICY["planner_preferred"].items()}
    raise AttributeError(name)


def policy_provenance(policy: dict = POLICY) -> dict:
    return {**policy["_provenance"], "policy_version": policy["policy_version"],
            "benchmark_index": policy["benchmark_index"]}


def _seed_entry(row: dict) -> dict:
    return {key: row[key] for key in ("model_id", "effort", "harness", "rung") if row.get(key) is not None}


def planner_seed(gear: str | None, policy: dict = POLICY) -> list[dict]:
    return [_seed_entry(row) for row in policy["planner_preferred"].get(gear, ())]


def new_gear_size(request: dict, policy: dict = POLICY) -> str | None:
    """New XS-XL funding is not retroactively imposed on legacy pinned runs."""
    context = request.get("context") or {}
    gear = context.get("gear") or request.get("run_gear")
    # Raw routing callers, replay fixtures, and historical requests without a
    # declared run gear are NOT implicitly upgraded to #809 policy.
    if gear not in policy["floors"]:
        return None
    size = request.get("size_class") or context.get("size_class")
    return size if size in policy["floors"] else None


def ideal_seed(task_size: str | None, policy: dict = POLICY, *, role: str = "executor") -> list[dict]:
    # Optional compatibility data keeps pre-#1555 workers unchanged; older snapshots
    # without a role-specific table retain their historical shared policy.
    preferences = (policy.get("worker_preferred", policy["executor_preferred"])
                   if role == "worker" else policy["executor_preferred"])
    return [_seed_entry(row) for row in preferences.get(task_size, ())]


# AA v5 frontend bias: a frontend-heavy S task moves its agy gemini-* rung to rung 1 for that task only. M and L have a
# slate of their own (frontend_slate, #1852).
FRONTEND_EXTENSIONS = (".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".sass", ".less", ".html", ".astro")
FRONTEND_PATH_PERCENT = 60
_CODE_EXTENSIONS = (*FRONTEND_EXTENSIONS, ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".py", ".go", ".rs", ".java",
                    ".kt", ".c", ".cc", ".cpp", ".h", ".cs", ".rb", ".php", ".swift", ".dart", ".sh", ".sql",
                    ".graphql", ".proto")
_SCREEN_LOGIC = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")  # what can be the hooks and models of a screen beside it
_FIXTURE_DIRS = ("fixtures", "__fixtures__", "__mocks__")


def _is_test_path(path: str) -> bool:
    parts = path.lower().split("/")
    name = parts[-1]
    return (any(part in ("test", "tests", "__tests__", "e2e") for part in parts[:-1])
            or name.startswith("test_") or ".test." in name or ".spec." in name or name.endswith(("_test.py", "_spec.rb")))


@lru_cache(maxsize=8)
def _base_code(root: str, commit: str) -> tuple[tuple[str, bool], ...]:
    """Each tracked code file of a commit, and whether it is screen work: a screen file, or JavaScript or TypeScript
    beside one. An HTML file is a screen file but marks no neighbour: servers keep templates beside their code. Tests and
    fixtures are left out. Raises CalledProcessError or OSError when the repository or the commit cannot be read."""
    listed = subprocess.run(["git", "-C", root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", commit],
                            capture_output=True, check=True).stdout.decode("utf-8", "surrogateescape")
    files = [p for p in listed.split("\0")
             if p.lower().endswith(_CODE_EXTENSIONS) and not _is_test_path(p)
             and not any(part in _FIXTURE_DIRS for part in p.lower().split("/")[:-1])]
    screens = {p.rpartition("/")[0] for p in files
               if p.lower().endswith(FRONTEND_EXTENSIONS) and not p.lower().endswith(".html")}
    return tuple((p, p.lower().endswith(FRONTEND_EXTENSIONS)
                  or (p.lower().endswith(_SCREEN_LOGIC) and p.rpartition("/")[0] in screens)) for p in files)


def frontend_tree(run: dict) -> tuple[tuple[str, bool], ...] | None:
    """What a run's declared folders are judged on (#1879), or None: the run started before folders counted, or its
    repository or base commit cannot be read. Folders then have no vote."""
    root, commit = run.get("repo_root"), run.get("base_sha")
    if not (root and commit and (run.get("gates") or {}).get("frontend_folders")):
        return None
    try:
        return _base_code(str(root), commit)
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _folder_votes(entry: str, tree: tuple) -> list[bool]:
    """Per code file the entry owns, whether it is screen work. `**/` also matches no directory, as in a shell."""
    if not any(c in entry for c in "*?"):
        prefix = entry.rstrip("/") + "/"
        return [screen for path, screen in tree if path.startswith(prefix)]
    return [screen for path, screen in tree if planfile.path_in_scope(path, [entry, entry.replace("**/", "")])]


def frontend_check(descriptor: dict | None, scope: list | None, tree: tuple | None = None) -> tuple[bool, str]:
    """Whether a task is frontend-heavy, and why: descriptor domain ui, or >= 60% of its declared entries are frontend.
    Any other domain (mixed, backend, unset) is judged on its entries alone. A file is frontend by its ending. A folder
    is a screen folder when >= 60% of its code files at the base commit (`tree`) are screen files or the JavaScript and
    TypeScript beside them: hooks and models beside components are screen work (#1879). A `+` shared-path marker is not part of the path.
    Test paths, and folders without a code file, have no vote."""
    if (descriptor or {}).get("domain") == "ui":
        return True, "descriptor domain is ui"
    files = screens = folders = screen_folders = 0
    for entry in dict.fromkeys(p.lstrip("+").strip() for p in scope or [] if isinstance(p, str)):
        if not entry or _is_test_path(entry):
            continue
        if tree is not None:
            entry = entry.removeprefix("./")
        if not planfile.entry_is_dir(entry) or (tree is not None and entry.lower().endswith(FRONTEND_EXTENSIONS)):
            files += 1  # `src/**/*.tsx` names files, whatever exists yet
            screens += entry.lower().endswith(FRONTEND_EXTENSIONS)
        elif votes := _folder_votes(entry, tree or ()):
            folders += 1
            screen_folders += sum(votes) * 100 >= FRONTEND_PATH_PERCENT * len(votes)
    entries = files + folders
    if not entries:
        return False, "no declared file or existing code folder to judge, and domain is not ui"
    heavy = (screens + screen_folders) * 100 >= FRONTEND_PATH_PERCENT * entries
    if not folders:
        return heavy, f"{screens} of {files} declared file paths are frontend files"
    return heavy, (f"{screens + screen_folders} of {entries} declared entries are frontend: {screen_folders} of {folders} "
                   "folders hold mostly screen code" + (f", {screens} of {files} files are frontend files" if files else ""))


def frontend_reason(descriptor: dict | None, scope: list | None, tree: tuple | None = None) -> str | None:
    """Why a task is frontend-heavy, or None."""
    heavy, why = frontend_check(descriptor, scope, tree)
    return why if heavy else None


def frontend_slate(size: str | None, descriptor: dict | None, scope: list | None,
                   policy: dict = POLICY, tree: tuple | None = None) -> list[dict] | None:
    """The slate of a frontend-heavy M or L task (#1852), or None. `frontend_lead` carries the reason on each route
    that ranks ahead of the rest; every gate still decides whether that route qualifies."""
    rows = (policy.get("executor_frontend") or {}).get(size)
    reason = frontend_reason(descriptor, scope, tree) if rows else None
    if not reason:
        return None
    return [{**_seed_entry(row), **({"frontend_lead": reason} if row.get("lead") else {})} for row in rows]


def frontend_only(candidate: dict, size: str | None, policy: dict = POLICY) -> bool:
    """Whether this route runs automatically only on a frontend-heavy task of the size, in any generation."""
    return any(row.get("frontend_only") and row["effort"] == candidate.get("effort")
               and row.get("harness") in (None, candidate.get("harness"))
               and model_lineages.lineage_of(row) == model_lineages.lineage_of(candidate)
               for row in (policy.get("executor_frontend") or {}).get(size) or ())


def frontend_bias(seed: list[dict], descriptor: dict | None, scope: list | None,
                  tree: tuple | None = None) -> list[dict] | None:
    """The slate with its agy gemini-* rung moved to rung 1, or None when the bias does not apply.

    It only reorders routes already on the slate: it adds no route and lifts no gate (a conditional Hydrogen
    rung still needs its own gate). The moved entry carries `frontend_bias`, the reason the selection
    disclosure repeats."""
    moved = next((row for row in seed or [] if row.get("harness") == "agy"
                  and str(row.get("model_id", "")).startswith("gemini-") and row.get("rung", 1) > 1), None)
    reason = frontend_reason(descriptor, scope, tree) if moved else None
    if not reason:
        return None
    return [{**moved, "rung": 1, "frontend_bias": reason}] + [
        {**row, **({"rung": row["rung"] + 1} if "rung" in row and row["rung"] < moved["rung"] else {})}
        for row in seed if row is not moved]


def model_restriction(candidate: dict, size: str | None, policy: dict = POLICY,
                      *, role: str | None = "executor") -> str | None:
    """Automatic-only model restrictions; explicit user routes have own gates."""
    known_size = size in policy["floors"]
    # An executor's size-limited model must not fall through a legacy unsized
    # request. Worker and harness-only restrictions retain their old behavior.
    if not known_size and role != "executor":
        return None
    model = candidate.get("alias_resolved_to") or candidate.get("model_id") or ""
    restrictions = (policy.get("worker_model_restrictions", policy["model_restrictions"])
                    if role == "worker" else policy["model_restrictions"])
    for restriction in restrictions:
        if restriction["model_id"] != model:
            continue
        if "allowed_sizes" in restriction and size not in restriction["allowed_sizes"]:
            return restriction["reason"].format(size=size if known_size else "unclassified")
        efforts = (restriction.get("size_efforts") or {}).get(size)
        if efforts is not None and candidate.get("effort") not in efforts:
            lanes = ", ".join(f"@{e}" for e in efforts)
            return f"{model} runs only at {lanes} for {size} subtasks (got @{candidate.get('effort')})"
        if known_size and "allowed_harnesses" in restriction and candidate.get("harness") not in restriction["allowed_harnesses"]:
            return restriction["reason"].format(size=size)
    return None


def benchmark_gate(candidate: dict, size: str | None, policy: dict = POLICY) -> str | None:
    """Fail closed on missing, incompatible, malformed or below-floor scores."""
    if size not in policy["floors"]:
        return None  # historical runs lacking task size retain their old role floor
    scores = candidate.get("benchmark_indexes") or {}
    index, floor = policy["benchmark_index"], policy["floors"][size]
    raw = scores.get(index) if isinstance(scores, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return f"{size} subtask requires numeric {index} >= {floor}; exact-effort benchmark missing"
    if not math.isfinite(raw) or raw < floor:
        return f"{size} subtask requires {index} >= {floor} (got {raw})"
    return None


def floor_exception(candidate: dict, size: str | None, role: str | None = None,
                    policy: dict = POLICY) -> dict | None:
    """Apply only exact floor exceptions resolved from policy data."""
    model = candidate.get("alias_resolved_to") or candidate.get("model_id")
    scores = candidate.get("benchmark_indexes", {})
    if not isinstance(scores, dict):
        return None
    index = policy["benchmark_index"]
    raw = scores.get(index)
    for rule in policy["floor_exceptions"]:
        if (size != rule["size"] or role not in (rule["role"], "worker") or model != rule["model_id"] or
                candidate.get("effort") != rule["effort"] or
                ("harness" in rule and candidate.get("harness") != rule["harness"])):
            continue
        if rule["score_evidence"] == "numeric-below-floor":
            if type(raw) not in (int, float) or not math.isfinite(raw) or raw < rule["minimum_score"] or raw >= policy["floors"][size]:
                continue
        elif isinstance(scores, dict) and scores.get(index) is not None:
            continue
        return {"exception": rule["name"], "model_id": model, "effort": rule["effort"], "size": size,
                "index": index, **({"harness": rule["harness"]} if "harness" in rule else {}),
                **({"observed_score": raw} if rule["score_evidence"] == "numeric-below-floor" else {}),
                "waived": f"{index} >= {policy['floors'][size]} ({rule['authorization']})",
                "not_waived": list(rule["not_waived"])}
    return None


def _absence(preference: dict, ref: str, considered: list[dict], skipped: list[dict],
             narrowed: str | None) -> tuple[str, str]:
    """(status, reason) of an ideal route with no candidate in this decision. `not-in-catalog` is said only of a
    route neither the candidate list before narrowing nor the skipped catalog rows name (#1851)."""
    from office import routing
    if any(routing.preferred_rank(c, [preference]) is not None for c in considered):
        return "not-rechecked", narrowed or "left out of this decision"
    for row in skipped:
        # A row without a category is route_role's own "matches no candidate" note, not a cause.
        name = str(row.get("candidate") or "")
        if row.get("category") and row["category"] != "not-in-catalog" and (
                name == ref or (ref.startswith("*/") and name.split("/", 1)[-1] == ref[2:])):
            return "not-a-candidate", str(row.get("reason") or row["category"])
    return "not-in-catalog", "the catalog has no such route"


def route_summary(preferences: list[dict], candidates: list[dict],
                  rejected: list[dict], slate: list[dict], *, considered: list[dict] | None = None,
                  skipped: list[dict] | None = None, narrowed: str | None = None) -> list[dict]:
    """Audit every nominated ideal without claiming unavailable routes dispatched.

    `considered` is the candidate list before the decision was narrowed to a chosen route or by exclusions,
    `narrowed` says why it was, and `skipped` holds the catalog rows that never became candidates."""
    from office import routing
    rejected_by_id = {r.get("candidate"): r.get("reason") for r in rejected}
    selected = {entry.get("route"): entry.get("rank") for entry in slate}
    out = []
    for rank, preference in enumerate(preferences):
        matches = [c for c in candidates if routing.preferred_rank(c, [preference]) is not None]
        ref = (preference.get("harness") or "*") + "/" + preference["model_id"] + "@" + preference["effort"]
        failures = [{"route": routing.candidate_id(c), "reason": rejected_by_id[routing.candidate_id(c)]}
                    for c in matches if routing.candidate_id(c) in rejected_by_id]
        qualifying = [c for c in matches if routing.candidate_id(c) not in rejected_by_id
                      and c.get("route_status", "available") == "available"]
        status = ("selected" if any(selected.get(routing.candidate_id(c)) == "PRIMARY" for c in qualifying)
                  else "in-slate" if any(routing.candidate_id(c) in selected for c in qualifying)
                  else "qualified-outscored" if qualifying else "unqualified" if matches else None)
        reason = ("adaptive fit may change ideal order" if qualifying else
                  "exact route is missing or rejected by catalog, trust, quota, or policy")
        if status is None:
            status, reason = _absence(preference, ref, considered or [], skipped or [], narrowed)
        out.append({"ideal_rank": preference.get("rung", rank + 1),
                    **({"ideal_position": rank + 1} if "rung" in preference else {}),
                    "route": ref, "status": status,
                    "qualified_routes": [routing.candidate_id(c) for c in qualifying],
                    "rejections": failures,
                    "reason": reason})
    return out


def with_selected(ideal: list[dict] | None, route: str) -> list[dict]:
    """The ranking with `route` as the selected one: a plan's route can differ from this decision's own primary."""
    return [{**row, "status": "selected"} if route in (row.get("qualified_routes") or [])
            else {**row, "status": "qualified-outscored"} if row.get("status") == "selected" else row
            for row in ideal or []]


def skip_lines(ideal: list[dict] | None) -> list[str]:
    """One line per nominated ideal route that did not win, with why: a receipt never implies it ran."""
    out = []
    for entry in ideal or []:
        if entry.get("status") == "selected":
            continue
        reasons = [f"{r['route']}: {r['reason']}" for r in entry.get("rejections") or []]
        why = "; ".join(reasons) if reasons else entry.get("reason") or entry.get("status")
        out.append(f"#{entry['ideal_rank']} {entry['route']} ({entry['status']}): {why}")
    return out
