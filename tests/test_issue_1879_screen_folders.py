"""#1879: a task that lists folders is judged on what its folders hold at the run's base commit.

The replayed tasks are real ones, reduced to shapes: for each folder the (screen files, other code files) of each of its
directories, and the count of declared files. Their names and paths are left out on purpose:
the source repositories are private and this one is public. The counts are the real ones."""
from __future__ import annotations

import subprocess

import pytest

from office import briefs, config, executor_slates as slates, plan_view

GRID = [(2, 8), (0, 8), (1, 1), (1, 3), (1, 1), (0, 3), (2, 0), (2, 4)]  # 9 of 37 files are screens, 26 sit beside one
GRID_LATER = [(2, 8), (6, 11), (0, 8), (1, 1), (2, 4), (0, 2), (1, 1), (0, 3), (2, 0), (2, 4)]
EDITOR, DRAFT, CARDS = [(7, 8)], [(0, 9), (0, 1), (2, 4), (9, 3)], [(1, 1)]
NO_CODE: list = []
SOURCE_ROOT = [(456, 162), (0, 704)]

# name: (declared screen files, other declared files, folders)
SCREEN_TASKS = {
    "text-bar": (0, 0, [GRID, EDITOR, NO_CODE]),
    "select-and-copy": (0, 0, [GRID, NO_CODE]),
    "clear-and-format": (0, 0, [GRID, CARDS, DRAFT, NO_CODE]),
    "paste": (0, 1, [GRID, CARDS, DRAFT, NO_CODE]),
    "cell-menu": (0, 2, [GRID_LATER, [(0, 11), (0, 1), (2, 4), (10, 3)], [(1, 2)]]),
    "keyboard-bar": (1, 1, [GRID_LATER, [(1, 3)], [(10, 3)], [(1, 2)]]),
    "form-wiring": (7, 2, [NO_CODE, NO_CODE]),
    "key-in-place": (5, 1, [NO_CODE, GRID, EDITOR, NO_CODE]),
}
SERVER_TASKS = {
    "save-a-record": (0, 3, [NO_CODE, [(0, 3), (0, 4)]]),
    "date-rule": (2, 14, [[(0, 21)], [(48, 8), (0, 4), (4, 0)], [(4, 2)]]),
    "shared-module": (0, 3, []),
    "access-rule": (0, 8, [SOURCE_ROOT, NO_CODE]),
}
# 11 code entries (2 files, 9 folders), then 7 documents and manifests and 3 test folders, as the plan declared them.
LIST_PANEL = (0, 2, [[(27, 5), (0, 4)], [(39, 21)], [(0, 9)], [(0, 7)], [(0, 20)], [(1, 2)], [(2, 1)], [(2, 2)], [(0, 48)]])
LIST_PANEL_REST = [*[f"docs/d{i}.md" for i in range(5)], "docs/grants.csv", "package.json",
                   "tests/layout/", "tests/unit/", "tests/integration/"]


def _task(shape) -> tuple[list[str], list[str]]:
    """(scope, tracked files) of a shape."""
    screens, others, folders = shape
    scope = [f"one/s{i}.tsx" for i in range(screens)] + [f"two/o{i}.ts" for i in range(others)]
    tracked = list(scope)
    for n, dirs in enumerate(folders):
        scope.append(f"area{n}/")
        for d, (ui, rest) in enumerate(dirs):
            tracked += [f"area{n}/d{d}/s{i}.tsx" for i in range(ui)] + [f"area{n}/d{d}/o{i}.ts" for i in range(rest)]
    return scope, tracked


def _tree(monkeypatch, tracked: list[str]):
    slates._base_code.cache_clear()
    listed = subprocess.CompletedProcess([], 0, ("\0".join(tracked) + "\0").encode())
    monkeypatch.setattr(slates.subprocess, "run", lambda *_a, **_k: listed)
    tree = slates.frontend_tree(RUN)
    monkeypatch.undo()
    slates._base_code.cache_clear()
    return tree


RUN = {"id": "r1", "repo_root": "/repo", "base_sha": "b" * 40, "gates": {"frontend_folders": True}}


@pytest.mark.parametrize("name", SCREEN_TASKS)
def test_a_replayed_screen_task_is_frontend(monkeypatch, name):
    scope, tracked = _task(SCREEN_TASKS[name])
    assert slates.frontend_reason({}, scope, _tree(monkeypatch, tracked))


@pytest.mark.parametrize("name", [n for n, s in SCREEN_TASKS.items() if s[0] < 5])
def test_the_folder_tasks_were_missed_before(name):
    assert slates.frontend_reason({}, _task(SCREEN_TASKS[name])[0]) is None


@pytest.mark.parametrize("name", SERVER_TASKS)
def test_a_replayed_server_task_is_not_frontend(monkeypatch, name):
    scope, tracked = _task(SERVER_TASKS[name])
    assert slates.frontend_reason({}, scope, _tree(monkeypatch, tracked)) is None


