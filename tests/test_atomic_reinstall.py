"""#1679: reinstalling Office never leaves the `office` entry point missing, and hooks fail soft while it is."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the atomic swap and the hook guard are POSIX only")


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A PATH bin dir whose `office` links to an old install, an Office data dir and a fake uv."""
    data = tmp_path / "data"
    monkeypatch.setenv("OFFICE_DATA_HOME", str(data))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    old = _script(tmp_path / "old" / "office", 'echo old-office "$@"')
    entry = bindir / "office"
    os.symlink(old, entry)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    log = tmp_path / "uv.log"
    # The fake uv records what `office` on PATH runs while the build is in progress, then writes the new entry point.
    uv = _script(tmp_path / "uvbin" / "uv", f'''
echo "argv: $*" >> {log}
echo "during: $(office --version 2>&1)" >> {log}
echo "tooldir: $UV_TOOL_DIR bindir: $UV_TOOL_BIN_DIR" >> {log}
[ "$FAKE_UV_FAIL" = 1 ] && exit 7
mkdir -p "$UV_TOOL_BIN_DIR"
if [ "$FAKE_NEW_BROKEN" = 1 ]; then
  printf '#!/bin/sh\necho broken >&2\nexit 3\n' > "$UV_TOOL_BIN_DIR/office"
else
  printf '#!/bin/sh\necho new-office "$@"\n' > "$UV_TOOL_BIN_DIR/office"
fi
chmod +x "$UV_TOOL_BIN_DIR/office"
''')
    return {"data": data, "entry": entry, "old": old, "uv": str(uv), "log": log}


def _run_office(entry: Path) -> str:
    return subprocess.run([str(entry), "--version"], capture_output=True, text=True).stdout.strip()


def test_swap_builds_elsewhere_verifies_then_renames(host, monkeypatch):
    from office import self_update
    monkeypatch.setattr(self_update, "_protected_roots", lambda: set())
    root, entry, pruned = self_update.atomic_install(host["uv"], "auto-office @ file:///src")
    assert entry == host["entry"]
    log = host["log"].read_text()
    assert "during: old-office --version" in log  # the old install answered throughout the build
    assert f"tooldir: {root / 'tools'} bindir: {root / 'bin'}" in log
    assert "--force" not in log  # nothing is deleted in place
    assert root.parent == self_update.install_roots()
    assert not entry.is_symlink() and self_update.launcher_target(entry) == root / "bin" / "office"
    assert f"{self_update.TARGET_PREFIX}{root / 'bin' / 'office'}" in entry.read_text().splitlines()
    assert _run_office(entry) == "new-office --version"
    assert pruned == []


def test_failed_build_leaves_the_live_install_untouched(host, monkeypatch):
    from office import self_update
    monkeypatch.setenv("FAKE_UV_FAIL", "1")
    with pytest.raises(self_update.InstallFailed, match="exit 7"):
        self_update.atomic_install(host["uv"], "spec")
    assert os.readlink(host["entry"]) == str(host["old"])
    assert _run_office(host["entry"]) == "old-office --version"
    assert list(self_update.install_roots().iterdir()) == []  # the half-built root is removed


def test_failed_verification_leaves_the_live_install_untouched(host, monkeypatch):
    from office import self_update
    monkeypatch.setenv("FAKE_NEW_BROKEN", "1")
    with pytest.raises(self_update.InstallFailed, match="office --version"):
        self_update.atomic_install(host["uv"], "spec")
    assert os.readlink(host["entry"]) == str(host["old"])
    assert list(self_update.install_roots().iterdir()) == []


