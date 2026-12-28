"""Dead writers, restarts, unreachable servers, drivers and secrets."""
from __future__ import annotations

import io
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import pytest

from tests.postgres.conftest import configure
from office import db, hooks, storage
from tests import pg_cluster

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
ENV = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), os.environ.get("PYTHONPATH", "")])}

_WRITER = """
import sys, time
from office import db
path, scope, mode = sys.argv[1], sys.argv[2], sys.argv[3]
con = db.connect(path)
run_id = None if scope == "machine" else scope
if mode == "waiting":
    print("ready", flush=True)
with db.transaction(con, run_id):
    con.execute("INSERT INTO marks VALUES('dead')")
    print("ready", flush=True)
    time.sleep(60)
"""


@pytest.fixture
def con(pg_path, connections):
    con = connections(pg_path)
    con.execute("CREATE TABLE IF NOT EXISTS marks(name TEXT)")
    return con


def writer(path, scope: str, mode: str = "holding") -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", _WRITER, str(path), scope, mode], env=ENV,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    line = proc.stdout.readline()
    assert line == "ready\n", line + proc.stdout.read()
    return proc


def kill(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait(10)
    proc.stdout.close()


@pytest.mark.parametrize("scope", ["run-a", "machine"])
def test_a_killed_writer_commits_nothing_and_frees_its_locks(pg_path, con, scope):
    proc = writer(pg_path, scope)
    try:
        with pytest.raises(db.LockBusy):
            with db.try_transaction(con, 0.3):
                pass
    finally:
        kill(proc)
    started = time.monotonic()
    with db.try_transaction(con, 5.0):
        assert time.monotonic() - started < 1.0
    assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0


def test_a_writer_killed_while_it_waits_frees_what_it_held(pg_path, con, connections):
    """It holds the machine lock shared while it waits for its run, which would block a machine-wide writer."""
    holder = connections(pg_path)
    with db.transaction(holder, "run-a"):
        proc = writer(pg_path, "run-a", "waiting")
        try:
            time.sleep(0.5)  # it is waiting for the run lock now
        finally:
            kill(proc)
        started = time.monotonic()
        while time.monotonic() - started < 3:
            held = holder.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype='advisory' "
                                  "AND pid<>pg_backend_pid()").fetchone()[0]
            if not held:
                break
            time.sleep(0.02)
        assert not held and time.monotonic() - started < 1.0


def test_a_server_restart_gives_a_clear_error_then_reconnects(connections):
    server = pg_cluster.Cluster() if not pg_cluster.unavailable_reason() else pytest.skip("no Postgres")
    try:
        server.start()
        with tempfile.TemporaryDirectory() as home:
            path = configure(Path(home), server.config(server.create_database()))
            con = connections(path)
            con.execute("CREATE TABLE IF NOT EXISTS marks(name TEXT)")
            server.restart()
            with pytest.raises(sqlite3.OperationalError, match="server closed the connection.*run the command again"):
                con.execute("SELECT * FROM marks")
            con.execute("INSERT INTO marks VALUES('after')")  # the same object reconnects
            assert connections(path).execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 1

            with pytest.raises(sqlite3.OperationalError):
                with db.transaction(con, "a"):
                    con.execute("INSERT INTO marks VALUES('lost')")
                    server.restart()
                    with pytest.raises(sqlite3.OperationalError):
                        con.execute("INSERT INTO marks VALUES('still-lost')")
                    with pytest.raises(sqlite3.OperationalError, match="lost"):
                        con.execute("INSERT INTO marks VALUES('never-outside-the-transaction')")
            assert not con.in_transaction
            assert [r[0] for r in con.execute("SELECT name FROM marks")] == ["after"]

            server.stop()
            with pytest.raises(sqlite3.OperationalError, match="unable to open database: cannot connect"):
                db.connect(path)
            server.start()
            assert connections(path).execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 1
    finally:
        server.destroy()


@pytest.fixture
def silent_server():
    """A socket that accepts and never answers, as a wedged server does."""
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("unix sockets only")
    with tempfile.TemporaryDirectory(prefix="opg-", dir="/tmp") as directory:
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(Path(directory) / ".s.PGSQL.5432"))
        server.listen()
        yield {"backend": "postgres", "host": directory, "database": "office", "role": "office"}
        server.close()


