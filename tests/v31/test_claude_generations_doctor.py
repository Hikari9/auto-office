"""office doctor's Claude generation comparison: pi's live anthropic rows against the registry (read-only, advisory).

Fake `pi` binaries stand in for the harness; no test calls a real model.
"""
from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

from host_tools import host_tool_dirs, write_launcher  # noqa: E402
from office import claude_generations as gen, doctor, model_lineages

PI = {"invocation": {"executable": "pi"}, "model_source": {"command": ["pi", "--offline", "--list-models"]}}
HEADER = "provider        model                                             context  max-out  thinking  images"


def _row(provider: str, model: str) -> str:
    return f"{provider:<15} {model:<50} 1M       128K     yes       yes"


def _listing(*rows: tuple[str, str]) -> str:
    return "\n".join([HEADER, *(_row(provider, model) for provider, model in rows)]) + "\n"


def _manifest(*entries: tuple[str, str, str]) -> dict[str, dict]:
    """(model id, lineage key, generation version) rows shaped like catalog/lineages.yaml."""
    return {model: {"lineage_key": lineage, "generation_version": version, "release_status": "released",
                    "provenance": "test"} for model, lineage, version in entries}


REGISTRY = _manifest(("claude-opus-5-6", "anthropic/claude-opus", "5.6"),
                     ("claude-sonnet-5-6", "anthropic/claude-sonnet", "5.6"),
                     ("claude-haiku-5-5", "anthropic/claude-haiku", "5.5"))


def _pi_on_path(tmp_path: Path, monkeypatch, *, listing: str = "", exit_code: int = 0, hang: bool = False,
                installed: bool = True) -> None:
    directory = tmp_path / "bin"
    directory.mkdir()
    if installed:
        body = (f"import time; time.sleep(30)" if hang else
                f"sys.stdout.write({listing!r}); sys.exit({exit_code})")
        write_launcher(directory / "pi", textwrap.dedent(f"""\
            #!{sys.executable}
            import sys
            {body}
            """))
    monkeypatch.setenv("PATH", os.pathsep.join([str(directory), *host_tool_dirs()]))


# ------------------------------------------------------------ parsing: exact ids only

def test_newest_exact_id_compares_numerically():
    found = gen.listed(_listing(("anthropic", "claude-opus-5-9"), ("anthropic", "claude-opus-5-10"),
                                ("anthropic", "claude-opus-5-2")))
    assert found["opus"] == ((5, 10), "claude-opus-5-10")


@pytest.mark.parametrize("model", [
    "claude-opus-5-7-20261201",          # dated
    "claude-haiku-4-5-20251001",         # dated, older series
    "claude-opus-4-20250514",            # dated with a bare major
    "claude-opus-5-7-thinking",          # variant
    "claude-sonnet-5-7-v1",              # variant suffix
    "claude-opus-5-7:high",              # variant with a colon
    "us.anthropic.claude-opus-5-7",      # regional prefix
    "anthropic.claude-opus-5-7-v1:0",    # Bedrock form
])
def test_dated_regional_bedrock_and_variant_ids_are_ignored(model):
    assert gen.listed(_listing(("anthropic", model))) == {}


@pytest.mark.parametrize("provider, model", [
    ("amazon-bedrock", "claude-opus-5-7"),
    ("antigravity", "claude-sonnet-5-7"),
    ("opencode-cli", "claude-haiku-5-7"),
])
def test_only_anthropic_provider_rows_are_compared(provider, model):
    assert gen.listed(_listing((provider, model))) == {}


def test_other_families_are_not_compared():
    assert gen.listed(_listing(("anthropic", "claude-fable-5-2"))) == {}


def test_a_list_without_the_provider_model_header_is_unparseable():
    assert gen.listed("anthropic claude-opus-5-7\n") is None


