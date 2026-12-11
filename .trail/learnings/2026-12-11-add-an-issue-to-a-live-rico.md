---
title: "Add an issue to a live Office run as a requirements change plus a contract amendment, then authorize live"
author: Rico
date: 2026-12-11
branch: trail/learning-reserve-1211
cost: { minutes: 1, tokens: 1558 }
id: l-9267db30
scope: repo
status: active
src: agent
---

## Decided
To add one more issue to a live Office run, record it as a requirements change with the user's words, add the task as a contract amendment, then ask the user live to authorize the new requirements version before dispatching. When the new task edits a file a live task also owns (not append-only), stack it on that task with depends so it composes cleanly; it then joins that task's review lane.

## Tried and ruled out
- Adding the new task as an ordinary amendment (office amend plan -- "..."): refused as contract-level-change because a new task with overlapping scope changes ownership.
- Dispatching before authorization: the new requirements version is recorded but not delivered until approved.

## Watch out
- A dependent task joins the parent's lane, so the lane's next review round covers both and waits for the new task to be accepted.
- Edit PLAN.md (done criterion + task section) before the amend commands; the contract amendment reads the file.

In the code:
1. Edit .office/plans/<run>/PLAN.md: add the done criterion and a ### T<n> section with depends: <task sharing the file>.
2. office amend requirements --requirements --quote "<user words>" --add-criterion "<criterion>" -- "<delta>"
3. office amend plan --contract -- "<what was added>"
4. Ask the user (AskUserQuestion), then office approve plan --quote "<their answer>"
5. office dispatch T<n> (with --as ... --quote when a route pin is needed)