@pytest.mark.parametrize("budget", [0.0, 1.0])
def test_the_connect_budget_holds(tmp_path, silent_server, budget):
    pytest.importorskip("psycopg")
    path = configure(tmp_path / "pg", silent_server)
    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="no answer from Postgres"):
        db.connect(path, busy_timeout=budget)
    assert time.monotonic() - started < max(budget, 0.5) + 0.5


@pytest.mark.parametrize("server", ["gone", "silent"])
def test_a_hook_fails_open(tmp_path, monkeypatch, silent_server, server):
    pytest.importorskip("psycopg")
    config = silent_server if server == "silent" else {**silent_server, "host": str(tmp_path / "nowhere")}
    configure(Path(os.environ["OFFICE_DATA_HOME"]), config)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".office" / "active").mkdir(parents=True)
    (repo / ".office" / "active" / "run-1").write_text("executing\t")
    monkeypatch.setenv("OFFICE_DISPATCH_ID", "D1")
    monkeypatch.setenv("OFFICE_RUN_ID", "run-1")
    tried, connect = [], db.connect

    def spy(*args, **kwargs):
        try:
            return connect(*args, **kwargs)
        except BaseException as exc:
            tried.append(exc)
            raise

    monkeypatch.setattr(db, "connect", spy)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": str(repo), "session_id": "s"})))
    started = time.monotonic()
    assert hooks.main(["prompt.submit"]) == 0
    assert time.monotonic() - started < hooks.PROMPT_HOOK_WALL_CLOCK_SECONDS + 1
    assert [type(e) for e in tried] == [sqlite3.OperationalError]