def test_a_mixed_task_needs_the_planners_domain(monkeypatch):
    code, tracked = _task(LIST_PANEL)
    rest = [e + "a.test.tsx" if e.endswith("/") else e for e in LIST_PANEL_REST]
    tree = _tree(monkeypatch, tracked + rest)
    heavy, why = slates.frontend_check({}, code, tree)
    assert not heavy and why.startswith("5 of 11 declared entries are frontend: 5 of 9 folders")
    scope = code + LIST_PANEL_REST
    heavy, why = slates.frontend_check({}, scope, tree)
    assert not heavy and why.startswith("5 of 18 declared entries are frontend: 5 of 9 folders"), "test folders have no vote"
    assert slates.frontend_reason({"domain": "ui"}, scope, tree) == "descriptor domain is ui"


def test_a_server_task_with_one_screen_file_stays_out(monkeypatch):
    tree = _tree(monkeypatch, ["srv/a.ts", "srv/b.ts", "srv/deep/c.ts", "ui/View.tsx"])
    assert slates.frontend_reason({}, ["srv/", "ui/View.tsx"], tree) is None


def test_server_code_beside_a_template_or_a_screen_of_another_language_is_not_screen_work(monkeypatch):
    tree = _tree(monkeypatch, ["mail/a.ts", "mail/b.ts", "mail/welcome.html", "web/a.py", "web/b.py", "web/site.css"])
    assert not slates.frontend_check({}, ["mail/"], tree)[0]
    assert not slates.frontend_check({}, ["web/"], tree)[0]


@pytest.mark.parametrize("near, far, heavy", [(6, 4, True), (59, 41, False), (60, 40, True)])
def test_a_folder_is_a_screen_folder_from_sixty_percent(monkeypatch, near, far, heavy):
    tree = _tree(monkeypatch, ["a/x/V.tsx", *[f"a/x/h{i}.ts" for i in range(near - 1)], *[f"a/y/m{i}.ts" for i in range(far)]])
    assert slates.frontend_check({}, ["a/"], tree)[0] is heavy


def test_tests_fixtures_and_other_files_do_not_decide_a_folder(monkeypatch):
    tracked = ["srv/a.ts", "srv/__tests__/a.test.tsx", "srv/fixtures/Page.tsx", "srv/View.test.tsx", "srv/notes.md",
               "ui/View.tsx", "ui/__mocks__/m1.ts", "ui/fixtures/f.ts", "ui/readme.md", "docs/guide.md"]
    tree = _tree(monkeypatch, tracked)
    assert tree == (("srv/a.ts", False), ("ui/View.tsx", True))
    assert not slates.frontend_check({}, ["srv/"], tree)[0]
    assert slates.frontend_check({}, ["ui/"], tree)[0]


@pytest.mark.parametrize("entry", ["docs/", "not-there-yet/", "tests/"])
def test_a_folder_without_code_leaves_the_decision_to_the_domain(monkeypatch, entry):
    tree = _tree(monkeypatch, ["ui/View.tsx", "docs/guide.md", "tests/view.tsx"])
    heavy, why = slates.frontend_check({}, [entry], tree)
    assert not heavy and "domain is not ui" in why
    assert slates.frontend_check({"domain": "ui"}, [entry], tree)[0]
    assert slates.frontend_check({}, [entry, "ui/"], tree)[0]


@pytest.mark.parametrize("entry", ["app/[id]/", "app/[id]/**", "app/[id]", "+app/[id]/", "./app/[id]/", "app/[id]/**/*",
                                   "app/[id]/**/*.tsx", "new/**/*.tsx"])
def test_every_spelling_of_a_folder_counts(monkeypatch, entry):
    tree = _tree(monkeypatch, ["app/[id]/View.tsx", "app/i/server.ts"])
    assert slates.frontend_check({}, [entry], tree)[0]


# ------------------------------------------------------------------ the run's base commit and pin