def test_prune_keeps_the_new_the_previous_and_registered_roots(host, monkeypatch):
    from office import self_update
    roots = self_update.install_roots()
    stale, previous, registered = (roots / name for name in ("20260101000000-1", "20260102000000-1", "20260103000000-1"))
    for r in (stale, previous, registered):
        _script(r / "bin" / "office", 'echo older "$@"')
    self_update._swap(host["entry"], previous / "bin" / "office")  # the live install came from an earlier update
    monkeypatch.setattr(self_update, "_protected_roots", lambda: {registered})
    root, _, pruned = self_update.atomic_install(host["uv"], "spec")
    assert pruned == [stale]
    assert sorted(p.name for p in roots.iterdir()) == sorted([previous.name, registered.name, root.name])


def test_protected_roots_follow_the_runtime_registry(host, monkeypatch):
    from office import frontdoor, self_update
    root = self_update.install_roots() / "20260101000000-9"
    exe = root / "tools" / "auto-office" / "bin" / "python"
    monkeypatch.setattr(frontdoor, "installed_lines", lambda: ["3.49"])
    monkeypatch.setattr(frontdoor, "newest_on_line", lambda line: {"argv": [str(exe), "-m", "office"]})
    assert self_update._protected_roots() == {root}


def test_entry_point_never_disappears_during_swaps(host):
    from office import self_update
    targets = [host["old"], _script(host["entry"].parent.parent / "other" / "office", "echo other")]
    self_update._swap(host["entry"], targets[1])  # later updates replace a launcher file, not uv's symlink
    stop = threading.Event()
    missing = []

    def watch():
        while not stop.is_set():
            try:
                os.stat(host["entry"])  # follows the entry the way exec does
            except OSError as exc:
                missing.append(exc.errno)

    t = threading.Thread(target=watch)
    t.start()
    try:
        for i in range(300):  # ends on targets[1]
            self_update._swap(host["entry"], targets[i % 2])
    finally:
        stop.set()
        t.join()
    assert missing == []
    assert not [p for p in host["entry"].parent.iterdir() if p.name.endswith(".tmp")]
    assert _run_office(host["entry"]) == "other"


def test_update_uses_the_atomic_path_and_runs_install_from_the_new_entry(host, monkeypatch):
    from office import self_update
    calls = []
    monkeypatch.setattr(self_update, "_source_checkout", lambda: None)
    monkeypatch.setattr(self_update.shutil, "which", lambda name: host["uv"] if name == "uv" else None)
    monkeypatch.setattr(self_update, "atomic_install",
                        lambda uv, spec, editable=False: (calls.append(("build", spec, editable))
                                                          or (Path("/r"), host["entry"], [])))
    monkeypatch.setattr(self_update, "_run", lambda argv, cwd=None: calls.append(tuple(argv)))
    res = self_update.update()
    assert res.exit_code == 0
    assert calls[0][0] == "build" and calls[0][1].endswith(self_update.GITHUB_SPEC)
    assert calls[1:] == [(str(host["entry"]), "install"), (str(host["entry"]), "doctor")]


def test_update_reports_a_failed_build_without_touching_the_install(host, monkeypatch):
    from office import self_update
    monkeypatch.setattr(self_update, "_source_checkout", lambda: None)
    monkeypatch.setattr(self_update.shutil, "which", lambda name: host["uv"] if name == "uv" else None)

    def boom(uv, spec, editable=False):
        raise self_update.InstallFailed("uv could not build the new install (exit 7)")
    monkeypatch.setattr(self_update, "atomic_install", boom)
    ran = []
    monkeypatch.setattr(self_update, "_run", lambda argv, cwd=None: ran.append(argv))
    res = self_update.update()
    assert res.exit_code == 1 and ran == []
    assert any("unchanged" in line for line in res.lines) and res.next


def test_update_no_pull_skips_the_checkout_pull(host, monkeypatch, tmp_path):
    from office import self_update
    src = tmp_path / "checkout"
    monkeypatch.setattr(self_update, "_source_checkout", lambda: src)
    monkeypatch.setattr(self_update.shutil, "which", lambda name: host["uv"] if name == "uv" else None)
    git = []
    real_run = subprocess.run
    monkeypatch.setattr(self_update.subprocess, "run",
                        lambda argv, *a, **k: git.append(argv) or real_run(["true"]))
    monkeypatch.setattr(self_update, "_atomic_update", lambda uv, source, origin: self_update.Result(lines=[origin]))
    res = self_update.update(pull=False)
    assert git == [] and "no pull" in res.lines[0]


