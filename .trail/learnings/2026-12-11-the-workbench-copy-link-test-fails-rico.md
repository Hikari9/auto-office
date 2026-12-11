---
title: "The Workbench copy-link test fails from a timing race under suite load, not a product bug"
author: Rico
date: 2026-12-11
branch: main
cost: { minutes: 20, tokens: 51701 }
id: l-6b2697f5
scope: repo
status: active
src: agent
touches:
  - ".scratch/8da4ddb9/continuity.md"
  - tests/web/browser/test_workbench.py
  - src/office/web/static/workbench.js
---

## Decided
The Workbench copy-link browser test (#1558) is a timing race, not a product defect. On an unchanged main at 3e6aedd5 it passes 3/3 when run alone, and all 13 tests in its file pass. It failed only under full-suite load. The fix is to wait for the copy-link element after clearing the filter, instead of reading count() straight away.

## Tried and ruled out
Accepting the task with no change: Office accepted a T5 revision whose tree equalled main, because its check passed. That would have left the test flaky in validate.sh --full.

## Watch out
An executor that stops at a usage limit can still be accepted on an empty revision when its check passes on base. Before landing, check that the task branch has commits ahead of main.

In the code:
- tests/web/browser/test_workbench.py::test_filter_and_copy_link (asserts count() == 1 right after fill(''))
- src/office/web/static/workbench.js (filter clear and re-render)