def _repo(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (tmp_path / "area").mkdir()
    (tmp_path / "area" / "Vü.tsx").write_text("x")
    (tmp_path / "area" / "useV.ts").write_text("x")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    for i in range(9):
        (tmp_path / "area" / f"later{i}").mkdir()
        (tmp_path / "area" / f"later{i}" / "server.ts").write_text("x")
    git("add", "-A")
    git("commit", "-qm", "later")
    return {"id": "r1", "repo_root": str(tmp_path), "base_sha": base, "gates": {"frontend_folders": True}}


def test_folders_are_read_at_the_base_commit(tmp_path):
    run = _repo(tmp_path)
    assert slates.frontend_tree(run) == (("area/Vü.tsx", True), ("area/useV.ts", True))


def test_a_run_started_before_keeps_the_old_rule(tmp_path):
    run = _repo(tmp_path)
    assert slates.frontend_tree({**run, "gates": {}}) is None
    assert slates.frontend_tree({**run, "gates": None}) is None


def test_an_unreadable_repository_gives_folders_no_vote(tmp_path):
    run = _repo(tmp_path)
    assert slates.frontend_tree({**run, "base_sha": "0" * 40}) is None
    assert slates.frontend_tree({**run, "repo_root": str(tmp_path / "gone")}) is None
    assert slates.frontend_tree({**run, "base_sha": None}) is None


def test_a_new_run_pins_the_rule():
    shipped = config.load_yaml(config.default_config_path())
    for gear in ("XS", "S", "M", "L", "XL"):
        assert config.resolve_gates(gear, False, shipped)["frontend_folders"] is True


# ------------------------------------------------------------------ routing, plan view and planner texts

def _first_route(monkeypatch, tmp_path, run, size="M"):
    from office import candidates, db, routing
    monkeypatch.setenv("OFFICE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OFFICE_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(candidates.state, "get_task", lambda *_a, **_k: {"scope": ["area/"], "descriptor": {}})
    monkeypatch.setattr(candidates, "_effective_task_descriptor", lambda *_a, **_k: {"task_size": size})
    seen = {}

    class Routed(Exception):
        pass

    def capture(request, **_kwargs):
        seen.update(request)
        raise Routed

    monkeypatch.setattr(routing, "route", capture)
    con = db.connect()
    try:
        with pytest.raises(Routed):
            candidates.route_role(con, {}, {**run, "gear": size, "risk": {"size_class": size}}, "executor", task_id="T1",
                                  probe=False)
    finally:
        con.close()
    return seen["preferred_seed"]


def test_a_screen_folder_routes_by_the_frontend_list(monkeypatch, tmp_path):
    (tmp_path / "repo").mkdir()
    run = _repo(tmp_path / "repo")
    seed = _first_route(monkeypatch, tmp_path, run)
    assert seed[0]["model_id"] == "gemini-helium" and "1 of 1 folders" in seed[0]["frontend_lead"]
    monkeypatch.undo()
    assert not any("frontend_lead" in row for row in _first_route(monkeypatch, tmp_path, {**run, "gates": {}}))


def test_a_small_screen_folder_tries_gemini_first(monkeypatch, tmp_path):
    (tmp_path / "repo").mkdir()
    first = _first_route(monkeypatch, tmp_path, _repo(tmp_path / "repo"), size="S")[0]
    assert first["harness"] == "agy" and "1 of 1 folders" in first["frontend_bias"]


@pytest.mark.parametrize("size, shown", [("S", True), ("M", True), ("L", True), ("XS", False), ("XL", False)])
def test_the_plan_view_says_whether_and_why(tmp_path, size, shown):
    fields = plan_view._frontend_fields({**_repo(tmp_path), "gear": "M"}, {}, {}, size, ["area/"])
    assert bool(fields) is shown
    if shown:
        assert fields["frontend"] is True and fields["frontend_why"].endswith("1 of 1 folders hold mostly screen code")
        pv = {"tasks": {"T1": {"title": "t", "depends": [], "wave": 1, "base": "base", "task_size": size, "why": "w",
                               "route": "r", "gates": [], "mode": "delegated", **fields}}}
        text = "\n".join(_render(pv))
        assert f"frontend: yes ({fields['frontend_why']})" in text


def _render(pv: dict) -> list[str]:
    with pytest.MonkeyPatch.context() as patch:
        for name in ("_where", "_display_route", "checkpoints", "execution_line", "_entry_mode"):
            patch.setattr(plan_view, name, lambda *_a, **_k: "x")
        return plan_view.render({"gates": {}}, 1, pv)


def test_the_plan_view_says_when_the_list_is_not_used(monkeypatch, tmp_path):
    run = {**_repo(tmp_path), "gear": "M"}
    own = {"roles": {"executor": {"preferred_seed_by_size": {"M": [{"harness": "claude", "model_id": "x", "effort": "low"}]}}}}
    assert "your own executor list" in plan_view._frontend_fields(run, own, {}, "M", ["area/"])["frontend_why"]
    gone = plan_view._frontend_fields({**run, "base_sha": "0" * 40}, {}, {}, "M", ["area/"])
    assert gone["frontend"] is False and "the base commit cannot be read" in gone["frontend_why"]
    monkeypatch.setattr(plan_view.candidates, "frontend_gemini", lambda *_a: False)
    assert "routing.frontend_gemini is off" in plan_view._frontend_fields(run, {}, {}, "M", ["area/"])["frontend_why"]


def test_planners_are_asked_for_the_domain():
    assert "domain: ui | backend | data | infrastructure | mixed" in briefs.PLAN_FORMAT
    assert "mainly changes what people see" in briefs.PLAN_FORMAT