# ---------------------------------------------------------------- hook guard

def _sh(command: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, input="{}")


def test_hook_guard_passes_exit_codes_and_output_through(tmp_path):
    from office import install
    exe = _script(tmp_path / "bin dir" / "office", 'echo "ran $*"; exit "${FAKE_RC:-0}"')
    cmd = install.hook_command(str(exe), "turn.stop", "claude")
    ok = _sh(cmd)
    assert ok.returncode == 0 and ok.stdout.strip() == "ran hook turn.stop --harness claude --office-managed"
    rewake = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env={**os.environ, "FAKE_RC": "2"})
    assert rewake.returncode == 2  # Claude's asyncRewake code survives the guard


def test_hook_guard_fails_soft_with_one_line_when_office_is_missing(tmp_path):
    from office import install
    exe = tmp_path / "gone" / "office"
    res = _sh(install.hook_command(str(exe), "prompt.submit", "claude"))
    assert res.returncode == 0 and res.stdout == ""
    lines = res.stderr.strip().splitlines()
    assert len(lines) == 1 and str(exe) in lines[0] and "reinstalled" in lines[0]


def test_guarded_entries_stay_recognised(tmp_path):
    from office import install
    exe = "/opt/my office/bin/office"
    entry = install._entry("claude", "prompt.submit", exe)
    cmd = entry["hooks"][0]["command"]
    assert cmd.startswith(install.GUARD_PREFIX) and install.MARKER in cmd
    assert install._is_managed(entry, "prompt.submit") and not install._is_managed(entry, "turn.stop")
    assert install.hook_executable_of(cmd) == exe
    assert install.hook_executable_of(f"{exe} hook tool.pre --harness claude {install.MARKER}") == "/opt/my office/bin/office"


def test_old_bare_hook_commands_are_stale_and_get_replaced(tmp_path, monkeypatch):
    from office import install
    monkeypatch.setenv("HOME", str(tmp_path))
    exe = str(_script(tmp_path / "bin" / "office", "exit 0"))
    monkeypatch.setattr(install, "office_command", lambda: exe)
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    bare = {"hooks": [{"type": "command", "command": f"{exe} hook prompt.submit --harness claude {install.MARKER}",
                       "timeout": 5}]}
    settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [bare]}}))
    items = {i["id"]: i["state"] for i in install.integration_status("claude")["items"]}
    assert items["prompt.submit"] == "stale"
    want = install._entry("claude", "prompt.submit", exe)
    assert "replace" in next(i["change"] for i in install.integration_status("claude")["items"] if i["id"] == "prompt.submit")
    assert want["hooks"][0]["command"].startswith(install.GUARD_PREFIX)


