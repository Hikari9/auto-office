"""Explicit model lineage/generation identity and a pure latest-two window.

The canonical identity map is not inferred from model names. Unknown/preview
generations are pending, never allowed to evict an established active release.
This module does *not* make a route trusted, available or user-permitted.
"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from office import paths

LINEAGE_KEY_RE = re.compile(r"^[a-z][a-z0-9-]*/[a-z][a-z0-9-]*$")
NUMERIC_VERSION_RE = re.compile(r"^[0-9]+(?:[.-][0-9]+)*$")


class LineageError(ValueError):
    """A catalog entry cannot safely enter the released-generation window."""


def version_parts(value: str) -> tuple[int, ...]:
    """Normalize numerically, including 5-5 == 5.5; never compare as strings."""
    if not isinstance(value, str) or not NUMERIC_VERSION_RE.fullmatch(value):
        raise LineageError(f"invalid numeric generation version: {value!r}")
    parts = tuple(int(x) for x in re.split(r"[.-]", value))
    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def load(path: Path | None = None) -> dict[str, dict]:
    """Load and validate every explicit named-lineage generation declaration."""
    path = path or paths.resources_root() / "catalog" / "lineages.yaml"
    data = paths.read_yaml(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("generations"), dict):
        raise LineageError("lineages.yaml requires schema_version 1 and generations mapping")
    entries: dict[str, dict] = {}
    by_version: dict[tuple[str, tuple[int, ...]], str] = {}
    for model, raw in data["generations"].items():
        if not isinstance(model, str) or not isinstance(raw, dict):
            raise LineageError("generation entries need string model IDs and mappings")
        lineage, version = raw.get("lineage_key"), raw.get("generation_version")
        if not isinstance(lineage, str) or not LINEAGE_KEY_RE.fullmatch(lineage):
            raise LineageError(f"{model}: lineage_key must be provider/series")
        normalized = version_parts(version)
        if raw.get("release_status") not in ("released", "preview", "pending"):
            raise LineageError(f"{model}: unknown release_status")
        if not isinstance(raw.get("provenance"), str) or not raw["provenance"].strip():
            raise LineageError(f"{model}: provenance is required")
        if raw["release_status"] == "released":
            key = (lineage, normalized)
            if key in by_version:
                raise LineageError(f"same lineage release {lineage}@{version} has two canonical models: {by_version[key]}, {model}")
            by_version[key] = model
        entries[model] = {**raw, "canonical_generation_id": model}
    return entries


_ALIASES: dict[tuple, dict[str, str]] = {}


def alias_lineages(path: Path | None = None) -> dict[str, str]:
    """Explicit series aliases; a regex or a vendor-named preview is never release proof.

    Validated once per file stamp: a family rule asks for every candidate of every routing decision."""
    path = path or paths.resources_root() / "catalog" / "lineages.yaml"
    key = paths.file_stamp((path,))
    if (found := _ALIASES.get(key)) is not None:
        return dict(found)
    data = paths.read_yaml(path) or {}
    aliases = data.get("aliases") or {}
    if not isinstance(aliases, dict) or any(
        not isinstance(alias, str) or not isinstance(lineage, str)
        or not LINEAGE_KEY_RE.fullmatch(lineage) for alias, lineage in aliases.items()
    ):
        raise LineageError("lineages.yaml aliases must map model names to provider/lineage keys")
    released = {v["lineage_key"] for v in load(path).values()}
    if any(lineage not in released for lineage in aliases.values()):
        raise LineageError("an alias refers to a lineage without released canonical generations")
    if not paths.recently_modified(key):
        _ALIASES.clear()
        _ALIASES[key] = dict(aliases)
    return aliases


def identify(model_id: str | None, *, aliases: dict | None = None,
             manifest: dict[str, dict] | None = None) -> dict | None:
    """Return known *concrete* identity, or None. Never guess from spelling."""
    target = (aliases or {}).get("alias_resolved_to") or model_id
    entry = (manifest if manifest is not None else load()).get(target)
    return {**entry, "canonical_generation_id": target} if entry else None


def is_lineage_ref(value: Any) -> bool:
    """Whether a shipped policy's `model_id` names a lineage (`provider/series`) instead of one concrete model."""
    return isinstance(value, str) and bool(LINEAGE_KEY_RE.fullmatch(value))


_SHIPPED: dict[tuple, tuple[list[dict], dict[str, dict]]] = {}