def test_registered_keeps_the_newest_generation_per_family_numerically():
    manifest = _manifest(("claude-opus-5-9", "anthropic/claude-opus", "5.9"),
                         ("claude-opus-5-10", "anthropic/claude-opus", "5.10"),
                         ("gpt-5.6-sol", "openai/gpt-sol", "5.6"))
    assert gen.registered(manifest) == {"opus": ((5, 10), "claude-opus-5-10")}


# ------------------------------------------------------------ comparison (listing text supplied)

def _check(monkeypatch, text: str, manifest=REGISTRY) -> list[str]:
    monkeypatch.setattr(gen, "_listing", lambda adapter: (text, ""))
    return gen.check(manifest, adapter=PI)


def test_a_newer_listed_id_names_the_id_and_the_registration_doc(monkeypatch):
    lines = _check(monkeypatch, _listing(("anthropic", "claude-opus-5-7"), ("anthropic", "claude-opus-5-6")))
    newer = [line for line in lines if "newer than" in line]
    assert newer == [f"claude generations: pi lists claude-opus-5-7, newer than the newest registered opus "
                     f"(claude-opus-5-6); register it per {gen.REGISTRATION_DOC}. No route changes until then."]
    assert lines == [newer[0], "claude generations: not checked for sonnet, haiku (pi lists no exact id for them)"]


def test_numeric_comparison_flags_5_10_against_a_registered_5_9(monkeypatch):
    manifest = _manifest(("claude-opus-5-9", "anthropic/claude-opus", "5.9"))
    lines = _check(monkeypatch, _listing(("anthropic", "claude-opus-5-10")), manifest)
    assert any("pi lists claude-opus-5-10" in line for line in lines), lines


def test_a_current_registry_prints_one_neutral_line(monkeypatch):
    lines = _check(monkeypatch, _listing(("anthropic", "claude-opus-5-6"), ("anthropic", "claude-sonnet-5-6"),
                                         ("anthropic", "claude-haiku-5-5")))
    assert lines == ["claude generations: registry current for opus claude-opus-5-6, sonnet claude-sonnet-5-6, "
                     "haiku claude-haiku-5-5 (per pi's model list)"]


def test_an_older_listed_id_is_not_newer(monkeypatch):
    lines = _check(monkeypatch, _listing(("anthropic", "claude-opus-5-5"), ("anthropic", "claude-sonnet-5-6"),
                                         ("anthropic", "claude-haiku-5-5")))
    assert not [line for line in lines if "newer" in line]


def test_a_family_pi_does_not_list_is_not_checked_rather_than_current(monkeypatch):
    lines = _check(monkeypatch, _listing(("anthropic", "claude-opus-5-6"), ("anthropic", "claude-sonnet-5-6")))
    assert lines == ["claude generations: registry current for opus claude-opus-5-6, sonnet claude-sonnet-5-6 "
                     "(per pi's model list)",
                     "claude generations: not checked for haiku (pi lists no exact id for them)"]


def test_an_unreadable_registry_is_not_checked(monkeypatch):
    def broken(*args, **kwargs):
        raise model_lineages.LineageError("bad catalog")
    monkeypatch.setattr(model_lineages, "load", broken)
    lines = gen.check(None, adapter=PI)
    assert lines == ["claude generations: not checked (the generation registry is unreadable: bad catalog)"]


# ------------------------------------------------------------ the real local command, with a fake pi

@pytest.mark.integration
def test_fake_pi_listing_is_read_and_compared(tmp_path, monkeypatch):
    _pi_on_path(tmp_path, monkeypatch, listing=_listing(("anthropic", "claude-opus-5-7")))
    lines = gen.check(REGISTRY, adapter=PI)
    assert any(line.startswith("claude generations: pi lists claude-opus-5-7, newer than") for line in lines), lines


@pytest.mark.integration
def test_pi_not_installed_is_not_checked(tmp_path, monkeypatch):
    _pi_on_path(tmp_path, monkeypatch, installed=False)
    assert gen.check(REGISTRY, adapter=PI) == ["claude generations: not checked (pi is not installed); "
                                               "the registry comparison did not run"]