def run_python(code: str, *args: str, **env) -> str:
    proc = subprocess.run([sys.executable, "-c", code, *args], env={**ENV, **env}, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout.strip()


def test_psycopg_is_imported_only_to_connect_to_postgres(tmp_path):
    sqlite_path = configure(tmp_path / "lite", {"backend": "sqlite"})
    pg = configure(tmp_path / "pg", {"backend": "postgres", "host": "localhost", "database": "o", "role": "o"})
    code = ("import sys; from office import db, storage; db.connect(sys.argv[1]); "
            "print(storage.active(sys.argv[2]).name, 'psycopg' in sys.modules)")
    assert run_python(code, str(sqlite_path), str(pg)) == "postgres False"


def test_a_missing_psycopg_is_named(tmp_path, monkeypatch):
    path = configure(tmp_path / "pg", {"backend": "postgres", "host": "localhost", "database": "o", "role": "o"})
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(storage.StorageError, match="psycopg cannot be imported"):
        db.connect(path)


def test_the_dependency_marker_names_the_platforms_with_wheels():
    markers = pytest.importorskip("packaging.requirements")
    dependencies = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    requirement = next(markers.Requirement(d) for d in dependencies if d.startswith("psycopg"))
    assert requirement.extras == {"binary"}

    def installs(sys_platform, machine, implementation="CPython", python="3.12"):
        return requirement.marker.evaluate({"sys_platform": sys_platform, "platform_machine": machine,
                                            "platform_python_implementation": implementation, "python_version": python})

    for platform in [("darwin", "arm64"), ("darwin", "x86_64"), ("linux", "x86_64"), ("linux", "aarch64"),
                     ("win32", "AMD64")]:
        assert installs(*platform), platform
    for platform in [("win32", "ARM64"), ("win32", "x86"), ("linux", "armv7l"), ("linux", "i686"), ("freebsd14", "amd64")]:
        assert not installs(*platform), platform
    assert not installs("linux", "x86_64", "PyPy")
    assert not installs("linux", "x86_64", python="3.16")


@pytest.mark.parametrize("change,why", [
    ({"password": "hunter2"}, "a password belongs in ~/.pgpass"),
    ({"dsn": "postgresql://office:hunter2@localhost/office"}, "keys postgres does not take"),
    ({"host": "db.example.com"}, "neither loopback nor a local socket"),
    ({"host": "10.0.0.5"}, "neither loopback"),
    ({"host": "0.0.0.0"}, "neither loopback"),
    ({"host": "localhost,db.example.com"}, "neither loopback"),
    ({"host": "/tmp/s,db.example.com"}, "neither loopback"),
    ({"host": "office:hunter2@localhost"}, "neither loopback"),
    ({"database": "host=db.example.com password=hunter2"}, "not a plain Postgres name"),
    ({"database": "postgresql://office:hunter2@db.example.com/x"}, "not a plain Postgres name"),
    ({"role": 5}, "not a plain Postgres name"),
    ({"port": "5432"}, "not a number"),
    ({"host": ""}, "does not have: host"),
])
def test_a_config_that_holds_a_secret_or_leaves_the_machine_is_refused(tmp_path, change, why):
    config = {"backend": "postgres", "host": "localhost", "database": "office", "role": "office", **change}
    path = configure(tmp_path / "pg", config)
    with pytest.raises(storage.StorageError, match=why) as caught:
        storage.active(path)
    assert "hunter2" not in str(caught.value) + str(caught.value.next_step)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.8.8.8", "::1", "/var/run/postgresql"])
def test_loopback_and_socket_directories_are_accepted(tmp_path, host):
    path = configure(tmp_path / "pg", {"backend": "postgres", "host": host, "database": "o", "role": "o"})
    assert storage.active(path).config == {"host": host, "port": 5432, "database": "o", "role": "o"}


def test_an_environment_password_reaches_no_error_or_file(cluster, tmp_path, monkeypatch):
    path = configure(tmp_path / "pg", cluster.config(cluster.create_database()))
    bad = configure(tmp_path / "bad", {**cluster.config("no_such_database")})
    monkeypatch.setenv("PGPASSWORD", "hunter2-from-env")
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.9")  # must not redirect the connection
    db.connect(path).close()
    with pytest.raises(sqlite3.OperationalError) as caught:
        db.connect(bad)
    assert "hunter2" not in str(caught.value)
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert b"hunter2" not in file.read_bytes(), file


def test_a_database_that_does_not_exist_is_reported_missing(cluster, tmp_path):
    from office import db_lock
    path = configure(tmp_path / "pg", cluster.config("no_such_database"))
    assert db_lock.probe(path) == "missing"


@pytest.mark.parametrize("required,outcome", [("", "skipped"), ("1", "failed")])
def test_the_harness_without_server_binaries(tmp_path, required, outcome):
    env = {"OFFICE_PG_BIN": str(tmp_path), "OFFICE_REQUIRE_POSTGRES": required}
    command = [sys.executable, "-m", "pytest", "-q", "-rsfE", "--all", "-p", "no:cacheprovider",
               "tests/postgres/test_schema.py::test_a_budgeted_connection_leaves_the_migration_to_the_next_open"]
    proc = subprocess.run(command, cwd=ROOT, env={**ENV, **env}, capture_output=True, text=True, timeout=120)
    assert "no Postgres server binaries" in proc.stdout, proc.stdout
    assert f"1 {outcome}" in proc.stdout or (required and "1 error" in proc.stdout), proc.stdout
    assert (proc.returncode == 0) == (not required)
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rs", "--all", "-p", "no:cacheprovider",
                           "--backend", "postgres", "tests/test_db_connect.py"],
                          cwd=ROOT, env={**ENV, **env}, capture_output=True, text=True, timeout=120)
    assert "--backend postgres" in proc.stdout + proc.stderr
    assert (proc.returncode == 0) == (not required)


_OWNER_SCRIPT = """
import sys, time
sys.path.insert(0, sys.argv[1])
from tests import pg_cluster
server = pg_cluster.Cluster()
server.start()
print(server.root, (server.data / "postmaster.pid").read_text().split()[0], flush=True)
time.sleep(600)
"""


def _owned_server():
    if reason := pg_cluster.unavailable_reason():
        pytest.skip(reason)
    owner = subprocess.Popen([sys.executable, "-c", _OWNER_SCRIPT, str(ROOT)], stdout=subprocess.PIPE, text=True)
    root, pid = owner.stdout.readline().rsplit(" ", 1)
    return owner, Path(root), int(pid)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _gone(pid: int, root: Path, seconds: float = 30) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid) and not root.exists():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGKILL", "SIGTERM"])
