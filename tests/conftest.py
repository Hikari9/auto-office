"""Shared pytest setup.

Tests outside tests/v31 exercise the helper scripts under scripts/ (hooks, monitor, reports).
"""
import contextlib
import json
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest
import yaml
from hypothesis import HealthCheck, settings

from tests import pg_cluster, pg_exclusions

# Subprocesses spawned by tests resolve `python3` through PATH. Put the interpreter running pytest first
# so they get its dependencies (jsonschema, ...) even when the invoking shell has not activated the venv.
_INTERPRETER_DIR = str(Path(sys.executable).parent)
_path_entries = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
if _path_entries[:1] != [_INTERPRETER_DIR]:
    os.environ["PATH"] = os.pathsep.join([_INTERPRETER_DIR, *_path_entries])

if sys.platform == "win32":
    # Tests script fake harnesses, hooks and tools as `#!` files marked executable. Windows runs neither
    # shebangs nor extensionless files, so `chmod +x` on such a file also writes a sibling `<name>.exe`
    # launcher (`shutil.which` and CreateProcess both find it). See tests/_win_shebang.py.
    from tests import _win_shebang  # noqa: E402
    _win_shebang.install()
    # Office runs in Python's UTF-8 mode on Windows (office/__main__.py). Every Office process a test starts, and
    # the pytest-xdist workers (started after this), inherit it; run `python -X utf8 -m pytest` without `-n`.
    os.environ["PYTHONUTF8"] = "1"
    # Git for Windows' system config turns on core.autocrlf, which rewrites line endings in the byte-exact repos the
    # tests build. Every git the tests run gets git's POSIX default instead.
    os.environ.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf", "GIT_CONFIG_VALUE_0": "false"})

# Property tests must be reproducible: `derandomize` fixes the example sequence per test, and no
# example database means a laptop run and a hook run see the same inputs. A failure still prints
# `@reproduce_failure` (print_blob), and a shrunk counterexample worth keeping belongs in an
# `@example(...)` next to the property. `HYPOTHESIS_PROFILE=explore` randomises and widens the
# search for a one-off hunt; the gate never uses it.
_PROPERTY_SETTINGS = dict(deadline=None, print_blob=True, database=None,
                          suppress_health_check=[HealthCheck.function_scoped_fixture])
settings.register_profile("office", max_examples=100, derandomize=True, **_PROPERTY_SETTINGS)
settings.register_profile("explore", max_examples=1000, derandomize=False, **_PROPERTY_SETTINGS)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "office"))

_SCRUBBED_PREFIXES = ("OFFICE_", "HERDR_", "AUTO_OFFICE_")

# The host's own Hermes, resolved before any test edits PATH. Under a test's isolated HOME,
# "hermes auth list" can hang to its 20 s timeout on every routing call that asks for providers.
_HOST_HERMES = shutil.which("hermes")


@pytest.fixture(scope="session")
def _empty_office_user_config(tmp_path_factory):
    """Keep the invoking user's routing preferences out of test configuration."""
    path = tmp_path_factory.mktemp("office-user-config") / "config.yaml"
    path.write_text("", encoding="utf-8")
    return path


@pytest.fixture(scope="session", autouse=True)
def _libyaml_safe_load():
    """Parse YAML with libyaml for the whole session.

    Office loads the catalog, config and adapter YAML many times per command, and
    pure-Python PyYAML made that most of every `office start`. The C loader
    returns identical data.
    """
    if not getattr(yaml, "__with_libyaml__", False):
        yield
        return
    original = yaml.safe_load
    yaml.safe_load = lambda stream: yaml.load(stream, Loader=yaml.CSafeLoader)
    try:
        yield
    finally:
        yaml.safe_load = original


