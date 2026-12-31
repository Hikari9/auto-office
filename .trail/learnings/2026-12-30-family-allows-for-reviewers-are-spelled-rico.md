---
title: "Family allows for reviewers are spelled with -latest before the effort, so older pinned runs can still read the config"
author: Rico
date: 2026-12-30
id: l-cac70eec
scope: repo
status: active
src: agent
touches:
  - src/office/verification_coverage.py
  - scripts/validate.sh
---

## Decided
A user allow that follows the newest model of a family is written with the effort still explicit: the family name plus "-latest", then @effort. It is stored as that text and resolved at each routing decision. It is for reviewer roles only. The deputy approved this plan on 2026-12-30, on condition that no agy route runs without asking first.
Office check limits stay at 60 minutes or less (Rico's rule of 2026-12-28, relayed by the deputy on 2026-12-31). When one started run needs a longer limit than it pinned, and the repository's config file holds a different value, the deputy approved this for that one run: change the file, re-pin the run, put the file back at once, and read both values back. Full suites wait for a turn in the turn queue.
When a run needs the full test suite as its final check, name the ecosystem check plus one direct full pytest run, not the validate script. Main (Rico's orchestrator) approved this for the reviewer-family run on 2026-12-31, on the condition that adapter validation also passes on the same commit and is named in the merge row.

Why: Office does not accept the validate script's text as proof that every test ran, so it adds a second complete run by itself, on 2 workers. The validate script took 13 minutes on 8 workers. The added run was still going after 48 minutes and pushed the job past its 60-minute limit.

In the code: `supplemental_checks` in src/office/verification_coverage.py appends `.venv/bin/python3 -m pytest tests/ -q -n 2 --all` when a run check is `scripts/validate.sh` and none is a complete pytest command. `.venv/bin/python3 -m pytest tests/ -q -n 8 --all` counts as complete, so nothing is added (checked by calling the function, not yet by a full run).

## Tried and ruled out
- Family@latest, as first asked: the part after @ is the effort, so the current release accepts it and stores an effort named "latest" that matches nothing.
- The provider/series spelling used in the shipped policy: the current release's validator rejects it in user rules, so runs pinned to that release would read an invalid user config.
- Setting the limit on the run directly: Office refuses it, a run's pinned check limit is read-only.
- Re-pinning from the file as it stood: it held 90 minutes, above the rule.
- Retrying at the pinned 30 minutes: the full suite was cut off at 76% with no failing test while the host was busy.
- Raising the check limit from 30 to 60 minutes: the added run still did not finish.
- Keeping both runs: same tests twice, and it holds a shared test slot for over an hour.

## Watch out
Live runs re-read the user config on their own pinned release. Check any new rule spelling against the installed release's validator before it goes into user config. This was planned when the note was written, not yet merged.

In the code:
- claude/opus-latest@low and codex/luna-latest@high pass route_policy.validate_user_policy on 3.61.17 and match no model there
- claude/anthropic/claude-opus@low fails it with "invalid route"
- issue #1847, Office run 21bfc986
The re-pin copies whatever the config file says at that moment, so a run started in the same seconds would pin the temporary value. Ask before touching the shared file; this approval covered one run only.

- office config --run <id> --apply-verification --quote "<words>"
- .auto-office/config.yaml, verification.check_timeout_seconds (untracked, local)
- a check cut off by the limit shows as exit 124 in the integration evidence
The direct run skips the adapter validation that the validate script does at its end. Run that separately on the same commit. The scoped PR check (`scripts/validate.sh --pr`) is a separate path and is not affected.
