"""The per-command lookups Office repeats are cached for the process: each cache hits, drops its entry when the
thing it read changes, and never hands one caller's edits to the next (suite-speed phase 1)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from office import adapters, config, discovery, paths, shipped_catalog, user_catalog
from host_tools import write_launcher  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


def _clear_all() -> None:
    paths.clear_caches()
    discovery.clear_process_key_cache()
    for cache in (adapters._RESOLVED_EXE, adapters._VERSION_MEMO, adapters._SOURCES_CACHE, shipped_catalog._LOAD_CACHE):
        cache.clear()


@pytest.fixture(autouse=True)
def _cold_caches(tmp_path, monkeypatch):
    for key in [k for k in os.environ if k.startswith(paths._GIT_REDIRECTS)]:
        monkeypatch.delenv(key)  # a gate run from a git hook exports GIT_DIR and friends
    _clear_all()
    monkeypatch.setattr(adapters.paths, "data_home", lambda: tmp_path / "data")
    yield
    _clear_all()


def _count_runs(monkeypatch, match=lambda argv: True) -> list[list[str]]:
    """Every subprocess.run whose argv passes `match`, recorded and still executed."""
    seen: list[list[str]] = []
    real = subprocess.run

    def spy(argv, *args, **kwargs):
        if match([str(a) for a in argv]):
            seen.append([str(a) for a in argv])
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    return seen


def _settle(path: Path, age_seconds: int = 3600) -> None:
    """Give a file written just now an mtime well outside the racy window, so its parse may be cached. Different ages
    are different mtimes: a test that rewrites the file settles it again with another age."""
    when = time.time_ns() - age_seconds * 1_000_000_000
    os.utime(path, ns=(when, when))


# --- discovery.process_key: ps once per parent pid -------------------------------------------------------------


def _fake_ps(monkeypatch, *, harness="fakeh", fail=False):
    calls: list[list[str]] = []
    ppid = os.getppid()

    def run(argv, *args, **kwargs):
        calls.append(list(argv))
        if fail:
            raise OSError("no ps")
        out = f"{ppid} 1 Mon Dec 14 17:00:00 2026 {harness}\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(discovery.subprocess, "run", run)
    monkeypatch.setattr(discovery, "harness_names", lambda: {"fakeh"})
    return calls


def test_process_key_runs_ps_once_per_parent_pid(monkeypatch):
    calls = _fake_ps(monkeypatch)
    first = discovery.process_key()
    assert first == f"fakeh:{os.getppid()}:Mon-Dec-14-17:00:00-2026"
    assert discovery.process_key() == first
    assert len(calls) == 1


def test_process_key_remembers_a_negative_answer_but_asks_again_for_another_parent(monkeypatch):
    calls = _fake_ps(monkeypatch, harness="not-a-harness")
    assert discovery.process_key() is None
    assert discovery.process_key() is None
    assert len(calls) == 1
    monkeypatch.setattr(os, "getppid", lambda: os.getpid() + 12345)
    assert discovery.process_key() is None
    assert len(calls) == 2


def test_process_key_forgets_on_clear_and_does_not_remember_a_failed_ps(monkeypatch):
    calls = _fake_ps(monkeypatch, fail=True)
    assert discovery.process_key() is None
    assert discovery.process_key() is None
    assert len(calls) == 2  # a failed ps is retried, not remembered as "no harness"
    calls = _fake_ps(monkeypatch)
    assert discovery.process_key() is not None
    discovery.clear_process_key_cache()
    assert discovery.process_key() is not None
    assert len(calls) == 2


def test_session_keys_walk_the_process_table_once_across_calls(monkeypatch):
    calls = _fake_ps(monkeypatch)
    for var in ("OFFICE_HARNESS", "OFFICE_SESSION", "HERDR_PANE_ID"):
        monkeypatch.delenv(var, raising=False)
    keys = discovery.session_keys()
    assert [k for k, _ in keys] == ["proc"]
    assert discovery.session_keys() == keys
    assert len(calls) == 1


def test_session_keys_keep_the_proc_key_when_the_environment_names_the_session(monkeypatch):
    """The key set is what it always was: env identity and pane first, the proc key last."""
    calls = _fake_ps(monkeypatch)
    monkeypatch.setenv("OFFICE_HARNESS", "claude")
    monkeypatch.setenv("OFFICE_SESSION", "s-1")
    monkeypatch.setenv("HERDR_PANE_ID", "pane-9")
    proc = f"fakeh:{os.getppid()}:Mon-Dec-14-17:00:00-2026"
    expected = [("claude", "s-1"), ("herdr", "pane-9"), ("proc", proc)]
    assert discovery.session_keys() == expected
    assert discovery.session_keys("codex", "explicit") == [("codex", "explicit"), *expected]
    assert len(calls) == 1  # still one ps for the process, however many calls
    monkeypatch.delenv("OFFICE_HARNESS")
    monkeypatch.delenv("OFFICE_SESSION")
    assert discovery.session_keys() == [("herdr", "pane-9"), ("proc", proc)]
    assert len(calls) == 1


def test_session_keys_still_ask_ps_when_only_half_the_office_identity_is_set(monkeypatch):
    calls = _fake_ps(monkeypatch)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.setenv("OFFICE_HARNESS", "claude")
    monkeypatch.delenv("OFFICE_SESSION", raising=False)
    assert [k for k, _ in discovery.session_keys()] == ["proc"]
    assert len(calls) == 1


# --- adapters.harness_version: one probe per executable identity ---------------------------------------------


def _fake_harness(root: Path, name: str, body: str) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    return write_launcher(bin_dir / name, body, encoding="utf-8")


def _version(monkeypatch, exe: Path, name: str = "twin") -> str | None:
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    return adapters.harness_version({"id": name, "invocation": {"executable": name}})


def test_identical_fake_harnesses_at_different_paths_share_one_probe(tmp_path, monkeypatch):
    body = "#!/bin/sh\necho 'twin 4.5.6'\n"
    one = _fake_harness(tmp_path / "one", "twin", body)
    two = _fake_harness(tmp_path / "two", "twin", body)
    for exe in (one, two):
        os.utime(exe, ns=(10**18, 10**18))
    runs = _count_runs(monkeypatch, lambda argv: argv[-1] == "--version")
    assert _version(monkeypatch, one) == "4.5.6"
    assert _version(monkeypatch, two) == "4.5.6"
    assert len(runs) == 1


def test_identical_executables_written_at_different_times_are_different_executables(tmp_path, monkeypatch):
    """A fake whose output comes from state outside the file (a scenario file, the environment) is told apart by
    its mtime: sharing needs identical bytes, size and mtime."""
    body = "#!/bin/sh\ncat \"$0.version\"\n"
    one = _fake_harness(tmp_path / "one", "twin", body)
    two = _fake_harness(tmp_path / "two", "twin", body)
    (one.parent / "twin.version").write_text("twin 1.0.0\n")
    (two.parent / "twin.version").write_text("twin 2.0.0\n")
    os.utime(one, ns=(10**18, 10**18))
    os.utime(two, ns=(10**18 + 10**9, 10**18 + 10**9))
    assert _version(monkeypatch, one) == "1.0.0"
    assert _version(monkeypatch, two) == "2.0.0"


def test_a_changed_fake_harness_is_read_again_even_with_the_same_size_and_mtime(tmp_path, monkeypatch):
    exe = _fake_harness(tmp_path, "twin", "#!/bin/sh\necho 'twin 1.1.1'\n")
    before = exe.stat()
    runs = _count_runs(monkeypatch, lambda argv: argv[-1] == "--version")
    assert _version(monkeypatch, exe) == "1.1.1"
    exe.write_text("#!/bin/sh\necho 'twin 2.2.2'\n", encoding="utf-8")
    os.utime(exe, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert exe.stat().st_size == before.st_size and exe.stat().st_mtime_ns == before.st_mtime_ns
    assert _version(monkeypatch, exe) == "2.2.2"
    assert len(runs) == 2


def test_a_large_executable_is_identified_by_path_mtime_and_size(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "_CONTENT_IDENTITY_MAX_BYTES", 0)  # every file counts as large
    body = "#!/bin/sh\necho 'big 7.0.0'\n"
    one = _fake_harness(tmp_path / "one", "big", body)
    two = _fake_harness(tmp_path / "two", "big", body)
    runs = _count_runs(monkeypatch, lambda argv: argv[-1] == "--version")
    assert _version(monkeypatch, one, "big") == "7.0.0"
    assert _version(monkeypatch, one, "big") == "7.0.0"
    assert len(runs) == 1  # same path, mtime and size: memoized
    assert _version(monkeypatch, two, "big") == "7.0.0"
    assert len(runs) == 2  # another path is another executable
    _settle(one, 60)
    assert _version(monkeypatch, one, "big") == "7.0.0"
    assert len(runs) == 3  # a touched binary is re-read


def test_the_version_command_is_part_of_the_identity(tmp_path, monkeypatch):
    exe = _fake_harness(tmp_path, "twin", "#!/bin/sh\necho \"twin $1\"\n")
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    a = {"id": "a", "invocation": {"executable": "twin"}, "version_fingerprint": {"command": ["twin", "3.0.1"]}}
    b = {"id": "b", "invocation": {"executable": "twin"}, "version_fingerprint": {"command": ["twin", "9.9.9"]}}
    assert adapters.harness_version(a) == "3.0.1"
    assert adapters.harness_version(b) == "9.9.9"


# --- parsed YAML: once per (path, mtime_ns, size) ----------------------------------------------------------------


def _count_parses(monkeypatch) -> list[int]:
    parses: list[int] = []
    real = yaml.safe_load

    def counting(stream):
        parses.append(1)
        return real(stream)

    monkeypatch.setattr(paths.yaml, "safe_load", counting)
    return parses


def test_read_yaml_parses_once_until_the_file_changes(tmp_path, monkeypatch):
    target = tmp_path / "doc.yaml"
    target.write_text("a: 1\nb: [x, y]\n", encoding="utf-8")
    _settle(target, 3600)
    parses = _count_parses(monkeypatch)
    assert paths.read_yaml(target) == {"a": 1, "b": ["x", "y"]}
    assert paths.read_yaml(target) == {"a": 1, "b": ["x", "y"]}
    assert len(parses) == 1
    target.write_text("a: 2\nb: [x, y]\n", encoding="utf-8")  # same size, new mtime
    _settle(target, 1800)
    assert paths.read_yaml(target)["a"] == 2
    assert len(parses) == 2
    target.write_text("a: 22\nb: [x, y]\n", encoding="utf-8")  # new size, same mtime
    _settle(target, 1800)
    assert paths.read_yaml(target)["a"] == 22
    assert len(parses) == 3


def test_read_yaml_replaced_atomically_with_the_same_size_and_mtime_is_read_again(tmp_path):
    """Only the inode tells a rename-over apart from the file it replaced."""
    target = tmp_path / "doc.yaml"
    target.write_text("a: 1\n", encoding="utf-8")
    _settle(target)
    assert paths.read_yaml(target) == {"a": 1}
    before = target.stat()
    staged = tmp_path / "doc.yaml.tmp"
    staged.write_text("a: 2\n", encoding="utf-8")
    os.utime(staged, ns=(before.st_mtime_ns, before.st_mtime_ns))
    os.replace(staged, target)
    after = target.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size) and after.st_ino != before.st_ino
    assert paths.read_yaml(target) == {"a": 2}


def test_read_yaml_does_not_trust_a_file_written_moments_ago(tmp_path, monkeypatch):
    """A rewrite inside one filesystem timestamp tick keeps size and inode, so a fresh file is never cached."""
    target = tmp_path / "doc.yaml"
    target.write_text("a: 0\n", encoding="utf-8")
    stamp = target.stat()
    parses = _count_parses(monkeypatch)
    for value in (1, 2, 3):
        target.write_text(f"a: {value}\n", encoding="utf-8")  # in place: same size and inode
        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))  # and, in one timestamp tick, the same mtime
        assert paths.read_yaml(target) == {"a": value}
    assert len(parses) == 3


def test_read_yaml_keeps_aliases_shared_and_survives_a_cycle(tmp_path):
    target = tmp_path / "doc.yaml"
    target.write_text("a: &x {k: 1}\nb: *x\nloop: &l [*l]\n", encoding="utf-8")
    _settle(target)
    for _ in range(2):
        data = paths.read_yaml(target)
        assert data["a"] is data["b"]
        data["a"]["k"] = 2
        assert data["b"]["k"] == 2
        assert data["loop"][0] is data["loop"]


def test_read_yaml_hands_every_caller_its_own_copy(tmp_path):
    target = tmp_path / "doc.yaml"
    target.write_text("rows:\n  - {id: 1, tags: [a]}\nname: n\n", encoding="utf-8")
    _settle(target)
    first = paths.read_yaml(target)
    first["rows"][0]["tags"].append("mutated")
    first["rows"].append({"id": 2})
    first["name"] = "changed"
    again = paths.read_yaml(target)
    assert again == {"rows": [{"id": 1, "tags": ["a"]}], "name": "n"}
    again["rows"][0]["id"] = 99
    assert paths.read_yaml(target)["rows"][0]["id"] == 1


def test_read_yaml_does_not_cache_a_failure(tmp_path, monkeypatch):
    target = tmp_path / "doc.yaml"
    with pytest.raises(FileNotFoundError):
        paths.read_yaml(target)
    target.write_text("a: [unclosed\n", encoding="utf-8")
    parses = _count_parses(monkeypatch)
    for _ in range(2):
        with pytest.raises(yaml.YAMLError):
            paths.read_yaml(target)
    assert len(parses) == 2
    target.write_text("a: 1\n", encoding="utf-8")
    assert paths.read_yaml(target) == {"a": 1}


def test_config_load_yaml_is_cached_and_copy_safe(tmp_path, monkeypatch):
    path = tmp_path / "config.default.yaml"
    shutil.copyfile(config.default_config_path(), path)
    _settle(path)
    parses = _count_parses(monkeypatch)
    first = config.load_yaml(path)
    first["roles"]["executor"]["poisoned"] = True
    first.pop("quota", None)
    second = config.load_yaml(path)
    assert "poisoned" not in second["roles"]["executor"] and "quota" in second
    assert len(parses) == 1


def _settled_seed_adapters(tmp_path, monkeypatch) -> Path:
    seed = tmp_path / "seed-adapters"
    shutil.copytree(adapters.adapter_dir(), seed)
    for spec in seed.glob("*.yaml"):
        _settle(spec)
    monkeypatch.setattr(adapters, "adapter_dir", lambda: seed)
    return seed


def test_adapter_sources_reparse_nothing_when_the_adapter_cache_is_rebuilt(tmp_path, monkeypatch):
    _settled_seed_adapters(tmp_path, monkeypatch)
    adapters.load_sources()
    parses = _count_parses(monkeypatch)
    adapters._SOURCES_CACHE.clear()  # e.g. a user adapter file changed: the seed files must not be parsed again
    again = adapters.load_sources()
    assert again and len(parses) == 0


def test_adapter_sources_are_copy_safe(tmp_path, monkeypatch):
    _settled_seed_adapters(tmp_path, monkeypatch)
    first = adapters.load_sources()
    adapter, origin, path = first["claude"]
    adapter["invocation"]["executable"] = "poisoned"
    adapter["office_profiles"].clear()
    second = adapters.load_sources()
    assert second["claude"][0]["invocation"]["executable"] != "poisoned"
    assert second["claude"][0]["office_profiles"]
    assert second["claude"][1:] == (origin, path)


def test_user_adapter_file_is_parsed_again_only_when_it_changes(tmp_path, monkeypatch):
    user_dir = tmp_path / "user-adapters"
    user_dir.mkdir()
    monkeypatch.setenv("OFFICE_USER_ADAPTERS", str(user_dir))
    spec = user_dir / "mine.yaml"
    spec.write_text("id: mine\ninvocation: {executable: mine}\noffice_profiles: {worker: {argv: [mine]}}\n")
    assert adapters.load_sources()["mine"][0]["invocation"]["executable"] == "mine"
    spec.write_text("id: mine\ninvocation: {executable: other}\noffice_profiles: {worker: {argv: [mine]}}\n")
    _settle(spec, 100)
    assert adapters.load_sources()["mine"][0]["invocation"]["executable"] == "other"


def _catalog_copy(tmp_path: Path) -> Path:
    root = tmp_path / "resources"
    shutil.copytree(REPO_ROOT / "catalog", root / "catalog", ignore=shutil.ignore_patterns("archive"))
    for name in shipped_catalog.FILES:
        _settle(root / "catalog" / name)
    return root


def test_shipped_catalog_is_built_once_copy_safe_and_rebuilt_when_a_table_changes(tmp_path, monkeypatch):
    root = _catalog_copy(tmp_path)
    reads: list[Path] = []
    real_rows = shipped_catalog._rows
    monkeypatch.setattr(shipped_catalog, "_rows", lambda path, header: (reads.append(path), real_rows(path, header))[1])
    first = shipped_catalog.load(root)
    built = len(reads)
    assert built >= 2
    first["models"][0]["model_id"] = "poisoned"
    first["models"].pop()
    count = len(shipped_catalog.load(root)["models"])
    second = shipped_catalog.load(root)
    assert len(reads) == built  # not read again
    assert second["models"][0]["model_id"] != "poisoned" and len(second["models"]) == count == len(first["models"]) + 1
    _settle(root / "catalog" / "benchmarks.tsv", 120)  # any table touched: the catalog is built again
    third = shipped_catalog.load(root)
    assert len(reads) > built
    assert third == shipped_catalog.load(root)
    again = len(reads)
    shipped_catalog.load(root)
    assert len(reads) == again


def test_a_recently_written_catalog_is_never_served_from_the_cache(tmp_path, monkeypatch):
    root = _catalog_copy(tmp_path)
    for name in shipped_catalog.FILES:
        (root / "catalog" / name).touch()  # written just now
    reads: list[Path] = []
    real_rows = shipped_catalog._rows
    monkeypatch.setattr(shipped_catalog, "_rows", lambda path, header: (reads.append(path), real_rows(path, header))[1])
    shipped_catalog.load(root)
    first = len(reads)
    shipped_catalog.load(root)
    assert len(reads) == 2 * first


def test_user_catalog_overlay_is_parsed_once_and_copy_safe(tmp_path, monkeypatch):
    overlay = tmp_path / "catalog.yaml"
    monkeypatch.setenv("OFFICE_USER_CATALOG", str(overlay))
    assert user_catalog.load() == {"models": [], "disabled": []}
    overlay.write_text("models:\n  - {invocation_harness: h, model_id: m, effort: low}\ndisabled: []\n")
    _settle(overlay)
    parses = _count_parses(monkeypatch)
    first = user_catalog.load()
    first["models"][0]["model_id"] = "poisoned"
    assert user_catalog.load()["models"][0]["model_id"] == "m"
    assert len(parses) == 1
    overlay.write_text("models:\n  - {invocation_harness: h, model_id: n, effort: low}\ndisabled: []\n")
    _settle(overlay, 1800)
    assert user_catalog.load()["models"][0]["model_id"] == "n"
    overlay.write_text("models: [unclosed\n")
    _settle(overlay, 900)
    assert user_catalog.load() == {"models": [], "disabled": []}
    with pytest.raises(user_catalog.OverlayUnreadable):
        user_catalog.load(strict=True)


# --- paths.git: read-only queries answered once --------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in [k for k in os.environ if k.startswith(paths._GIT_REDIRECTS)]:
        monkeypatch.delenv(key)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("one\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-qm", "one")
    return root


def _git_runs(monkeypatch) -> list[list[str]]:
    return _count_runs(monkeypatch, lambda argv: argv[:1] == ["git"] and "-c" not in argv)


def test_repo_identity_asks_git_once_per_directory(repo, monkeypatch):
    runs = _git_runs(monkeypatch)
    first = paths.repo_identity(repo)
    assert first is not None and paths.repo_identity(repo) == first
    assert len(runs) == 1
    sub = repo / "sub"
    sub.mkdir()
    assert paths.repo_identity(sub) == first
    assert len(runs) == 2  # another directory is another question


def test_head_is_answered_once_and_follows_every_way_head_can_move(repo, monkeypatch):
    runs = _git_runs(monkeypatch)
    head = paths.git(repo, "rev-parse", "HEAD")
    assert paths.git(repo, "rev-parse", "HEAD") == head
    assert len(runs) == 1

    (repo / "a.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "two")  # the branch ref is replaced
    second = paths.git(repo, "rev-parse", "HEAD")
    assert second != head and second == _git(repo, "rev-parse", "HEAD")
    assert paths.git(repo, "rev-parse", "HEAD") == second
    assert len(runs) == 2

    _git(repo, "pack-refs", "--all", "--prune")  # same commit, now in packed-refs
    assert paths.git(repo, "rev-parse", "HEAD") == second
    _git(repo, "update-ref", "refs/heads/main", head)  # rewritten in place of the packed entry
    assert paths.git(repo, "rev-parse", "HEAD") == head
    _git(repo, "checkout", "-q", "--detach", second)
    assert paths.git(repo, "rev-parse", "HEAD") == second
    _git(repo, "checkout", "-q", "-b", "other", head)
    assert paths.git(repo, "rev-parse", "HEAD") == head


def test_a_detached_head_moving_between_commits_is_followed(repo):
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "two")
    second = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach", first)
    assert paths.git(repo, "rev-parse", "HEAD") == first
    _git(repo, "checkout", "-q", "--detach", second)  # only the HEAD file changes
    assert paths.git(repo, "rev-parse", "HEAD") == second


def test_a_packed_ref_rewritten_without_a_loose_ref_is_followed(repo):
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n")
    _git(repo, "commit", "-qam", "two")
    second = _git(repo, "rev-parse", "HEAD")
    _git(repo, "pack-refs", "--all", "--prune")
    packed = repo / ".git" / "packed-refs"
    assert not (repo / ".git" / "refs" / "heads" / "main").exists()
    assert paths.git(repo, "rev-parse", "HEAD") == second
    packed.write_text(packed.read_text().replace(second, first))  # only packed-refs changes
    assert paths.git(repo, "rev-parse", "HEAD") == first


def test_a_linked_worktree_keeps_its_own_head(repo, monkeypatch):
    wt = repo.parent / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    base = paths.git(wt, "rev-parse", "HEAD")
    assert paths.git(repo, "rev-parse", "HEAD") == base
    (wt / "b.txt").write_text("b\n")
    _git(wt, "add", "b.txt")
    _git(wt, "commit", "-qm", "side")
    moved = paths.git(wt, "rev-parse", "HEAD")
    assert moved != base and moved == _git(wt, "rev-parse", "HEAD")
    assert paths.git(repo, "rev-parse", "HEAD") == base


def test_only_the_two_read_only_queries_are_cached(repo, monkeypatch):
    runs = _git_runs(monkeypatch)
    for _ in range(2):
        paths.git(repo, "status", "--porcelain")
        paths.git(repo, "rev-parse", "--verify", "-q", "HEAD")
        paths.git(repo, "rev-parse", "HEAD", input_text="")
    assert len(runs) == 6
    paths.git(repo, "rev-parse", "HEAD", env={**os.environ})
    paths.git(repo, "rev-parse", "HEAD", env={**os.environ})
    assert len(runs) == 8


def test_a_redirecting_git_environment_bypasses_the_cache(repo, monkeypatch):
    runs = _git_runs(monkeypatch)
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    paths.git(repo, "rev-parse", "HEAD")
    paths.git(repo, "rev-parse", "HEAD")
    assert len(runs) == 2


def test_a_failed_query_is_not_cached(tmp_path, monkeypatch):
    bare = tmp_path / "plain"
    bare.mkdir()
    runs = _git_runs(monkeypatch)
    assert paths.repo_identity(bare) is None
    assert paths.repo_identity(bare) is None
    assert len(runs) == 2
    _git(bare, "init", "-q")
    assert paths.repo_identity(bare) is not None
    with pytest.raises(paths.GitError):
        paths.git(bare, "rev-parse", "HEAD")  # unborn HEAD
    assert paths.git(bare, "rev-parse", "HEAD", check=False) == ""


def test_the_layout_answer_follows_a_repository_made_below_a_cached_directory(repo, monkeypatch):
    sub = repo / "pkg"
    sub.mkdir()
    runs = _git_runs(monkeypatch)
    outer = paths.repo_identity(sub)
    assert outer is not None and outer[0] == repo.resolve()
    assert paths.repo_identity(sub) == outer
    assert len(runs) == 1
    _git(sub, "init", "-q")  # pkg is now a repository of its own
    inner = paths.repo_identity(sub)
    assert inner is not None and inner[0] == sub.resolve() and inner != outer
    assert len(runs) == 2


def test_a_linked_worktree_has_its_own_layout_answer(repo, monkeypatch):
    wt = repo.parent / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    main, linked = paths.repo_identity(repo), paths.repo_identity(wt)
    assert main[0] == repo.resolve() and linked[0] == wt.resolve()
    assert main[1] == linked[1]  # one repository, so one common dir
    runs = _git_runs(monkeypatch)
    assert paths.repo_identity(repo) == main and paths.repo_identity(wt) == linked
    assert runs == []


def test_a_pointer_file_rewritten_in_place_is_noticed(repo, monkeypatch):
    wt = repo.parent / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    pointer = wt / ".git"
    before = paths.repo_identity(wt)
    st = pointer.stat()
    pointer.write_text(pointer.read_text() + "\n\n")  # same inode, new size and mtime
    os.utime(pointer, ns=(st.st_atime_ns, st.st_mtime_ns + 7 * 10**9))
    runs = _git_runs(monkeypatch)
    assert paths.repo_identity(wt) == before
    assert len(runs) == 1


def test_a_symbolic_ref_chain_and_a_bare_git_dir_are_never_cached(repo, tmp_path, monkeypatch):
    runs = _git_runs(monkeypatch)
    _git(repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/alias")
    head = paths.git(repo, "rev-parse", "HEAD")
    assert paths.git(repo, "rev-parse", "HEAD") == head
    assert len([r for r in runs if "rev-parse" in r]) == 2
    bare = repo / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(bare)], check=True, capture_output=True)
    before = len(runs)
    first = paths.git(bare, "rev-parse", "HEAD")
    assert paths.git(bare, "rev-parse", "HEAD") == first
    assert len(runs) == before + 2


def test_rev_parse_with_anything_besides_the_cached_forms_always_runs(repo, monkeypatch):
    runs = _git_runs(monkeypatch)
    for args in (("--show-toplevel", "HEAD"), ("HEAD~0",), ("HEAD", "HEAD"), ("--is-bare-repository",), ()):
        paths.git(repo, "rev-parse", *args, check=False)
        paths.git(repo, "rev-parse", *args, check=False)
    assert len(runs) == 10


def test_a_legacy_disk_entry_without_an_identity_is_trusted_and_a_mismatched_one_is_not(tmp_path, monkeypatch):
    exe = _fake_harness(tmp_path, "twin", "#!/bin/sh\necho 'twin 1.0.0'\n")
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    resolved = exe.resolve()
    entry = {"version": "9.9.9", "at": time.time(), "mtime_ns": resolved.stat().st_mtime_ns, "path": str(resolved),
             "command": ["twin", "--version"]}
    cache = tmp_path / "data" / "harness-versions.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"twin": entry}), encoding="utf-8")
    runs = _count_runs(monkeypatch, lambda argv: argv[-1] == "--version")
    adapter = {"id": "twin", "invocation": {"executable": "twin"}}
    assert adapters.harness_version(adapter) == "9.9.9" and runs == []
    adapters._VERSION_MEMO.clear()
    cache.write_text(json.dumps({"twin": {**entry, "identity": ["content", "0" * 64, 1]}}), encoding="utf-8")
    assert adapters.harness_version(adapter) == "1.0.0" and len(runs) == 1


def test_executable_identity_boundary_and_unreadable_fallback(tmp_path, monkeypatch):
    small = tmp_path / "small"
    small.write_bytes(b"x" * adapters._CONTENT_IDENTITY_MAX_BYTES)
    assert adapters._executable_identity(small, small.stat())[0] == "content"
    large = tmp_path / "large"
    large.write_bytes(b"x" * (adapters._CONTENT_IDENTITY_MAX_BYTES + 1))
    assert adapters._executable_identity(large, large.stat())[0] == "path"

    def unreadable(self):
        raise PermissionError(13, "no read permission")

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert adapters._executable_identity(small, small.stat())[0] == "path"
