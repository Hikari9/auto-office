"""`office land` sets the commit status independent-review only on a head that an independent review approved, by itself
or inside the combined version of its lane."""
import subprocess

import pytest

from office import convergence, land
from test_land import _plan, _run
from test_task_prs import gh

BLOCKED = "X Pull request is not mergeable: the base branch policy prohibits the merge."  # gh says this for every rule
RULES = '[{"type":"pull_request","parameters":{}},{"type":"required_status_checks","parameters":{"required_status_checks":[{"context":"%s"}]}}]'


@pytest.fixture
def calls(monkeypatch):
    """Every gh call of the land in order. The status API answers as `calls.code` says."""
    class Calls(list):
        code = 0

    seen, real = Calls(), land._gh

    def record(run, *args, timeout=120):
        seen.append(args)
        if args[0] == "api":
            return subprocess.CompletedProcess(args, seen.code, "{}", "" if seen.code == 0 else "HTTP 403: no access")
        return real(run, *args, timeout=timeout)

    monkeypatch.setattr(land, "_gh", record)
    return seen


def _land(env):
    return env.office("land", "--merge", "--quote", "merge accepted tasks")


def _review_of_the_head(monkeypatch, read=None, **changes):
    """Office's lane review as if it had judged `read`, by default the PR head itself."""
    real = land._approving_review

    def review(con, run, task_id):
        gate = dict(real(con, run, task_id))
        head = land._accepted_commit(con, land.state.get_task(con, run["id"], task_id))
        assert gate["input_key"] != f"{gate['scope']}:{head}", "Office reviews the composed commit, not the PR head"
        return {**gate, "input_key": f"{gate['scope']}:{head}",
                "revision_id": convergence._rev(gate["scope"], read or head)["id"], **changes}

    monkeypatch.setattr(land, "_approving_review", review)


def _the_run(env):
    con = env.con()
    return con, land.state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])


def _head_of(con, run, task_id):
    return land._accepted_commit(con, land.state.get_task(con, run["id"], task_id))


def _statuses(calls):
    return [a for a in calls if a[:3] == ("api", "--method", "POST")]


def test_the_status_is_set_on_each_reviewed_head_after_the_approval_and_before_the_merge(env, monkeypatch, calls):
    """Office's own lane review reads the combined commit. It counts for each PR head that commit contains."""
    _run(env, monkeypatch, _plan("merge"))
    con, run = _the_run(env)
    gate = land._approving_review(con, run, "T1")
    assert gate["input_key"].partition(":")[2] not in {_head_of(con, run, t) for t in ("T1", "T2")}
    code, out = _land(env)
    assert code == 0, out
    heads = [p["merged_head"] for p in gh(env)["prs"]]
    statuses = _statuses(calls)
    assert [a[3] for a in statuses] == [f"repos/{{owner}}/{{repo}}/statuses/{h}" for h in heads]
    for a in statuses:
        assert "state=success" in a and "context=independent-review" in a, a
        assert len(next(x for x in a if x.startswith("description=")).removeprefix("description=")) <= 140
    order = [a[:2] if a[0] == "pr" else a[0] for a in calls if a[0] == "api" or a[:2] in (("pr", "comment"), ("pr", "merge"))]
    assert order == [("pr", "comment"), "api", ("pr", "merge")] * 2, order
    assert out.count("independent-review status set on") == 2, out


def _lands_without_a_status(env, calls):
    code, out = _land(env)
    assert code == 0, out  # a repository that does not require the status lands as before
    assert not _statuses(calls)
    assert out.count("independent-review status not set: no independent review approved") == 2, out


@pytest.mark.parametrize("change", ["degraded-orchestrator", None])
def test_a_review_that_is_not_independent_sets_no_status(env, monkeypatch, calls, change):
    _run(env, monkeypatch, _plan("merge"))
    _review_of_the_head(monkeypatch, independence=change)
    _lands_without_a_status(env, calls)


@pytest.mark.parametrize("independence, degraded", [("degraded-orchestrator", True), ("independent", False)])
def test_1762_the_comment_calls_a_review_independent_only_when_it_was(env, monkeypatch, calls, independence, degraded):
    _run(env, monkeypatch, _plan("merge"))
    _review_of_the_head(monkeypatch, independence=independence)
    code, out = _land(env)
    assert code == 0, out
    for pr in gh(env)["prs"]:
        [body] = [c for c in pr["comments"] if c.startswith("REVIEW: APPROVED head ")]
        assert ("a degraded, non-independent orchestrator fallback" in body) is degraded, body
        assert ("It is not an independent review of this PR." in body) is degraded, body
        assert ("This is the PR's independent review; no separate /review is needed." in body) is not degraded, body


