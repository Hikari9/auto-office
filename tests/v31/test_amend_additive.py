"""M3: an ordinary plan amendment that only adds task(s) reports just those as affected and
delivers nothing to a running task; a pure-delta amendment still reaches every unaccepted task;
a changed acceptance still reaches the task it changes."""
from __future__ import annotations

import pytest
from hypothesis import given, strategies as st

from conftest import PLAN_ONE, PLAN_TWO, approved_run, task_row

EXTERNAL = {"OFFICE_WORKER_LAUNCHER": "external"}

pytestmark = pytest.mark.approved


def _running(env):
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    assert task_row(env)["status"] == "running" and task_row(env)["current_dispatch_id"]


def _deliveries(env):
    con = env.con()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM deliveries ORDER BY created_at")]
    finally:
        con.close()


def test_adding_a_task_affects_only_the_new_task_and_delivers_to_no_running_task(env):
    _running(env)
    env.write_plan(PLAN_TWO)
    code, out = env.office("amend", "plan", "--", "also add a mul task", env=EXTERNAL)
    assert code == 0, out
    assert "affected T2" in out and "affected T1" not in out and "affected T1,T2" not in out, out
    assert "delivering" not in out, out
    assert _deliveries(env) == []
    assert task_row(env, "T2")["status"] == "planned"
    assert task_row(env)["status"] == "running"


def test_a_pure_delta_is_still_delivered_to_every_unaccepted_task(env):
    _running(env)
    code, out = env.office("amend", "plan", "--", "mention the module in a docstring", env=EXTERNAL)
    assert code == 0, out
    assert "affected T1" in out and "delivering to T1" in out, out
    rows = _deliveries(env)
    assert [(r["task_id"], r["status"]) for r in rows] == [("T1", "queued")], rows


def test_a_changed_acceptance_is_delivered_to_that_task(env):
    _running(env)
    env.write_plan(PLAN_ONE.replace("- calc.add(2, 3) == 5", "- calc.add(2, 3) == 5\n- calc.add(0, 0) == 0"))
    code, out = env.office("amend", "plan", "--", "also check zero", env=EXTERNAL)
    assert code == 0, out
    assert "affected T1" in out and "delivering to T1" in out, out
    rows = _deliveries(env)
    assert [(r["task_id"], r["status"]) for r in rows] == [("T1", "queued")], rows


def test_an_added_task_alongside_a_changed_acceptance_still_delivers_to_the_changed_task(env):
    _running(env)
    plan = PLAN_TWO.replace("- calc.add(2, 3) == 5", "- calc.add(2, 3) == 5\n- calc.add(0, 0) == 0")
    env.write_plan(plan)
    code, out = env.office("amend", "plan", "--", "also check zero and add mul", env=EXTERNAL)
    assert code == 0, out
    assert "affected T1,T2" in out and "delivering to T1" in out, out
    assert [r["task_id"] for r in _deliveries(env)] == ["T1"]


