"""office doctor: is pi's live Claude model list ahead of the generations the registry holds?

Read-only. It runs pi's local model listing once, takes the newest exact Opus, Sonnet and Haiku id in the
`anthropic` rows, and compares each with the newest registered generation of that family. It never edits the
catalog or changes a route, and it never fails doctor: a listing it cannot read reads as "not checked", never as
current. Only `office doctor` calls it, not the hook fast path or routing.
"""
from __future__ import annotations

import re
import subprocess

import yaml

from office import adapters, model_lineages, portable

FAMILIES = ("opus", "sonnet", "haiku")
PROVIDER = "anthropic"
FAMILY_OF_LINEAGE = {f"{PROVIDER}/claude-{family}": family for family in FAMILIES}
# Exact family ids only: claude-<family>-<major>[-<minor>], each number one or two digits. Dated ids
# (claude-haiku-4-5-20251001), regional and Bedrock ids (us.anthropic.claude-...), variants (-thinking, -v1)
# and other series do not fullmatch.
EXACT_ID = re.compile(r"claude-(opus|sonnet|haiku)-(\d{1,2}(?:-\d{1,2})?)")
LIST_TIMEOUT_S = 20
REGISTRATION_DOC = "docs/route-discovery.md"

Newest = dict[str, tuple[tuple[int, ...], str]]  # family -> (numeric version, model id)


def registered(manifest: dict[str, dict] | None = None) -> Newest:
    """The newest registered generation of each Claude family, whatever its release status."""
    manifest = model_lineages.load() if manifest is None else manifest
    newest: Newest = {}
    for model, entry in manifest.items():
        family = FAMILY_OF_LINEAGE.get(entry.get("lineage_key"))
        if family:
            _keep_newest(newest, family, model_lineages.version_parts(entry["generation_version"]), model)
    return newest


def listed(text: str) -> Newest | None:
    """The newest exact Claude id per family in pi's `anthropic` rows; None when the table has no provider/model header."""
    rows = [line.split() for line in text.splitlines()]
    if not any(row[:2] == ["provider", "model"] for row in rows):
        return None
    newest: Newest = {}
    for row in rows:
        if len(row) < 2 or row[0] != PROVIDER:
            continue
        found = EXACT_ID.fullmatch(row[1])
        if found:
            family, digits = found.groups()
            _keep_newest(newest, family, model_lineages.version_parts(digits), row[1])
    return newest


def _keep_newest(newest: Newest, family: str, version: tuple[int, ...], model: str) -> None:
    if family not in newest or version > newest[family][0]:
        newest[family] = (version, model)


def _listing(adapter: dict | None) -> tuple[str | None, str]:
    """pi's local model listing, or (None, why it could not be read)."""
    if not adapter or not adapters.installed(adapter):
        return None, "pi is not installed"
    source = adapter.get("model_source")
    command = source.get("command") if isinstance(source, dict) else None
    if not isinstance(command, list) or not command:
        return None, "the pi adapter declares no model list command"
    try:
        proc = subprocess.run(portable.resolve_argv([str(arg) for arg in command]), capture_output=True,
                              encoding="utf-8", errors="replace", timeout=LIST_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, f"pi's model list timed out after {LIST_TIMEOUT_S}s"
    except (OSError, subprocess.SubprocessError):
        return None, "pi's model list could not run"
    if proc.returncode != 0:
        return None, f"pi's model list exited {proc.returncode}"
    return proc.stdout or "", ""


def check(manifest: dict[str, dict] | None = None, *, adapter: dict | None = None) -> list[str]:
    """The doctor lines for the comparison: one per newer id, one for the current families, one for the unlisted."""
    try:
        registry = registered(manifest)
    except (model_lineages.LineageError, OSError, yaml.YAMLError) as exc:
        return [f"claude generations: not checked (the generation registry is unreadable: {exc})"]
    text, why = _listing(adapter)
    if text is None:
        return [f"claude generations: not checked ({why}); the registry comparison did not run"]
    found = listed(text)
    if found is None:
        return ["claude generations: not checked (pi's model list has no provider/model header)"]
    lines: list[str] = []
    current: list[str] = []
    unlisted: list[str] = []
    for family in FAMILIES:
        if family not in found:
            unlisted.append(family)
            continue
        version, model = found[family]
        registered_version, registered_model = registry.get(family, ((), "none"))
        if version > registered_version:
            lines.append(f"claude generations: pi lists {model}, newer than the newest registered {family} "
                         f"({registered_model}); register it per {REGISTRATION_DOC}. No route changes until then.")
        else:
            current.append(f"{family} {registered_model}")
    if current:
        lines.append("claude generations: registry current for " + ", ".join(current) + " (per pi's model list)")
    if unlisted:
        lines.append(f"claude generations: not checked for {', '.join(unlisted)} (pi lists no exact id for them)")
    return lines