def test_only_the_heads_the_approved_version_contains_get_the_status(env, monkeypatch, calls):
    _run(env, monkeypatch, _plan("merge"))
    con, run = _the_run(env)
    gate, head = dict(land._approving_review(con, run, "T1")), _head_of(con, run, "T1")
    combined = gate["input_key"].partition(":")[2]

    def covers(sha, gate=gate):
        return land._review_covers(con, run, {"id": "T1"}, gate, sha)

    added = land.paths.git(run["repo_root"], "commit-tree", f"{combined}^{{tree}}", "-p", head, "-m", "pushed after the approval")
    assert covers(head) and covers(combined)
    assert not covers(added), "a commit added after the approval is not in the approved version, even with its tree"
    assert land.paths.is_ancestor(run["repo_root"], run["base_sha"], combined) and not covers(run["base_sha"])
    scope = gate["scope"]
    carried = {**gate, "input_key": f"{scope}:{added}"}
    assert covers(head, carried) and not covers(added, carried), "a carried approval counts for what the reviewer read"
    assert not covers(head, {**carried, "revision_id": convergence._rev(scope, run["base_sha"])["id"]})
    assert not covers(head, {**gate, "revision_id": f"{scope}@{'a' * 10}"}) and not covers(head, {**gate, "revision_id": None})
    assert not _statuses(calls)


def test_a_commit_pushed_to_the_pr_after_the_approval_sets_no_status_on_it(env, monkeypatch, calls):
    _run(env, monkeypatch, _plan("merge"))
    con, run = _the_run(env)
    head = _head_of(con, run, "T2")
    added = land.paths.git(run["repo_root"], "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "pushed after the approval")
    real = land._pr_head
    monkeypatch.setattr(land, "_pr_head", lambda run, number: added if real(run, number) == head else real(run, number))
    _land(env)
    assert [a[3].rpartition("/")[2] for a in _statuses(calls)] == [_head_of(con, run, "T1")]


def test_an_approval_of_another_commit_sets_no_status(env, monkeypatch, calls):
    _run(env, monkeypatch, _plan("merge"))
    _review_of_the_head(monkeypatch, read="a" * 40)
    _lands_without_a_status(env, calls)


@pytest.mark.parametrize("rules, named", [(RULES % "independent-review", True), (RULES % "build", False), ("[]", False), (None, False)])
def test_a_missing_status_is_named_only_when_the_branch_requires_it(env, monkeypatch, calls, rules, named):
    _run(env, monkeypatch, _plan("merge"))
    _review_of_the_head(monkeypatch, independence="degraded-orchestrator")
    real = land._gh

    def blocked(run, *args, timeout=120):
        if args[:2] == ("pr", "merge"):
            return subprocess.CompletedProcess(args, 1, "", BLOCKED)
        if args[0] == "api" and args[1].endswith("/rules/branches/main"):
            return subprocess.CompletedProcess(args, 0 if rules else 1, rules or "", "" if rules else "HTTP 502")
        return real(run, *args, timeout=timeout)

    monkeypatch.setattr(land, "_gh", blocked)
    code, out = _land(env)
    assert code == 4 and "policy prohibits" in out and ("review-status-missing" if named else "merge-failed") in out, out
    assert ("have an independent reviewer review exactly" in out) == named and not _statuses(calls), out
    assert ("Only once it approves, set the status: gh api --method POST" in out) == named, out
    assert all(p["state"] == "open" for p in gh(env)["prs"])


def test_a_status_github_does_not_take_is_said_and_does_not_stop_the_land(env, monkeypatch, calls):
    calls.code = 1
    _run(env, monkeypatch, _plan("merge"))
    code, out = _land(env)
    assert code == 0 and "independent-review status not set: GitHub did not take it: HTTP 403" in out, out


@pytest.mark.parametrize("said", ["no checks reported on the 'x' branch", "no required checks reported on the 'x' branch"])
def test_a_required_status_nobody_set_yet_does_not_stop_the_wait_for_checks(env, monkeypatch, calls, said):
    """What gh answers (exit 1) while the only required check is the status this land is about to set."""
    _run(env, monkeypatch, _plan("merge"))
    real = land._gh

    def unset_yet(run, *args, timeout=120):
        if args[:2] == ("pr", "checks"):
            return subprocess.CompletedProcess(args, 1, "", said)
        return real(run, *args, timeout=timeout)

    monkeypatch.setattr(land, "_gh", unset_yet)
    code, out = _land(env)
    assert code == 0 and len(_statuses(calls)) == 2, out