@pytest.fixture(scope="session", autouse=True)
def _no_host_hermes(tmp_path_factory):
    """Never run the host's real Hermes CLI in process: every probe of it reads as failed.

    Both the live `auth list` and the refresh of the stored result go through `_probe`. A fake hermes a test
    puts on PATH, or passes explicitly, still runs. The stored result lives in `hermes_access.state_dir()`: where that
    is the host's own state home (no test set OFFICE_STATE_HOME), it is a session temp directory instead, so a root
    test neither reads the host's result nor writes a probe into it.
    """
    from office import hermes_access, paths
    original = hermes_access._probe
    real_state_dir = hermes_access.state_dir
    host_state = paths.state_home()
    session_state = tmp_path_factory.mktemp("hermes-state")

    def guarded(exe):
        if _HOST_HERMES and os.path.realpath(exe) == os.path.realpath(_HOST_HERMES):
            return "error", None
        return original(exe)

    def isolated_state_dir():
        current = real_state_dir()
        return session_state if current == host_state else current

    hermes_access._probe = guarded
    hermes_access.state_dir = isolated_state_dir
    try:
        yield
    finally:
        hermes_access._probe = original
        hermes_access.state_dir = real_state_dir


@pytest.fixture(autouse=True)
def _no_process_inside_a_write_transaction():
    """See tests/txn_guard.py. The test fails even when the code under test swallows errors."""
    from office import paths
    from tests import txn_guard
    txn_guard.install()
    txn_guard.violations.clear()
    paths._COMMIT_CACHE.clear()  # an answer an earlier test left would hide the git call this one should be caught making
    yield
    found, txn_guard.violations[:] = sorted(set(txn_guard.violations)), []
    assert not found, "started inside a runs.db write transaction (compute it first):\n" + "\n".join(found)


@pytest.fixture(autouse=True)
def _clean_office_identity(request, monkeypatch, _empty_office_user_config):
    """Start every test with no Office/herdr identity from the launching shell.

    A test run started by an Office worker inherits OFFICE_RUN_ID and friends,
    which make hooks and helpers resolve that run instead of the test's own.
    User configuration is isolated too; individual tests can still override it.
    """
    for key in [k for k in os.environ if k.startswith(_SCRUBBED_PREFIXES)]:
        monkeypatch.delenv(key)
    # `office.discovery` remembers the process table's answer per parent pid; a test that fakes `ps` starts clean.
    if "office.discovery" in sys.modules:
        sys.modules["office.discovery"].clear_process_key_cache()
    monkeypatch.setenv("OFFICE_USER_CONFIG", str(_empty_office_user_config))
    if "v31" not in Path(str(request.fspath)).parts:
        monkeypatch.setenv("OFFICE_PINNED_LEGACY", "1")
    yield


# `--backend postgres` runs the suite on a throwaway cluster (tests/pg_cluster.py): every runs.db under this
# session's temp directory gets a storage.json naming its own database, so subprocesses follow. A test that
# writes its own storage.json keeps it, and a database file that already exists stays SQLite.


class _Provisioner:
    def __init__(self, cluster, base: Path):
        self.cluster, self.base = cluster, base.resolve()
        self.enabled = True
        # The database made for a storage.json, or for a database file that is not the one it sits beside.
        self.owners: dict[Path, str] = {}

    def provision(self, key: Path, db_path: Path, template: str | None = None) -> None:
        """Make a database for `key`, a copy of `template` when one is given. A storage.json key is written."""
        if not self.enabled or not key.is_relative_to(self.base) or (template is None and db_path.exists()):
            return
        name = self.cluster.create_database(template)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if key != db_path:
            key.write_text(json.dumps(self.cluster.config(name)), encoding="utf-8")
        with contextlib.suppress(FileExistsError), db_path.open("x") as placeholder:
            # As after a move: a file that is not a database, for code that asks whether runs.db exists.
            placeholder.write("this database is on Postgres\n")
        self.drop([key])  # the database an earlier tree at this path had
        self.owners[key] = name

    def copied(self, tree: Path) -> None:
        """A copied tree (a snapshot, or its restore) gets its own copy of each database it names."""
        for path in tree.resolve().rglob("storage.json"):
            try:
                database = json.loads(path.read_text(encoding="utf-8")).get("database")
            except (ValueError, AttributeError):
                continue
            if database in self.owners.values():
                self.provision(path, path.with_name("runs.db"), database)

    def drop(self, paths) -> None:
        names = [self.owners.pop(path) for path in paths if path in self.owners]
        if not names:
            return
        with self.cluster.admin() as con:
            for name in names:
                con.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# These name their backend themselves (both engines side by side, or a move from one to the other): nothing is