def shipped(root: Path | None = None) -> tuple[list[dict], dict[str, dict]]:
    """The catalog rows and generation manifest a policy under `root` expands its lineage references against.

    Read-only: built once per process for the catalog files' stamps, because every config load asks.
    """
    from office import shipped_catalog
    directory = Path(root if root is not None else paths.resources_root()) / "catalog"
    key = paths.file_stamp(directory / name for name in (*shipped_catalog.FILES, "lineages.yaml"))
    found = _SHIPPED.get(key)
    if found is None:
        found = (shipped_catalog.load(root)["models"], load(directory / "lineages.yaml"))
        if not paths.recently_modified(key):
            _SHIPPED.clear()
            _SHIPPED[key] = found
    return found


def generations(lineage: str, manifest: dict[str, dict]) -> list[str]:
    """Every registered generation of `lineage`; an unknown lineage fails closed."""
    found = [model for model, entry in manifest.items() if entry["lineage_key"] == lineage]
    if not found:
        raise LineageError(f"unknown model lineage: {lineage}")
    return found


def newest_served(lineage: str, harness: str | None, rows: list[dict], manifest: dict[str, dict], *,
                  effort: str | None = None) -> str | None:
    """The newest released generation of `lineage` that `harness` (any harness when None) has a concrete route for.

    Chosen among the routes at `effort`, so a generation registered at only some efforts takes only those (any effort
    when none has it). A generation with a dispatchable route wins over a newer one without, so registering a
    benchmark-only or unconformed generation does not take the defaults from a working one. None: the harness
    serves none.
    """
    released = {m for m in generations(lineage, manifest) if manifest[m]["release_status"] == "released"}
    routes = [r for r in rows if not r.get("alias_family") and r.get("model_id") in released
              and (harness is None or r.get("invocation_harness") == harness)]
    routes = [r for r in routes if r.get("effort") == effort] or routes
    pool = [r for r in routes if r.get("dispatchable") is not False] or routes
    return max((r["model_id"] for r in pool), default=None,
               key=lambda m: version_parts(manifest[m]["generation_version"]))


def lineage_of(candidate: dict, *, manifest: dict[str, dict] | None = None) -> str | None:
    """The lineage of a candidate's concrete model, following its alias target; None when unknown."""
    identity = identify(candidate.get("model_id"), aliases=candidate, manifest=manifest)
    return identity["lineage_key"] if identity else None


def annotate(rows: list[dict], *, manifest: dict[str, dict] | None = None) -> list[dict]:
    """Copy rows with explicit lineage metadata; don't mutate shipped/user YAML."""
    manifest = load() if manifest is None else manifest
    out: list[dict] = []
    for row in rows:
        identity = identify(row.get("model_id"), aliases=row, manifest=manifest)
        out.append({**row, **{
            key: identity[key] for key in ("lineage_key", "generation_version", "canonical_generation_id")
        }} if identity else dict(row))
    return out


def partition(rows: list[dict], *, manifest: dict[str, dict] | None = None) -> dict[str, list[dict]]:
    """Partition concrete variants using two released generations per named lineage.

    Alias rows remain separate, and pending/unknown versions do not displace a
    known release. This is a *staging* view: callers must publish a complete,
    hash-pinned catalog transaction before changing live routing.
    """
    manifest = load() if manifest is None else manifest
    annotated = annotate(rows, manifest=manifest)
    released: dict[str, set[tuple[int, ...]]] = defaultdict(set)
    for row in annotated:
        if row.get("alias_family"):
            continue
        meta = identify(row.get("model_id"), manifest=manifest)
        if meta and meta["release_status"] == "released":
            released[meta["lineage_key"]].add(version_parts(meta["generation_version"]))
    windows = {lineage: set(sorted(versions)[-2:]) for lineage, versions in released.items()}
    result: dict[str, list[dict]] = {"active": [], "archived": [], "pending": [], "aliases": []}
    for row in annotated:
        if row.get("alias_family"):
            result["aliases"].append(row)
            continue
        meta = identify(row.get("model_id"), manifest=manifest)
        if not meta or meta["release_status"] != "released":
            result["pending"].append({**row, "catalog_status_reason": (
                "generation identity unknown" if not meta else "generation not released")})
            continue
        destination = "active" if version_parts(meta["generation_version"]) in windows[meta["lineage_key"]] else "archived"
        result[destination].append(row)
    return result



# Lineages whose newer qualified generation moves ahead of its predecessor (adaptive._supersede, #811).
# Deliberate: no inferred policy for other families. Claude's applies to every role, Sol and Terra's to
# executor/worker slates only.
CLAUDE_SUPERSESSION_LINEAGES = frozenset({"anthropic/claude-opus", "anthropic/claude-sonnet"})
EXECUTOR_SUPERSESSION_LINEAGES = frozenset({"openai/gpt-sol", "openai/gpt-terra"}) | CLAUDE_SUPERSESSION_LINEAGES