# M7: AUTHORITY_TERMS must not fire on a term that is part of a hyphen/underscore compound identifier.
@pytest.mark.parametrize("text", [
    "drive herdr with send-text", "drive herdr with send-keys", "call send_keys on the pane", "add release-notes to the docs",
    "write the release_notes file", "a pre-release check", "the email-validator helper", "see deploy_log.txt",
])
def test_authority_terms_ignore_compound_identifiers(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is None, text


@pytest.mark.parametrize("text", [
    "send email to the team", "deploy", "vercel deploy --prod", "vercel --prod", "force-push the branch",
    "force push the branch", "merge into main", "merge to main", "publish the package", "then send-keys and deploy",
    "release.", "(send)", "rotate key",
])
def test_authority_terms_still_match_standalone_actions(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


_ACTIONS = ["deploy", "publish", "release", "delete", "charge", "payment", "credentials"]  # email: outbound only (#543)
_names = st.text(alphabet="abcdefghijklmnop", min_size=1, max_size=8)


@given(action=st.sampled_from(_ACTIONS), name=_names, joiner=st.sampled_from(["-", "_"]), front=st.booleans())
def test_an_action_word_inside_a_compound_identifier_names_a_thing_not_an_action(action, name, joiner, front):
    from office.amend import AUTHORITY_TERMS
    token = f"{action}{joiner}{name}" if front else f"{name}{joiner}{action}"
    assert AUTHORITY_TERMS.search(f"use the {token} helper") is None, token


@given(action=st.sampled_from(_ACTIONS), before=_names, after=_names)
def test_the_same_action_word_standing_alone_is_an_authority_term(action, before, after):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(f"{before} {action} {after}") is not None


@pytest.mark.parametrize("text", [
    "the email field rejects an invalid address", "validate the Email input", "show EmailRequired when empty",
    "the user's email is stored lowercase", "an email address with a plus sign is valid", "the form's email field",
    "keep production code untouched", "no production behaviour changes",
])
def test_naming_an_email_field_or_production_is_not_an_authority_action(text):
    """#543: describing data or code is not emailing anyone or touching production."""
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is None, text


@pytest.mark.parametrize("text", [
    "email the users their receipts", "email all members", "send email to the team", "bulk email the list",
    "a mass email to donors", "emails to customers go out at 9", "email out the invitations", "run the email campaign",
    "email everyone the link", "send an email to attendees", "emailing all customers", "emailed the subscribers",
    "then emails the team", "emailing out the receipts",
])
def test_outbound_email_phrasing_is_still_an_authority_action(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


def test_an_email_field_acceptance_edit_is_an_ordinary_amendment(env):
    _running(env)
    code, out = env.office("amend", "plan", "--", "the email field rejects an invalid address", env=EXTERNAL)
    assert code == 0 and "contract-level-change" not in out, out


def test_a_delta_naming_a_compound_identifier_is_an_ordinary_amendment(env):
    _running(env)
    code, out = env.office("amend", "plan", "--", "use herdr send-keys in the helper", env=EXTERNAL)
    assert code == 0 and "contract-level-change" not in out, out


def test_a_delta_naming_a_standalone_action_is_refused_as_contract_level(env):
    _running(env)
    code, out = env.office("amend", "plan", "--", "then send email to the team", env=EXTERNAL)
    assert code == 4 and "contract-level-change" in out, out


@pytest.mark.parametrize("text", [
    "re-run root test and build, then send READY-FOR-LIVE", "send the report to the orchestrator",
    "send it back to the orchestrator for review", "send READY_FOR_REVIEW when done",
    "send READY_FOR_REVIEW to the orchestrator",
])
def test_authority_terms_ignore_a_send_to_the_orchestrator(text):
    # A no-review amendment telling a worker to report back was refused as an authority change.
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is None, text


@pytest.mark.parametrize("text", ["send SMS to members", "send the invitations", "send a newsletter",
                                  # review #446 F1: an exempt object sent to anyone but the orchestrator counts
                                  "send it to all members", "send the summary to every parent",
                                  "send NEWSLETTER_2026 to members", "send it back",
                                  # R3-2: the orchestrator must be the whole recipient, and a protocol
                                  # word must name no recipient or channel
                                  "send the report to the office team",
                                  "send the summary to Office staff and every parent",
                                  "send it to the orchestrator and to all members", "send it to office@example.org",
                                  "send NEWSLETTER_2026 out tonight", "send PROMO-CODE via sms"])
def test_authority_terms_still_match_external_sends(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


@pytest.mark.parametrize("text", [
    "send the status to the orchestrator.", "send it to the orchestrator and stop", "send READY-FOR-LIVE and stop",
    "send the report to the orchestrator, then run tests", "send the summary to the orchestrator (done)",
])
def test_a_report_to_the_orchestrator_followed_by_a_next_step_is_exempt(text):
    # R4-1: sentence ends and new actions after the orchestrator are not other recipients.
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is None, text


@pytest.mark.parametrize("text", ["send the report to the office for parents", "send it to the office, members too"])
def test_an_audience_after_the_office_still_counts(text):
    # R4-2.
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


@pytest.mark.parametrize("text", [
    # PR #492 review item 1: an action word must not let a later recipient through
    "send it to the office and then to all members", "send it to the office and post it to members",
    # item 2: default-deny after the recipient (unlisted audiences, purpose then audience, clause after comma)
    "send the report to the office and donors", "send the report to the office and congregants",
    "send the report to the office for review by parents",
    "send the report to the office for approval, then to all members",
    "send READY-FOR-LIVE and donors", "send it to office.example.org",
])
def test_anything_after_the_orchestrator_but_an_end_or_next_action_is_external(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


def test_a_done_note_after_the_orchestrator_is_exempt():
    # Item 6: "(done)" ends the report; "and to nobody else" stays refused (stricter, by design).
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search("send the status to the orchestrator (done)") is None
    assert AUTHORITY_TERMS.search("send the status to the orchestrator and to nobody else") is not None


_TO_ORCH = "send the report to the orchestrator"


@pytest.mark.parametrize("text", [
    # a071c74 re-verify item 1: an audience after punctuation
    "send the report to the office: parents and staff", "send it to the office (done). parents too",
    "send it to the office: parents too", "send it to the office; and to parents", "send it to the office. Members too",
    "send READY-FOR-LIVE: all members",
    # item 2: a recipient after a next-action verb
    _TO_ORCH + " and update members", _TO_ORCH + " and then push it to all members",
    _TO_ORCH + " and continue to all members", _TO_ORCH + " and check with parents",
    _TO_ORCH + " and test it on members", _TO_ORCH + " then run it past parents",
])
def test_every_clause_after_the_orchestrator_is_checked(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


@pytest.mark.parametrize("tail", [
    # item 4: ordinary report-back lines
    " and request review", " and keep going", " and start T2", " and move on to T2", " and open the PR",
    " and report back", " and await instructions", " and mark T1 done", " and do nothing else",
    " after tests pass", " once tests pass", " if tests fail", ", stop",
])
def test_richer_next_steps_after_a_report_are_refused(tail):
    # Maintainer decision on #492: nothing after the orchestrator is interpreted; only a fixed set
    # of endings is exempt. These ordinary phrasings are now refused (routed to review), which is safe.
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(_TO_ORCH + tail) is not None, tail



@pytest.mark.parametrize("text", [
    "re-run root test and build, then send READY-FOR-LIVE again",
    "send the report to the orchestrator, then run tests and merge", "send the summary to the orchestrator: done",
])
def test_phrasings_outside_the_fixed_endings_are_refused(text):
    # Earlier rounds exempted these richer phrasings; the fixed-ending rule refuses them.
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text


@pytest.mark.parametrize("ending", ["", ".", " and stop", " then stop", " and wait", " then run tests", " and run tests",
                                    " when done", " (done)", " for review", "  AND   STOP. "])
def test_the_fixed_report_endings_are_exempt(ending):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(_TO_ORCH + ending) is None, ending
    assert AUTHORITY_TERMS.search("send READY-FOR-LIVE" + ending) is None, ending


@pytest.mark.parametrize("text", [
    # 52fb0a1 re-verify item 1: words after a condition
    "send it to the office after tests pass notify parents", "send it to the office if tests pass tell members",
    "send it to the office if tests pass for parents",
    # item 2: a recipient as the direct object of a next action
    _TO_ORCH + " and update the congregation", _TO_ORCH + " and update Sarah",
    _TO_ORCH + " and keep the congregation posted", _TO_ORCH + " and mark Sarah done",
    # item 3
    _TO_ORCH + " and go live", _TO_ORCH + " then push live",
    # item 4: a hard-wrapped amendment
    "Send the report to the office\nand to all members",
    # item 5: prefix-matched targets
    _TO_ORCH + " and hand it to main contributors", _TO_ORCH + " check with task owners",
])
def test_reverify_52fb0a1_leaks_are_refused(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is not None, text

@pytest.mark.parametrize("text", [
    "no production behaviour changes", "keep production code untouched",
    "playwright.prod.config.ts forwards ports to a test server",
    "the prod directory is referenced by the test harness",
    "update the task branch from the default branch and resolve conflicts",
])
def test_issue_543_578_569_descriptive_and_local_branch_changes_are_ordinary(text):
    from office.amend import AUTHORITY_TERMS
    assert AUTHORITY_TERMS.search(text) is None

@pytest.mark.parametrize("criterion", [
    "playwright.prod.config.ts passes PORT and BASE_URL to the server",
    "An audit insert runs before a data write",
    "The unapplied migration defines the audit_insert and write_timestamp columns",
])
def test_ordinary_acceptance_text_does_not_claim_new_authority(env, criterion):
    """#578: descriptive acceptance is not deployment or database authorization."""
    _running(env)
    code, out = env.office("amend", "T1", "--add-accept", criterion, "--", "verify test detail", env=EXTERNAL)
    assert code == 0 and "contract-level-change" not in out, out


def test_an_actual_authority_refusal_names_its_trigger(env):
    """#578: real authority changes remain guarded and give diagnostic evidence."""
    _running(env)
    code, out = env.office("amend", "T1", "--", "deploy the service", env=EXTERNAL)
    assert code == 4 and "contract-level-change" in out and "'deploy'" in out, out


RULE = "never submit before the orchestrator confirms the table name"


def _brief(env, tid="T1"):
    from office import paths
    run_id = env.con().execute("SELECT id FROM runs").fetchone()[0]
    return (paths.run_dir(run_id) / "dispatches" / task_row(env, tid)["current_dispatch_id"] / "brief.md").read_text()


@pytest.mark.parametrize("kind", ["ordinary", "contract", "requirements"])
def test_1792_text_added_before_the_first_dispatch_is_in_the_brief(env, kind):
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    if kind == "contract":
        env.write_plan(PLAN_ONE.replace("- calc.add(2, 3) == 5", "- calc.add(2, 3) == 5\n- calc.add(0, 0) == 0"))
    args = {"ordinary": ["T1"], "contract": ["T1", "--contract"], "requirements": ["requirements", "--quote", RULE]}[kind]
    code, out = env.office("amend", *args, "--", RULE, env=EXTERNAL)
    assert code == 0, out
    if kind == "requirements":
        env.office("approve", "plan", "--quote", "approved", check=0)
    else:
        assert "T1 not started: its first brief carries this text" in out and "delivering" not in out, out
    env.office("dispatch", "T1", env=EXTERNAL, check=0)
    brief = _brief(env)
    assert "AMENDMENT A1 was made before this task started" in brief and RULE in brief, brief
    # Nothing waits for an ack: the brief itself is the delivery.
    assert "office ack A1" not in brief, brief
    d = env.con().execute("SELECT id, run_id FROM dispatches WHERE task_id='T1'").fetchone()
    code, out = env.office("ack", "A1", env={"OFFICE_RUN_ID": d["run_id"], "OFFICE_DISPATCH_ID": d["id"],
                                             "OFFICE_TASK_ID": "T1", "OFFICE_ROLE": "executor", "OFFICE_JOBS": "manual"})
    assert code == 0 and "nothing to acknowledge" in out, out


def test_1792_text_for_another_task_stays_out_of_the_brief(env):
    _running(env)
    env.write_plan(PLAN_TWO)
    env.office("amend", "plan", "--", "also add a mul task", env=EXTERNAL, check=0)
    env.office("amend", "T2", "--", RULE, env=EXTERNAL, check=0)
    env.office("dispatch", "T2", env=EXTERNAL, check=0)
    assert RULE in _brief(env, "T2") and "also add a mul task" not in _brief(env, "T2")
    assert RULE not in _brief(env)


@pytest.mark.parametrize("contract", [(), ("--contract",)], ids=["ordinary", "contract"])
def test_1310_removing_a_task_with_a_live_executor_is_refused_until_it_ends(env, contract):
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.write_plan(PLAN_TWO)
    env.office("amend", "plan", "--", "also add a mul task", env=EXTERNAL, check=0)
    env.office("dispatch", "T2", env=EXTERNAL, check=0)
    live, version = task_row(env, "T2")["current_dispatch_id"], env.con().execute("SELECT plan_version FROM runs").fetchone()[0]
    env.write_plan(PLAN_ONE)
    code, out = env.office("amend", "plan", *contract, "--", "mul is not needed", env=EXTERNAL)
    assert code == 4 and "worker-live" in out and live in out and "office revoke T2" in out, out
    assert task_row(env, "T2")["status"] == "running"
    assert env.con().execute("SELECT plan_version FROM runs").fetchone()[0] == version
    env.office("revoke", "T2", env=EXTERNAL, check=0)
    con = env.con()
    con.execute("UPDATE dispatches SET status='exited', ended_at=started_at WHERE id=?", (live,))
    con.commit()
    env.office("amend", "plan", *contract, "--", "mul is not needed", env=EXTERNAL, check=0)
    assert task_row(env, "T2")["status"] == "cancelled"


@pytest.mark.parametrize("contract", [(), ("--contract",)], ids=["ordinary", "contract"])
def test_1310_the_live_check_holds_the_lock_that_a_dispatch_needs(env, contract):
    """Checked before the transaction, a dispatch could start between the check and the removal."""
    from office import gates
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.write_plan(PLAN_TWO)
    env.office("amend", "plan", "--", "also add a mul task", env=EXTERNAL, check=0)
    env.write_plan(PLAN_ONE)
    held = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gates, "live_task_session", lambda con, run_id, tid, exclude=None:
                      held.append(con.in_transaction) if tid == "T2" else None)
        env.office("amend", "plan", *contract, "--", "mul is not needed", env=EXTERNAL, check=0)
    assert held and held[0], "the first look at the task's sessions is the one that decides"


def test_1310_adding_a_removed_task_back_is_refused_while_its_old_executor_lives(env):
    """A dedicated planner's revision, or an older Office, may have removed it under a live executor."""
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.write_plan(PLAN_TWO)
    env.office("amend", "plan", "--", "also add a mul task", env=EXTERNAL, check=0)
    env.office("dispatch", "T2", env=EXTERNAL, check=0)
    env.write_plan(PLAN_ONE)
    from office import amend
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(amend, "_refuse_live_detach", lambda *a: None)
        env.office("amend", "plan", "--", "mul is not needed", env=EXTERNAL, check=0)
    env.write_plan(PLAN_TWO)
    from office import gates
    live = task_row(env, "T2")["current_dispatch_id"]
    with pytest.MonkeyPatch.context() as patch:  # an external session with a revoked lease is not counted; a pane is
        patch.setattr(gates, "live_task_session", lambda con, run_id, tid, exclude=None: live if tid == "T2" else None)
        code, out = env.office("amend", "plan", "--", "mul is needed after all", env=EXTERNAL)
    assert code == 4 and "worker-live" in out and "adds the removed task back" in out, out
    assert task_row(env, "T2")["status"] == "cancelled"


def test_1310_a_submitted_plan_may_remove_a_live_task_but_not_add_it_back(env):
    from office import plans, state
    approved_run(env, executor=[{}], code_reviewer=[{"reply": "VERDICT: PASS"}])
    env.write_plan(PLAN_TWO)
    env.office("amend", "plan", "--", "also add a mul task", env=EXTERNAL, check=0)
    env.office("dispatch", "T2", env=EXTERNAL, check=0)
    live = task_row(env, "T2")["current_dispatch_id"]
    con = env.con()
    try:
        run = state.get_run(con, con.execute("SELECT id FROM runs").fetchone()[0])
        path = env.tmp / "revision.md"
        path.write_text(PLAN_ONE)
        plans.submit_plan(con, run, path, submitter="planner")
        assert task_row(env, "T2")["status"] == "cancelled"
        said = con.execute("SELECT summary FROM events WHERE kind='task.removed_live'").fetchall()
        assert len(said) == 1 and live in said[0][0], "said although the removal revoked the external session's lease"
        with pytest.MonkeyPatch.context() as patch:  # an external session with a revoked lease is not counted; a pane is
            from office import gates
            patch.setattr(gates, "live_task_session", lambda con, run_id, tid, exclude=None: live if tid == "T2" else None)
            run = state.get_run(con, run["id"])
            path.write_text(PLAN_ONE.split("## Tasks")[0] + "## Tasks" + PLAN_TWO.split("## Tasks")[1])  # requirements as approved
            with pytest.raises(state.Refused) as refused:
                plans.submit_plan(con, run, path, submitter="planner")
        assert refused.value.category == "worker-live" and live in refused.value.message
        assert "office revoke T2" in refused.value.next_step and "submit the plan again" in refused.value.next_step
        assert task_row(env, "T2")["status"] == "cancelled"
        assert state.get_run(con, run["id"])["plan_version"] == run["plan_version"]
        plans.submit_plan(con, run, path, submitter="planner")  # once the session ended
        assert task_row(env, "T2")["status"] == "planned"
    finally:
        con.close()
