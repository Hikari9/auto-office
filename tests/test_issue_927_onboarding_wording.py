import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sys as _sys
from pathlib import Path as _P
_sys.path.insert(0, str(_P(__file__).resolve().parent / 'v31'))
from host_tools import write_launcher  # noqa: E402

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _probe(tmp_path, direct_url, *, mismatched=False, launcher=False, receipt=True):
    skill = (ROOT / "SKILL.md").read_text()
    found = skill.split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    match = re.search(r'`(O="\$\(command -v office\)";[^`]+)`', found)
    assert match, "SKILL.md's Found section no longer carries the install-origin probe this test runs"
    command = match.group(1)
    metadata = tmp_path / "auto_office-9999.dist-info"
    metadata.mkdir(parents=True, exist_ok=True)
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: auto-office\nVersion: 9999\n")
    if direct_url is not None:
        content = direct_url if isinstance(direct_url, str) else json.dumps(direct_url)
        (metadata / "direct_url.json").write_text(content)
    # An `office update` install root holds tools/auto-office; PATH reaches it through a launcher file naming its target.
    root = tmp_path / "installs" / "r1" if launcher else tmp_path
    tool_bin = root / "tools" / "auto-office" / "bin"
    tool_bin.mkdir(parents=True, exist_ok=True)
    if receipt:
        (tool_bin.parent / "uv-receipt.toml").write_text("[tool]\n")
    (tool_bin / "python").symlink_to(sys.executable)
    write_launcher((tool_bin / "office"), "#!/bin/sh\n")
    executable_bin = tmp_path / "bin"
    executable_bin.mkdir(parents=True, exist_ok=True)
    if launcher:
        from office import self_update
        self_update._swap(executable_bin / "office", root / "bin" / "office")  # the launcher `office update` writes
    else:
        (executable_bin / "office").symlink_to(tool_bin / "office" if not mismatched else sys.executable)
    # In the launcher case uv's tool dir holds no install, so a pass proves the launcher target was followed.
    uv_dir = tmp_path / "uv-tools-empty" if launcher else tmp_path / "tools"
    write_launcher((executable_bin / "uv"), f'#!/bin/sh\nprintf "%s\\n" "{uv_dir}"\n')
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PATH": f"{executable_bin}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(command, shell=True, env=env, capture_output=True, text=True)


def test_onboarding_says_missing_cli_asks_once_per_session():
    assert "asks once per session" in (ROOT / "docs/onboarding.md").read_text()

posix_probe = pytest.mark.skipif(sys.platform == "win32", reason="the documented install probe is a POSIX shell recipe (`command -v`, `test -ef`, symlinks, `<tool dir>/bin/office`)")


@posix_probe

def test_probe_identifies_editable_checkout_without_consulting_upstream(tmp_path):
    source = {"url": "file:///checkout-ahead", "dir_info": {"editable": True}}
    result = _probe(tmp_path, source)
    assert result.returncode == 0 and json.loads(result.stdout) == source
    found = (ROOT / "SKILL.md").read_text().split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    assert "Offer `office update` for a confirmed GitHub, editable or directory install" in found
    assert '`uv tool install --force --editable "<checkout path>"` (editable)' in found

@posix_probe

def test_probe_identifies_local_source_without_git(tmp_path):
    source = {"url": "file:///source-without-git", "dir_info": {}}
    result = _probe(tmp_path, source)
    assert result.returncode == 0 and json.loads(result.stdout) == source
    found = (ROOT / "SKILL.md").read_text().split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    assert "`office update --no-pull` reinstalls a checkout as it is" in found
    assert '`uv tool install --force --reinstall "<checkout path>"` (directory)' in found

@posix_probe

def test_probe_flags_an_index_install_as_not_auto_office(tmp_path):
    # Auto Office is not on PyPI (#979): an index install is the unrelated `auto-office` project.
    result = _probe(tmp_path, None)
    assert result.returncode == 0 and result.stdout.strip() == "index install (not Auto Office)"
    found = (ROOT / "SKILL.md").read_text().split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    assert "the PyPI `auto-office` is an unrelated project, so tell the user to reinstall from GitHub" in found

@posix_probe

def test_probe_identifies_a_github_install(tmp_path):
    source = {"url": "https://github.com/Hikari9/auto-office", "vcs_info": {"vcs": "git", "commit_id": "0" * 40}}
    result = _probe(tmp_path, source)
    assert result.returncode == 0 and json.loads(result.stdout) == source
    found = (ROOT / "SKILL.md").read_text().split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    assert "a `vcs_info` URL for github.com/Hikari9/auto-office is a GitHub install" in found


@posix_probe

def test_probe_follows_an_install_root_launcher_to_its_tool_dir(tmp_path):
    source = {"url": "https://github.com/Hikari9/auto-office", "vcs_info": {"vcs": "git", "commit_id": "1" * 40}}
    result = _probe(tmp_path, source, launcher=True)
    assert result.returncode == 0 and json.loads(result.stdout) == source


@posix_probe
@pytest.mark.parametrize("launcher", [False, True], ids=["uv-tool-dir", "install-root-launcher"])
def test_probe_without_a_uv_receipt_reports_nothing(tmp_path, launcher):
    # The receipt is what marks a uv tool install; without it neither branch may claim an origin.
    source = {"url": "https://github.com/Hikari9/auto-office", "vcs_info": {"vcs": "git", "commit_id": "2" * 40}}
    result = _probe(tmp_path, source, launcher=launcher, receipt=False)
    assert result.returncode != 0 and not result.stdout


def test_probe_refuses_a_different_office_executable(tmp_path):
    result = _probe(tmp_path, None, mismatched=True)
    assert result.returncode != 0 and not result.stdout

@posix_probe

def test_archive_is_not_called_a_checkout(tmp_path):
    source = {"url": "file:///auto-office.whl", "archive_info": {}}
    result = _probe(tmp_path, source)
    assert result.returncode == 0 and json.loads(result.stdout) == source
    found = (ROOT / "SKILL.md").read_text().split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    assert "with `dir_info` identifies a source directory" in found
    assert "An archive, failed command" in found

@posix_probe

def test_probe_reports_vcs_info_rather_than_checkout(tmp_path):
    source = {"url": "https://github.com/example/auto-office.git", "vcs_info": {"vcs": "git", "commit_id": "abcdef123"}}
    result = _probe(tmp_path, source)
    assert result.returncode == 0 and json.loads(result.stdout) == source
    assert "dir_info" not in json.loads(result.stdout)
    found = (ROOT / "SKILL.md").read_text().split("- **Found:**", 1)[1].split("\n- **Not found:**", 1)[0]
    assert "unclear origin is not proof" in found

@posix_probe

def test_probe_reports_empty_or_malformed_metadata_as_unclear(tmp_path):
    result_empty = _probe(tmp_path / "empty", "")
    assert result_empty.returncode == 0 and result_empty.stdout.strip() == "unclear origin"
    result_malformed = _probe(tmp_path / "malformed", "{malformed json")
    assert result_malformed.returncode == 0 and result_malformed.stdout.strip() == "unclear origin"
    for name, content in (("list", "[]"), ("null", "null"), ("string", '"file:///x"')):
        result = _probe(tmp_path / name, content)
        assert result.returncode == 0 and result.stdout.strip() == "unclear origin", name