# provisioned for them under --backend postgres, and they run as they do on SQLite.
_OWN_BACKEND_DIRS = ("postgres", "storage")
_OWN_BACKEND_FILES = ("test_storage_dialect.py", "test_storage_seam.py")


def _wants_postgres(config) -> bool:
    return getattr(getattr(config, "option", None), "backend", None) == "postgres"  # tests pass stand-in configs


@pytest.fixture(scope="session", autouse=True)
def _postgres_provisioner(request, tmp_path_factory):
    if not _wants_postgres(request.config) or pg_cluster.unavailable_reason():
        yield None
        return
    from office import storage
    cluster = pg_cluster.Cluster()
    cluster.start()
    provisioner = _Provisioner(cluster, tmp_path_factory.getbasetemp())
    original = storage.read_config

    copytree, copying = shutil.copytree, threading.local()

    first_open = threading.RLock()

    def read_config(db_path=None):
        with first_open:  # threads racing to a new file must get one database, not one each
            config = original(db_path)
            db = Path(db_path or storage.default_db_path()).resolve()
            beside = storage.config_path(db)
            if db.name == "runs.db":
                if config is None:
                    provisioner.provision(beside, db)
                    return original(db_path)
            elif config is None or beside in provisioner.owners:
                # storage.json names one database for its directory; a test's second file needs its own.
                if db not in provisioner.owners:
                    provisioner.provision(db, db)
                if db in provisioner.owners:
                    return cluster.config(provisioner.owners[db])
            return config

    def copy_tree(src, dst, *args, **kwargs):
        outer = not getattr(copying, "active", False)  # copytree calls itself for every directory
        copying.active = True
        try:
            result = copytree(src, dst, *args, **kwargs)
        finally:
            copying.active = not outer
        if outer:
            provisioner.copied(Path(dst))
        return result

    storage.read_config, shutil.copytree = read_config, copy_tree
    try:
        yield provisioner
    finally:
        storage.read_config, shutil.copytree = original, copytree
        cluster.destroy()


@pytest.fixture(scope="module", autouse=True)
def _postgres_module_engine(request, _postgres_provisioner):
    """Set for a module before its own module-scoped fixtures open a database, whatever test ran last."""
    if _postgres_provisioner is not None:
        module = Path(str(request.fspath))
        _postgres_provisioner.enabled = (module.parent.name not in _OWN_BACKEND_DIRS
                                         and module.name not in _OWN_BACKEND_FILES)


@pytest.fixture(autouse=True)
def _postgres_databases(request, _postgres_provisioner, _clean_office_identity, monkeypatch):
    """Drop the databases one test made, and keep the SERIALIZABLE test mode past the environment scrub."""
    if _postgres_provisioner is None:
        yield
        return
    if request.config.office_pg_serializable:
        monkeypatch.setenv("OFFICE_PG_SERIALIZABLE", "1")
    mine = request.getfixturevalue("tmp_path").resolve()
    yield
    _postgres_provisioner.drop([path for path in _postgres_provisioner.owners if path.is_relative_to(mine)])


# Tiers: the default run is unit-only. integration, legacy, slow and e2e are deselected unless --all is
# given or the user passes their own -m expression. --all still leaves out slow and e2e (the long tail
# measured in tests/slow_tests.txt); --slow adds them back. See docs/validation.md.
LOAD_TEST_SKIP = "runs only with --load-test, alone: tests beside it would add to the waits it times"
_NON_UNIT = ("integration", "legacy", "slow", "e2e")
_OPT_IN = ("slow", "e2e")
_SLOW_MANIFEST = Path(__file__).resolve().parent / "slow_tests.txt"