@pytest.mark.integration
def test_a_non_zero_exit_is_not_checked_and_never_current(tmp_path, monkeypatch):
    _pi_on_path(tmp_path, monkeypatch, listing=_listing(("anthropic", "claude-opus-5-6")), exit_code=1)
    lines = gen.check(REGISTRY, adapter=PI)
    assert lines == ["claude generations: not checked (pi's model list exited 1); the registry comparison did not run"]


@pytest.mark.integration
def test_a_timeout_is_not_checked_and_never_current(tmp_path, monkeypatch):
    monkeypatch.setattr(gen, "LIST_TIMEOUT_S", 0.5)
    _pi_on_path(tmp_path, monkeypatch, hang=True)
    lines = gen.check(REGISTRY, adapter=PI)
    assert lines == ["claude generations: not checked (pi's model list timed out after 0.5s); "
                     "the registry comparison did not run"]


@pytest.mark.integration
def test_non_utf8_output_is_read_past_its_bad_bytes(tmp_path, monkeypatch):
    directory = tmp_path / "bin"
    directory.mkdir()
    listing = HEADER.encode() + b"\nanthropic claude-opus-5-7 \xff\n"  # 0xFF is not valid UTF-8
    write_launcher(directory / "pi", textwrap.dedent(f"""\
        #!{sys.executable}
        import sys
        sys.stdout.buffer.write({listing!r})
        """))
    monkeypatch.setenv("PATH", os.pathsep.join([str(directory), *host_tool_dirs()]))
    lines = gen.check(REGISTRY, adapter=PI)
    assert any(line.startswith("claude generations: pi lists claude-opus-5-7, newer than") for line in lines), lines


@pytest.mark.integration
def test_a_malformed_model_list_command_is_not_checked(tmp_path, monkeypatch):
    _pi_on_path(tmp_path, monkeypatch, listing=_listing(("anthropic", "claude-opus-5-7")))
    adapter = {"invocation": {"executable": "pi"}, "model_source": ["pi", "--list-models"]}
    assert gen.check(REGISTRY, adapter=adapter) == [
        "claude generations: not checked (the pi adapter declares no model list command); "
        "the registry comparison did not run"]


@pytest.mark.integration
def test_unparseable_output_is_not_checked_and_never_current(tmp_path, monkeypatch):
    _pi_on_path(tmp_path, monkeypatch, listing="hello there\n")
    assert gen.check(REGISTRY, adapter=PI) == [
        "claude generations: not checked (pi's model list has no provider/model header)"]


@pytest.mark.integration
def test_doctor_reports_the_newer_line_without_adding_a_problem(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AUTO_OFFICE_RUNS_DB", str(tmp_path / "runs.db"))
    monkeypatch.setattr(doctor, "_visual_capture_status", lambda: ("visual capture: stubbed", False))
    monkeypatch.setattr(doctor, "_effective_config", lambda: None)
    _pi_on_path(tmp_path, monkeypatch, listing=_listing(("anthropic", "claude-opus-5-7")))
    res = doctor.doctor()
    assert [line for line in res.lines if line.startswith("claude generations: pi lists claude-opus-5-7")], res.lines
    baseline = _doctor_problems_without_pi(tmp_path, monkeypatch)
    assert res.data["problems"] == baseline


def _doctor_problems_without_pi(tmp_path, monkeypatch) -> int:
    monkeypatch.setattr(gen, "check", lambda *args, **kwargs: [])
    return doctor.doctor().data["problems"]


# ------------------------------------------------------------ the check runs only from office doctor

def test_only_doctor_calls_the_generation_check():
    src = Path(__file__).resolve().parents[2] / "src" / "office"
    callers = sorted(p.name for p in src.glob("*.py") if "claude_generations" in p.read_text(encoding="utf-8")
                     and p.name != "claude_generations.py")
    assert callers == ["doctor.py"], callers