def test_1745_a_killed_test_process_leaves_no_server_and_no_other_server_is_touched(name):
    owner, root, pid = _owned_server()
    other, other_root, other_pid = _owned_server()
    try:
        assert _alive(pid) and _alive(other_pid)
        owner.send_signal(getattr(signal, name))
        owner.wait(timeout=30)
        assert _gone(pid, root), f"server {pid} outlived its test process"
        assert _alive(other_pid) and other_root.is_dir(), "a server whose owner lives is left alone"
    finally:
        for process in (owner, other):
            process.kill()
            process.wait(timeout=30)
            process.stdout.close()
    assert _gone(other_pid, other_root)


@pytest.mark.parametrize("stops", [True, False])
def test_1745_a_server_that_does_not_stop_at_exit_is_left_to_the_guard(tmp_path, stops):
    root = tmp_path / "opg-x"
    root.mkdir()
    seen = []

    class Lifeline:
        stdin = property(lambda self: self)

        def close(self):
            seen.append(root.is_dir())  # the guard starts here and finds its token only while the directory is there

        def wait(self, timeout):
            seen.append("waited")

    cluster = object.__new__(pg_cluster.Cluster)
    cluster.root, cluster.running, cluster._guard = root, True, Lifeline()

    def stop(mode):
        if not stops:
            raise RuntimeError("pg_ctl failed")
        cluster.running = False

    cluster.stop = stop
    if stops:
        cluster.destroy()
    else:
        with pytest.raises(RuntimeError):
            cluster.destroy()
    assert seen == [not stops, "waited"]


def test_1745_a_server_that_may_still_run_keeps_its_directory(tmp_path, monkeypatch):
    """Windows has no `ps`: when pg_ctl fails there, nothing says the server is gone, and nothing is killed on a guess."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "postmaster.pid").write_text(f"{os.getpid()}\n{data}\n")
    monkeypatch.setattr(pg_cluster, "_serves", lambda pid, data: (_ for _ in ()).throw(FileNotFoundError("ps")))
    monkeypatch.setattr(pg_cluster.os, "kill", lambda *a: pytest.fail("killed on a guess"))
    assert not pg_cluster._kill_server(data)
    (data / "postmaster.pid").unlink()
    assert pg_cluster._kill_server(data), "a server removes its pid file when it ends"


def test_1745_the_guard_leaves_a_directory_without_its_own_token_alone(tmp_path):
    """An old server, or one of another run, never carries this guard's token."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "postmaster.pid").write_text("1\n")
    called = tmp_path / "called"
    pg_ctl = tmp_path / "pg_ctl"
    pg_ctl.write_text(f"#!/bin/sh\ntouch '{called}'\n")
    pg_ctl.chmod(0o755)
    for marker in (None, "someone else's token"):
        if marker:
            (tmp_path / pg_cluster._OWNER).write_text(marker)
        subprocess.run([sys.executable, "-I", pg_cluster.__file__, "--guard", str(tmp_path), "my-token", str(pg_ctl)],
                       stdin=subprocess.DEVNULL, timeout=30, check=True)
        assert data.is_dir() and not called.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("reused", [False, True], ids=["its own server", "a reused pid"])
def test_1745_a_server_that_pg_ctl_cannot_stop_is_ended_only_while_the_pid_is_its_own(tmp_path, reused):
    root = tmp_path / "opg-x"
    (root / "data").mkdir(parents=True)
    (root / pg_cluster._OWNER).write_text("my-token")
    # The data directory in its command line is what tells the server from a program that got its number later.
    server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "-D", str(root / "data") + ("base" if reused else "")])
    (root / "data" / "postmaster.pid").write_text(f"{server.pid}\n{root / 'data'}\n")
    pg_ctl = tmp_path / "pg_ctl"
    pg_ctl.write_text("#!/bin/sh\nexit 1\n")
    pg_ctl.chmod(0o755)
    subprocess.run([sys.executable, "-I", pg_cluster.__file__, "--guard", str(root), "my-token", str(pg_ctl)],
                   stdin=subprocess.DEVNULL, timeout=30, check=True)
    try:
        assert not root.exists()
        if reused:
            assert server.poll() is None, "a program that only has the old number is left alone"
        else:
            assert server.wait(timeout=10) == -signal.SIGKILL
    finally:
        server.kill()
        server.wait(timeout=10)