def load_slow_manifest(path: Path = _SLOW_MANIFEST) -> dict[str, str]:
    """Map node id to marker name from the checked-in manifest.

    A line is `<marker> <seconds> <node id>`; the node id is the rest of the line, so a parameter id may
    hold spaces. Blank lines and `#` comments are skipped. A missing file lists no test.
    scripts/slow_test_manifest.py writes it from a junit XML.
    """
    entries: dict[str, str] = {}
    if not path.is_file():
        return entries
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split(None, 2)
        if len(fields) != 3 or fields[0] not in _OPT_IN:
            raise pytest.UsageError(f"{path.name}:{number}: expected '<slow|e2e> <seconds> <node id>', got {line!r}")
        entries[fields[2].strip()] = fields[0]
    return entries


def pytest_addoption(parser):
    parser.addoption("--backend", choices=("sqlite", "postgres"), default="sqlite",
                     help="the database engine the suite runs on; postgres starts a throwaway cluster")
    parser.addoption("--all", action="store_true", default=False,
                     help="run every integration, legacy and unit test; slow and e2e stay out unless --slow is also given")
    parser.addoption("--slow", action="store_true", default=False,
                     help="also run the tests marked slow or e2e, including those listed in tests/slow_tests.txt")
    parser.addoption("--load-test", action="store_true", default=False,
                     help="also run the tests that time lock waits under load; run them alone (docs/validation.md)")


def pytest_configure(config):
    # Read here: every test drops OFFICE_* from its environment.
    config.office_pg_serializable = os.environ.get("OFFICE_PG_SERIALIZABLE") == "1"
    config.addinivalue_line("markers", "load_test: times lock waits under load, so it runs only with --load-test")
    if _wants_postgres(config) and pg_cluster.required() and (reason := pg_cluster.unavailable_reason()):
        raise pytest.UsageError(f"--backend postgres with OFFICE_REQUIRE_POSTGRES=1: {reason}")
    if _wants_postgres(config) and not pg_cluster.unavailable_reason():
        config.pluginmanager.register(pg_exclusions.Exclusions(config, pg_exclusions.load()), "pg-exclusions")
    # Opt-in per-test coverage recording for scripts/coverage_compare.py. Nothing registers unless that tool set COVCMP_LEDGER.
    if os.environ.get("COVCMP_LEDGER"):
        import coverage_compare
        config.pluginmanager.register(coverage_compare.PytestRecorder(), "coverage-compare")


def pytest_collection_modifyitems(config, items):
    if _wants_postgres(config) and (reason := pg_cluster.unavailable_reason()):
        for item in items:
            item.add_marker(pytest.mark.skip(reason=f"--backend postgres: {reason}"))
    sys.path.insert(0, str(Path(__file__).resolve().parent / "v31"))
    from windows_limits import windows_skip_reason  # documented Windows limits, skipped there only
    manifest = load_slow_manifest()
    for item in items:
        reason = windows_skip_reason(item.module.__name__.rsplit(".", 1)[-1], item.name)
        if reason:
            item.add_marker(pytest.mark.skip(reason=reason))
        if "env" in item.fixturenames:
            item.add_marker(pytest.mark.integration)
        listed = manifest.get(item.nodeid)
        if listed:
            item.add_marker(getattr(pytest.mark, listed))
        if item.get_closest_marker("load_test") and not config.getoption("--load-test"):
            item.add_marker(pytest.mark.skip(reason=LOAD_TEST_SKIP))
    if config.getoption("markexpr"):
        return
    # --all keeps integration and legacy, --slow keeps slow and e2e; a tier without its flag is dropped.
    run_all, run_slow = config.getoption("--all"), config.getoption("--slow")
    dropped = tuple(m for m in _NON_UNIT if not (run_slow if m in _OPT_IN else run_all))
    kept, deselected = [], []
    for item in items:
        (deselected if any(item.get_closest_marker(m) for m in dropped) else kept).append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = kept
