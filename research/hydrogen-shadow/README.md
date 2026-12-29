# Hydrogen shadow-review lane (#1168)

This lane tests whether `agy/gemini-4-hydrogen` (and, since 2026-12-27, `agy/gemini-helium`) reviews code as well as Luna (`codex/gpt-6-luna@high`). It is out of band. Office's own review is the only gate. A shadow verdict never blocks, approves or reroutes anything. Both Hydrogen and Helium now serve the three reviewer roles (`code_reviewer` and `plan_reviewer` at `high`, `visual_reviewer` at `low`) only under the user's exact allow for the role and a fresh exact probe (`hydrogen_trials.route_refusal`); the shadow lane stays independent of that gate.

The AA v5 shadow lane from #862/#1144 (`eval/aa_v5_*`) replays executor calibration against benchmark scores. It has no reviewer launches or review findings, so this lane is separate.

## Files

- `planted/<case>/change.diff` and `truth.yaml`: five realistic patches against real Office code at `planted/BASE`, one seeded defect each (logic, auth, off-by-one, missing test, race). `make_planted.py` regenerates the diffs from a clean checkout of that base.
- `shadow_review.py`: runs one reviewer, read-only, in a detached scratch worktree, with one shared prompt. It writes `results/<case>/<reviewer>.json` and removes the worktree afterwards. Luna runs through `codex exec -s read-only`. Hydrogen and Helium run through `agy --mode plan` at `gemini-4-hydrogen-high` or `gemini-helium-high`.
- `vision/`: Helium vision-probe results (`vision-single-{1,2,3}.json`, `vision-104.json`) and redacted `identity.json`, kept outside `results/` so `scorecard.py` does not glob them.
- `scorecard.py`: computes per-reviewer planted recall, blocker agreement with Luna, false-positive rate and escapes, and writes `SCORECARD.md`.
- `dispositions.yaml`: the orchestrator's accept or reject for each finding, keyed `case -> reviewer -> finding index`.
- `escapes.yaml`: post-merge defects traced to a shadow-reviewed PR, with the reviewers that missed them.

## Per live PR (the next ~10 Office PRs)

1. Let Office run Luna's review as usual and land on Luna's verdict alone.
2. Then run both reviewers through this lane on the same PR so they see the same prompt:

   ```bash
   python3 research/hydrogen-shadow/shadow_review.py --pr <N> --reviewer luna
   python3 research/hydrogen-shadow/shadow_review.py --pr <N> --reviewer hydrogen
   ```

   The shadow Luna run is the comparison baseline. Office's gated Luna review stays the authority.
3. Under `pr-<N>` in `dispositions.yaml`, mark every finding from both reviewers `accept` (a real defect, even if it was not planted) or `reject` (not a real defect).
4. If a defect later surfaces in code a shadow-reviewed PR changed, append it to `escapes.yaml` with `missed_by`.
5. Run `.venv/bin/python research/hydrogen-shadow/scorecard.py` and commit the results, the dispositions and `SCORECARD.md`.

A run that fails (quota, timeout or an unparsed reply) is recorded with its status and left out of the metrics. Re-run it once quota resets.

## Metrics

- **Planted recall:** planted cases where at least one finding matches the truth. A finding matches only when it names the truth's file and either its line is within ±5 or its summary names a `must_mention` term or keyword. A failed planted run (quota, timeout, unparsed) counts as a miss and blocks promotion until it is re-run. Check the listed matches by hand.
- **Blocker agreement with Luna:** cases where both reviewers raise a blocker or major finding in the same file within ±10 lines, or neither raises one.
- **False-positive rate:** rejected findings divided by all findings. A finding that matches a planted truth counts as accepted unless a disposition overrides it.
- **Escapes:** entries in `escapes.yaml` that name the reviewer in `missed_by`.

## Promotion rule

Promote Hydrogen only if, over the planted set plus at least 10 live PRs with every finding dispositioned:

- its planted recall is at least Luna's,
- its escapes are no more than Luna's, and
- its false-positive rate is strictly lower than Luna's.

Anything short of that leaves Hydrogen as it is: a reviewer only under the user's exact allow and a fresh exact probe. Promotion would need a separate change, with its own review.
