"""Office commits carry the operator's git identity (favorchurch/rock-mcp PR #220).

A commit authored as `Auto Office <office@localhost>` has no GitHub account, and
Vercel blocks the preview deployment for it ("GitHub couldn't verify an account
for the commit"). Provenance moves to an `Office-Run:` trailer.
"""
from __future__ import annotations


import pytest


@pytest.fixture(autouse=True)
def _no_global_git_identity(monkeypatch):
    # The operator's real ~/.gitconfig must not decide these tests.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_identity_comes_from_the_repo_config_then_env_then_fallback(env, monkeypatch):
    from office import paths
    assert paths.commit_identity_env(env.repo)["GIT_AUTHOR_EMAIL"] == "office@localhost"
    env.git("config", "user.name", "Rico T")
    env.git("config", "user.email", "rico@example.org")
    got = paths.commit_identity_env(env.repo)
    assert got == {"GIT_AUTHOR_NAME": "Rico T", "GIT_AUTHOR_EMAIL": "rico@example.org",
                   "GIT_COMMITTER_NAME": "Rico T", "GIT_COMMITTER_EMAIL": "rico@example.org"}
    monkeypatch.setenv("OFFICE_GIT_NAME", "Ops")
    monkeypatch.setenv("OFFICE_GIT_EMAIL", "ops@example.org")
    assert paths.commit_identity_env(env.repo)["GIT_COMMITTER_EMAIL"] == "ops@example.org"