def test_skill_origin_check_follows_the_launcher_without_readlink(host, tmp_path):
    from office import self_update
    text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text(encoding="utf-8")
    start = text.index("inspect its origin with `") + len("inspect its origin with `")
    snippet = text[start:text.index('"$E/bin/python" -c', start)]
    assert "readlink" not in snippet  # older macOS/BSD readlink has no -f
    root = self_update.install_roots() / "20260101000000-1"
    tool_env = root / "tools" / "auto-office"
    _script(tool_env / "bin" / "python", 'echo "python $*"')
    (tool_env / "uv-receipt.toml").write_text("")
    _script(root / "bin" / "office", "echo new")
    entry = tmp_path / "bin" / "office"
    self_update._swap(entry, root / "bin" / "office")
    res = subprocess.run(["/bin/sh", "-c", snippet + '"$E/bin/python" checked'], capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{entry.parent}{os.pathsep}/usr/bin{os.pathsep}/bin"})
    assert res.returncode == 0 and res.stdout.strip() == "python checked", res.stderr


# ---------------------------------------------------------------- update with pull (review F3)

def _git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A checkout with an upstream one commit ahead. Returns (checkout, its HEAD, the upstream commit)."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git("init", "-q", "-b", "main", cwd=upstream)
    (upstream / "f").write_text("1")
    git("add", "f", cwd=upstream)
    git("commit", "-qm", "one", cwd=upstream)
    checkout = tmp_path / "checkout"
    git("clone", "-q", str(upstream), str(checkout), cwd=tmp_path)
    (upstream / "f").write_text("2")
    git("commit", "-qam", "two", cwd=upstream)
    return checkout, git("rev-parse", "HEAD", cwd=checkout), git("rev-parse", "HEAD", cwd=upstream)


def _head(checkout: Path) -> str:
    return subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def _worktrees(checkout: Path) -> int:
    out = subprocess.run(["git", "-C", str(checkout), "worktree", "list"], capture_output=True, text=True).stdout
    return len(out.strip().splitlines())


@pytest.fixture
def pulling(host, monkeypatch, tmp_path):
    from office import self_update
    checkout, old, new = _git_repo(tmp_path)
    monkeypatch.setattr(self_update, "_protected_roots", lambda: set())
    monkeypatch.setattr(self_update, "_run", lambda argv, cwd=None: None)
    return checkout, old, new


def test_editable_update_leaves_the_checkout_alone_when_the_candidate_fails(host, pulling, monkeypatch):
    from office import self_update
    checkout, old, _ = pulling
    monkeypatch.setattr(self_update, "_editable_install", lambda: True)
    monkeypatch.setenv("FAKE_UV_FAIL", "1")
    res = self_update._atomic_update(host["uv"], checkout, "origin", pull=True)
    assert res.exit_code == 1 and "checkout and the installed office are unchanged" in res.lines[1]
    assert _head(checkout) == old  # the editable install still imports the code it started with
    assert os.readlink(host["entry"]) == str(host["old"])
    argvs = [line for line in host["log"].read_text().splitlines() if line.startswith("argv:")]
    assert len(argvs) == 1 and "update-candidates" in argvs[0]  # only the candidate was built
    assert _worktrees(checkout) == 1 and list((host["data"] / "update-candidates").iterdir()) == []
    assert list(self_update.install_roots().iterdir()) == []


def test_editable_update_builds_the_candidate_then_moves_the_checkout(host, pulling, monkeypatch):
    from office import self_update
    checkout, _, new = pulling
    monkeypatch.setattr(self_update, "_editable_install", lambda: True)
    res = self_update._atomic_update(host["uv"], checkout, "origin", pull=True)
    assert res.exit_code == 0, res.lines
    assert _head(checkout) == new
    argvs = [line for line in host["log"].read_text().splitlines() if line.startswith("argv:")]
    assert len(argvs) == 2 and "update-candidates" in argvs[0] and f"--editable {checkout}" in argvs[1]
    assert _worktrees(checkout) == 1
    assert len(list(self_update.install_roots().iterdir())) == 1  # the candidate's root is gone, the live one stays


def test_failed_build_after_the_pull_puts_the_checkout_back(host, pulling, monkeypatch):
    from office import self_update
    checkout, old, _ = pulling
    monkeypatch.setattr(self_update, "_editable_install", lambda: False)
    monkeypatch.setenv("FAKE_UV_FAIL", "1")
    res = self_update._atomic_update(host["uv"], checkout, "origin", pull=True)
    assert res.exit_code == 1 and "unchanged" in res.lines[1] and f"back at {old[:12]}" in res.lines[2]
    assert _head(checkout) == old
    assert os.readlink(host["entry"]) == str(host["old"])


def test_update_with_nothing_new_builds_without_moving_the_checkout(host, pulling, monkeypatch):
    from office import self_update
    checkout, _, new = pulling
    subprocess.run(["git", "-C", str(checkout), "pull", "-q", "--ff-only"], check=True)
    monkeypatch.setattr(self_update, "_editable_install", lambda: True)
    res = self_update._atomic_update(host["uv"], checkout, "origin", pull=True)
    assert res.exit_code == 0 and _head(checkout) == new
    assert "update-candidates" not in host["log"].read_text()  # no candidate build when nothing changed


def test_update_routes_the_pull_through_the_atomic_path(host, monkeypatch, tmp_path):
    from office import self_update
    checkout, old, _ = _git_repo(tmp_path)
    monkeypatch.setattr(self_update, "_source_checkout", lambda: checkout)
    monkeypatch.setattr(self_update.shutil, "which", lambda name: host["uv"] if name == "uv" else None)
    seen = []
    monkeypatch.setattr(self_update, "_atomic_update",
                        lambda uv, source, origin, pull=False: seen.append(pull) or self_update.Result(lines=[origin]))
    self_update.update()
    assert seen == [True] and _head(checkout) == old  # update() itself no longer pulls first


def test_concurrent_updates_take_turns_and_never_prune_a_live_target(host, monkeypatch, tmp_path):
    from office import self_update
    monkeypatch.setattr(self_update, "_protected_roots", lambda: set())
    log = tmp_path / "turns.log"
    uv = _script(tmp_path / "slowuv" / "uv", f'''
echo "start" >> {log}
sleep 0.3
mkdir -p "$UV_TOOL_BIN_DIR"
printf '#!/bin/sh\necho new-office "$@"\n' > "$UV_TOOL_BIN_DIR/office"
chmod +x "$UV_TOOL_BIN_DIR/office"
echo "end" >> {log}
''')
    errors = []

    def one():
        try:
            self_update.atomic_install(str(uv), "spec")
        except Exception as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)
    threads = [threading.Thread(target=one) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert log.read_text().split() == ["start", "end"] * 3  # one build at a time
    target = self_update.launcher_target(host["entry"])
    assert target.exists() and _run_office(host["entry"]) == "new-office --version"


def test_1803_prune_keeps_a_root_a_process_still_runs_from(host, monkeypatch):
    from office import self_update
    roots = self_update.install_roots()
    used, idle = roots / "20260101000000-used", roots / "20260102000000-idle"
    for r in (used, idle):
        (r / "bin").mkdir(parents=True)
    os.symlink("/bin/sleep", used / "bin" / "sleeper")
    monkeypatch.setattr(self_update, "_protected_roots", lambda: set())
    process = subprocess.Popen([str(used / "bin" / "sleeper"), "60"])
    try:
        assert self_update._prune(set()) == [idle] and used.is_dir()
    finally:
        process.kill()
        process.wait()
    monkeypatch.setattr(self_update, "_running_roots", lambda base: None)
    assert self_update._prune(set()) == [] and used.is_dir(), "without a process list nothing is removed"
    monkeypatch.undo()


def test_1803_the_replaced_install_is_recorded_before_the_swap_and_counts_only_after_it(host, monkeypatch):
    from office import self_update
    monkeypatch.setattr(self_update, "_protected_roots", lambda: set())
    old_python = str(host["old"].parent / "python")
    swap, seen = self_update._swap, []

    def checked(entry, target):
        seen.append(json.loads(self_update.current_path().read_text())["office"] == str(target))
        assert self_update.replaced_by(old_python) is None, "the entry point still runs the old install"
        swap(entry, target)

    monkeypatch.setattr(self_update, "_swap", checked)
    root, _, _ = self_update.atomic_install(host["uv"], "spec")
    assert seen == [True]
    assert self_update.replaced_by(old_python) == str(Path(os.path.realpath(root / "bin" / "office")).with_name("python"))
