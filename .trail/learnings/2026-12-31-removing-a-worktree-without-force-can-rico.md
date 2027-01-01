---
title: "Removing a worktree without force can still delete untracked files, so pin the status setting"
author: Rico
date: 2026-12-31
branch: office/e3a9f143/T1
cost: { minutes: 26, tokens: 317019 }
id: l-942a0fcb
scope: repo
status: active
src: agent
touches:
  - src/office/cleanup.py
  - src/office/deploy_artifacts.py
  - src/office/worktree_path.py
  - src/office/cli.py
  - tests/v31/test_issue_1848_worktree_path.py
  - README.md
---

## Decided
- A removal that must never lose work runs "git worktree remove" without force AND pins status.showUntrackedFiles=normal on that call. Git's own clean check follows the user's setting, so "no" lets an unforced removal delete untracked files.
- A read-only report on a worktree compares against a throwaway copy of the index. "git diff" rewrites the index to refresh stat data.

## Tried and ruled out
- GIT_OPTIONAL_LOCKS=0 to keep "git diff" from writing the index: it still wrote it (Git 2.54); "git status" does honour it.

## Watch out
- Files flagged assume-unchanged or skip-worktree hide their edits from status, so an unforced removal deletes them. Compare their blobs yourself.
- Under a private umask a copied symlink gets a different mode on macOS, so compare private copies without mode.

In the code: src/office/worktree_path.py (REMOVE_CONFIG, _index_copy, _hidden_edits), src/office/deploy_artifacts.py preserve(file_mode=).
