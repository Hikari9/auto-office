# Storage locking

Every write transaction on runs.db says which run it writes and which cross-run rules it relies on:

```python
with db.transaction(con, run["id"], rules=(storage_rules.ROUTE_COOLDOWNS,)):
    ...
```

SQLite has one writer for the whole file, so it ignores the scope. A backend that serves writers in parallel locks by it, which makes a wrong scope invisible to any SQLite run. `tests/test_transaction_scopes.py` therefore reads the source and checks it against this document.

## Scopes

| Scope in the inventory | Lock held |
|---|---|
| `run` | The machine lock shared, then this run's lock exclusive. |
| `run + rules` | The same, then each named rule's lock, in the order of `storage_rules.ORDER`. |
| rules only | The machine lock shared, then the rules' locks. No run lock: the transaction writes rows that no run owns. |
| `machine` | The machine lock exclusive. Every other writer waits. |
| `caller's` | A wrapper that passes on the scope it was given. |

## Cross-run rules

Runs share the rows below, so a run's own lock does not protect them. A transaction that reads them and then writes names the rule, which is then held from before the read.

| Id | Rule | What it protects |
|---|---|---|
| X1 | `route-cooldowns` | Route cooldowns and their resets. |
| X2 | `route-concurrency` | The count of live dispatches per route and the daily budget. Route selection counts outside any lock, so the launch transaction counts again (`routing.filled_since`) before it records the dispatch. |
| X3 | `route-probes` | One probe in flight per key. |
| X4 | `trial-limits` | Hydrogen and Helium trial and canary limits. |
| X5 | `session-binding` | A harness session or pane belongs to one run, and so does a root wake binding. |
| X6 | `override-receipts` | A route override receipt is used once. |
| X7 | `route-learning` | Route audit compaction, learned eligibility, attributions and trial events. |
| X8 | `queue` | Queue-wide state and issue items. |
| X9 | `repository` | Runs that share a repository: start, settle, land, close and prune. |
| X10 | `capability-trust` | Capability proofs and adapter trust acts. |
| X11 | `web-commands` | Web command receipts. |
| X12 | machine lock | Schema migration and the backend move. |

No rule beyond X1 to X12 was needed. `storage_rules.py` adds three combinations that several sites share:

| Name | Rules | Used when a transaction |
|---|---|---|
| `DISPATCHING` | X1, X2, X4, X5, X6, X7 | may pick a route and record a dispatch, or record the harness session of one |
| `TRIAL_EVENTS` | X4, X7 | moves a launch trial on and appends its trial event |
| `RUN_END` | X4, X5, X7, X9 | ends a run |

## Conventions

- A nested transaction runs inside its caller's. The outer scope must cover it: the same run, and every rule it asks for. Widen the outer scope when it does not.
- The inventory names a site by module, function and scope, not by line, so moving code does not change it.
- Claims of outbox jobs need no rule. A claim is a compare-and-set under the job's run lock.
- Ids that are unique across runs need no rule.
- `route_learning.compact_route_audit_all` rewrites old `route_audit` rows of every run under `route-learning` alone. A run only appends new rows.
- `lifecycle.start` records `run.successor` on the earlier run in a second transaction, under that run's lock.
- A run expression can be empty at run time: a probe reservation without a run, or a queue item with no run. Such a transaction holds only its rules.
- `economics.ingest` can update a `usage_events` row another run recorded. It is one upsert keyed on harness, session, turn and event, so the row lock is enough.
- Events are followed per run. The run lock keeps their sequence numbers in commit order within a run.
- Outside `office.storage`, `BEGIN` only starts a deferred read snapshot (`context_snapshot.snapshot`, `web.observer.read_snapshot`). A write starts with `db.transaction`.
- No run owns an adapter trust act, so `scoring.record_trust_acts` holds `capability-trust` alone. A caller with a transaction already open holds that rule itself; no caller in `src/office` does today. Hold on SQLite: 0.36 ms median, 1.42 ms worst of 20 two-act batches, timed from the lock to the end of the block (2026-12-23, load average 15).
- Check slots, job locks, the quota cache and the landing lock are file locks, not database locks.

## Notes for a parallel backend

- `economics`, `route_learning` and `route_override` create their tables on first use, sometimes inside a run-scoped transaction. Two runs creating a table for the first time can collide on a server backend.
- `prune._prune_one` runs git inside its transaction, so it holds the repository rule for that long.

## Machine-wide sites

| Module | Function | Why it needs every writer to wait | Hold time on SQLite |
|---|---|---|---|
| `storage.sqlite` | `SqliteBackend.migrate` | X12: it changes the schema every run reads and writes. It takes the lock only when the schema is behind. | 110 ms median, 437 ms worst of 20 opens of a new database, timed around the whole connect (2026-12-22, load average 32) |

The backend move (X12) has no transaction site yet.

## Inventory

<!-- inventory -->

| Module | Function | Run | Scope | Sites |
|---|---|---|---|---|
| `amend` | `_apply_contract_text` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `_contract` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `_ordinary` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `_requirements_change` | `run['id']` | `run + DISPATCHING` | 1 |
| `amend` | `ack` | `run['id']` | `run` | 1 |
| `amend` | `amend` | `run['id']` | `run` | 1 |
| `amend` | `confirm_launch_deliveries` | `run['id']` | `run` | 1 |
| `amend` | `pending_block` | `run['id']` | `run` | 1 |
| `amend` | `pending_messages` | `run['id']` | `run` | 1 |
| `authority` | `_authorize` | `run['id']` | `run` | 1 |
| `authority` | `_envelope_entry` | `run['id']` | `run` | 1 |
| `authority` | `_record` | `run['id']` | `run` | 1 |
| `authority` | `_visual_verdict` | `run['id']` | `run + DISPATCHING` | 1 |
| `authority` | `_waive` | `run['id']` | `run + DISPATCHING` | 1 |
| `batch_landing` | `_mark_task_merged` | `run['id']` | `run` | 1 |
| `benchmarks` | `brief` | `run['id']` | `run` | 1 |
| `benchmarks` | `submit` | `run['id']` | `run` | 2 |
| `board_card` | `_save_card` | `run_id` | `run` | 1 |
| `board_card` | `attach_at_start` | `run_id` | `run` | 1 |
| `board_card` | `link` | `run_id` | `run` | 1 |
| `board_card` | `publish` | `run_id` | `run` | 1 |
| `board_card` | `sweep` | `run['id']` | `run` | 1 |
| `clean_restack` | `job_restack` | `run['id']` | `run + DISPATCHING` | 1 |
| `cleanup` | `_record` | `run['id']` | `run` | 1 |
| `commands` | `record` | `-` | `web-commands` | 1 |
| `commands` | `recover_interrupted` | `-` | `web-commands` | 1 |
| `commands` | `transition` | `-` | `web-commands` | 1 |
| `configcmd` | `apply_run_quota` | `run['id']` | `run` | 1 |
| `configcmd` | `apply_run_routing` | `run['id']` | `run` | 1 |
| `configcmd` | `apply_run_verification` | `run['id']` | `run` | 1 |
| `configcmd` | `run_set` | `run['id']` | `run` | 1 |
| `conformance` | `probe_vision` | `run['id']` | `run + capability-trust` | 1 |
| `conformance` | `probe_vision` | `run['id']` | `run + route-concurrency` | 1 |
| `convergence` | `_finish_lane_review` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `_review_stalled` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `_visual_blocked` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `cap_waive` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `decide` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `disposition` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `fallback_review` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `job_converge` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `job_convergence_review` | `run['id']` | `run` | 1 |
| `convergence` | `job_lane_visual` | `run['id']` | `run` | 4 |
| `convergence` | `job_lane_visual` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `review_only` | `run['id']` | `run + DISPATCHING` | 1 |
| `convergence` | `revoke_lane_gate` | `run['id']` | `run` | 1 |
| `convergence` | `revoke_lane_gate` | `run['id']` | `run + session-binding` | 1 |
| `convergence` | `waive_kinds` | `run['id']` | `run + DISPATCHING` | 1 |
| `ctx_alert` | `_notice` | `run['id']` | `run` | 1 |
| `db` | `try_transaction` | `-` | `caller's` | 1 |
| `discovery` | `_end_stale_bindings` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `_amendment_undelivered` | `run['id']` | `run` | 1 |
| `dispatch` | `_cancel_pending_launch` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `_claim_supervisor` | `run['id']` | `run` | 1 |
| `dispatch` | `_end_dispatch` | `run['id']` | `run` | 1 |
| `dispatch` | `_end_dispatch` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `_end_inline` | `run['id']` | `run` | 1 |
| `dispatch` | `_fence_integrate_jobs` | `run['id']` | `run` | 1 |
| `dispatch` | `_finish` | `owner` | `run + DISPATCHING` | 1 |
| `dispatch` | `_hc_supervise` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `_herdr_agent_start` | `run['id']` | `run` | 1 |
| `dispatch` | `_launch_notice` | `run['id']` | `run` | 1 |
| `dispatch` | `_mark` | `owner` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `_planner_continuation` | `run['id']` | `run` | 1 |
| `dispatch` | `_record_account_answer` | `run['id']` | `run` | 1 |
| `dispatch` | `_record_auto_trust` | `run['id']` | `run` | 1 |
| `dispatch` | `_record_launch` | `run['id']` | `run + TRIAL_EVENTS + session-binding` | 1 |
| `dispatch` | `_recovery_blocked` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `_revoke_task` | `run['id']` | `run` | 1 |
| `dispatch` | `_set_dispatch` | `d['run_id']` | `run + session-binding` | 1 |
| `dispatch` | `_trial_recovery` | `run['id']` | `run + DISPATCHING` | 1 |
| `dispatch` | `_trial_recovery` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `dispatch` | `dispatch` | `run['id']` | `run + DISPATCHING` | 1 |
| `dispatch` | `job_launch_agent` | `run['id']` | `run` | 4 |
| `dispatch` | `job_notify_worker` | `run['id']` | `run` | 2 |
| `dispatch` | `job_route_fallback` | `run['id']` | `run + DISPATCHING` | 1 |
| `dispatch` | `launch` | `run['id']` | `run` | 1 |
| `dispatch` | `queue_route_wait` | `run['id']` | `run` | 1 |
| `dispatch` | `reap_orphans` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `record_session` | `run['id']` | `run + session-binding` | 1 |
| `dispatch` | `release_recovered_cooldowns` | `-` | `route-cooldowns` | 1 |
| `dispatch` | `revoke_integration` | `run['id']` | `run + session-binding` | 1 |
| `doctor` | `_probe_all` | `run_id` | `run` | 1 |
| `economics` | `ingest` | `run['id']` | `run` | 2 |
| `executor_context` | `_acknowledge` | `run['id']` | `run` | 1 |
| `executor_context` | `_clear_episode` | `d['run_id']` | `run` | 1 |
| `executor_context` | `_rotate` | `run['id']` | `run` | 1 |
| `executor_context` | `_set_threshold` | `run['id']` | `run` | 1 |
| `executor_context` | `_skip` | `run['id']` | `run` | 1 |
| `executor_context` | `check` | `current[0]['id']` | `run` | 1 |
| `executor_context` | `job_rotate` | `run['id']` | `run` | 1 |
| `executor_context` | `job_rotate` | `run['id']` | `run + DISPATCHING` | 1 |
| `fastlane` | `watch_files` | `run['id']` | `run` | 1 |
| `gates` | `_finish_review_job` | `run['id']` | `run + DISPATCHING` | 1 |
| `gates` | `_note_headless_reviewer` | `run['id']` | `run` | 1 |
| `gates` | `_record_quota_wall` | `run['id']` | `run + route-cooldowns` | 1 |
| `gates` | `_record_reviewer_packet` | `run['id']` | `run` | 1 |
| `gates` | `_reprompt_until_valid` | `run['id']` | `run` | 2 |
| `gates` | `_review_attempt` | `run['id']` | `run` | 3 |
| `gates` | `_review_attempt` | `run['id']` | `run + route-concurrency` | 2 |
| `gates` | `_review_attempt` | `run['id']` | `run + session-binding` | 1 |
| `gates` | `_reviewer_resume` | `run['id']` | `run` | 1 |
| `gates` | `_run_commands` | `run['id']` | `run` | 2 |
| `gates` | `_settle_review` | `run['id']` | `run` | 8 |
| `gates` | `_settle_review.failed` | `run['id']` | `run` | 1 |
| `gates` | `_settle_review.pointer_retry` | `run['id']` | `run` | 1 |
| `gates` | `await_canary` | `run['id']` | `run` | 2 |
| `gates` | `job_run_checks` | `run['id']` | `run` | 1 |
| `gates` | `job_run_checks` | `run['id']` | `run + DISPATCHING` | 1 |
| `gates` | `orchestrator_task_review` | `run['id']` | `run + DISPATCHING` | 1 |
| `gates` | `preexisting_failures` | `run['id']` | `run` | 1 |
| `gates` | `queue_review_fallback` | `run['id']` | `run` | 1 |
| `gates` | `queue_review_supervise` | `run['id']` | `run` | 1 |
| `gates` | `release_launched_review` | `run['id']` | `run` | 1 |
| `gates` | `review_only` | `run['id']` | `run` | 1 |
| `guide` | `_idle_executors` | `run['id']` | `run` | 1 |
| `guide` | `_usage_limit_stall` | `run['id']` | `run + route-cooldowns` | 1 |
| `guide` | `piggyback` | `run['id']` | `run` | 1 |
| `guide` | `status` | `run['id']` | `run` | 2 |
| `guide` | `wait` | `run['id']` | `run` | 4 |
| `hooks` | `_bound` | `run['id']` | `run` | 1 |
| `integration` | `_accept_composed` | `run['id']` | `run` | 1 |
| `integration` | `_gate` | `run['id']` | `run` | 1 |
| `integration` | `_integrate` | `run['id']` | `run` | 9 |
| `integration` | `_review_composed` | `run['id']` | `run` | 4 |
| `integration` | `job_integration_review` | `run['id']` | `run` | 1 |
| `jobs` | `_retire` | `run['id']` | `run + TRIAL_EVENTS` | 1 |
| `jobs` | `_run_attempt` | `run['id']` | `run` | 1 |
| `jobs` | `_run_attempt` | `run['id']` | `run + DISPATCHING` | 1 |
| `jobs` | `_stale` | `run['id']` | `run` | 1 |
| `jobs` | `_supervise_locked` | `run_id` | `run + DISPATCHING` | 1 |
| `jobs` | `cancel_run_jobs` | `run_id` | `run` | 1 |
| `jobs` | `execute` | `row['run_id']` | `run` | 1 |
| `jobs` | `kick` | `run_id` | `run + DISPATCHING` | 1 |
| `jobs` | `run_pending` | `rid` | `run + DISPATCHING` | 1 |
| `jobs` | `stop_cancelled_jobs` | `row['run_id']` | `run` | 1 |
| `land` | `_authorize` | `run['id']` | `run` | 1 |
| `land` | `_deploy` | `run['id']` | `run` | 2 |
| `land` | `_merge_all` | `run['id']` | `run` | 3 |
| `land` | `_post_approval` | `run['id']` | `run` | 1 |
| `land` | `_rebase_locked` | `run['id']` | `run + repository` | 1 |
| `land` | `_record` | `run['id']` | `run + repository` | 1 |
| `land` | `_record_deployed` | `run['id']` | `run + repository` | 1 |
| `land` | `_recover_conflicting` | `run['id']` | `run` | 2 |
| `land` | `_restack` | `run['id']` | `run` | 2 |
| `land` | `job_auto_rebase.block` | `run['id']` | `run` | 1 |
| `landing_recovery` | `_checks` | `run['id']` | `run` | 1 |
| `landing_recovery` | `_reclaim_checks` | `run['id']` | `run + DISPATCHING` | 1 |
| `landing_recovery` | `job_verify` | `run['id']` | `run` | 2 |
| `landing_recovery` | `prove` | `run['id']` | `run` | 1 |
| `lifecycle` | `_close_landed_externally` | `run['id']` | `run` | 1 |
| `lifecycle` | `_close_landed_externally` | `run['id']` | `run + RUN_END` | 1 |
| `lifecycle` | `abandon` | `run['id']` | `run + RUN_END` | 1 |
| `lifecycle` | `close` | `run['id']` | `run` | 1 |
| `lifecycle` | `close` | `run['id']` | `run + RUN_END` | 1 |
| `lifecycle` | `resume` | `run['id']` | `run + DISPATCHING + repository` | 1 |
| `lifecycle` | `settle` | `run['id']` | `run + DISPATCHING + repository` | 1 |
| `lifecycle` | `settle_repository` | `run['id']` | `run + repository` | 1 |
| `lifecycle` | `start` | `run_id` | `run + DISPATCHING + repository` | 1 |
| `lifecycle` | `start` | `source['id']` | `run` | 1 |
| `plans` | `_repin_open_review` | `run['id']` | `run + session-binding` | 1 |
| `plans` | `job_plan_review` | `run['id']` | `run + DISPATCHING` | 1 |
| `plans` | `request_review` | `run['id']` | `run + session-binding` | 1 |
| `plans` | `show_diagram` | `run['id']` | `run + route-learning` | 1 |
| `plans` | `submit_plan` | `run['id']` | `run + DISPATCHING` | 1 |
| `preflight` | `_signal` | `run['id']` | `run` | 1 |
| `prompting` | `_queue` | `run['id']` | `run` | 1 |
| `prompting` | `prompt` | `run['id']` | `run` | 1 |
| `prs` | `_publish` | `run['id']` | `run` | 1 |
| `prs` | `ensure_pr` | `run['id']` | `run` | 1 |
| `prs` | `job_pr_sync` | `run['id']` | `run` | 1 |
| `prs` | `settings` | `run['id']` | `run` | 1 |
| `prune` | `_prune_one` | `run_id` | `run + repository` | 1 |
| `prune` | `_prune_one` | `run_id` | `run + session-binding + repository` | 1 |
| `questions` | `_answer_ended` | `run['id']` | `run` | 1 |
| `questions` | `_record` | `run['id']` | `run` | 1 |
| `questions` | `answer` | `run['id']` | `run` | 1 |
| `questions` | `scan` | `run['id']` | `run` | 1 |
| `queuecmd` | `_item_transaction` | `run_id` | `run + queue` | 1 |
| `queuecmd` | `add` | `-` | `queue` | 1 |
| `queuecmd` | `auto` | `run_id` | `run + queue` | 1 |
| `raising` | `_report_defect` | `run['id']` | `run` | 1 |
| `raising` | `answer` | `run['id']` | `run` | 1 |
| `raising` | `close_stale` | `run['id']` | `run` | 1 |
| `raising` | `record` | `run['id']` | `run` | 1 |
| `raising` | `report` | `run['id']` | `run` | 1 |
| `raising` | `resolve_defect` | `run['id']` | `run + session-binding` | 1 |
| `rerun` | `_rerun_locked` | `run['id']` | `run + DISPATCHING` | 1 |
| `review_submit` | `record_fallback` | `run['id']` | `run` | 1 |
| `review_submit` | `submit` | `run['id']` | `run` | 1 |
| `root_wake` | `_attach_native` | `run['id']` | `run + session-binding` | 1 |
| `root_wake` | `_claim` | `rid` | `run` | 1 |
| `root_wake` | `_expire_claims` | `run_id` | `run` | 1 |
| `root_wake` | `_finish` | `run_id` | `run` | 1 |
| `root_wake` | `_hold_busy` | `run_id` | `run` | 1 |
| `root_wake` | `_recover_reinstall` | `run['id']` | `run` | 1 |
| `root_wake` | `apply_pending` | `run_id` | `run` | 1 |
| `root_wake` | `attach` | `run['id']` | `run` | 1 |
| `root_wake` | `attach` | `run['id']` | `run + session-binding` | 1 |
| `root_wake` | `ensure` | `run['id']` | `run` | 1 |
| `root_wake` | `native_prompt_started` | `run_id` | `run` | 1 |
| `root_wake` | `native_stop_hook` | `run['id']` | `run` | 2 |
| `root_wake` | `observe` | `run['id']` | `run` | 1 |
| `root_wake` | `reconcile` | `run['id']` | `run` | 2 |
| `root_wake` | `record_root_activity` | `run['id']` | `run` | 1 |
| `root_wake` | `watchdog_tick` | `run['id']` | `run` | 2 |
| `route_learning` | `compact_route_audit_all` | `-` | `route-learning` | 1 |
| `route_override` | `issue` | `run_id` | `run + override-receipts` | 1 |
| `route_override` | `revoke` | `owner['run_id']` | `run + override-receipts` | 1 |
| `route_probe` | `_close` | `_first(owner)` | `run + route-probes + trial-limits` | 1 |
| `route_probe` | `_record` | `run_id` | `run + route-probes + trial-limits` | 1 |
| `route_probe` | `_reserve` | `run_id` | `run + route-probes + trial-limits` | 1 |
| `routechange` | `_clear_declared` | `run['id']` | `run` | 1 |
| `routechange` | `_declare` | `run['id']` | `run` | 1 |
| `routechange` | `change_route` | `run['id']` | `run + DISPATCHING` | 1 |
| `routechange` | `sweep_recovered` | `run['id']` | `run` | 1 |
| `routecmd` | `cooldown` | `-` | `route-cooldowns + route-learning` | 1 |
| `run_options` | `amend` | `run['id']` | `run` | 1 |
| `scoring` | `record_trust_acts` | `-` | `capability-trust` | 1 |
| `self_review_proof` | `gate` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `_prepare` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `_queue_compose` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `_record` | `run['id']` | `run` | 1 |
| `self_review_subagents` | `job_subagent_review` | `run['id']` | `run` | 1 |
| `startup` | `_abandon_dead` | `run['id']` | `run` | 1 |
| `startup` | `_close` | `run['id']` | `run` | 1 |
| `startup` | `_notify` | `run['id']` | `run` | 1 |
| `startup` | `_update` | `owner['run_id']` | `run` | 1 |
| `startup` | `answer` | `run['id']` | `run` | 2 |
| `startup` | `hold` | `run['id']` | `run` | 1 |
| `startup` | `report` | `run['id']` | `run` | 1 |
| `storage.sqlite` | `SqliteBackend.migrate` | `-` | `machine` | 1 |
| `submit` | `request_scope_change` | `run['id']` | `run` | 1 |
| `submit` | `submit` | `run['id']` | `run` | 1 |
| `submit` | `submit_revision` | `run['id']` | `run` | 2 |
| `submit` | `submit_revision` | `run['id']` | `run + DISPATCHING` | 2 |
| `upgrade` | `upgrade` | `run['id']` | `run` | 1 |
| `visual` | `_ingest_visual_outcome` | `run['id']` | `run` | 1 |
| `visual` | `_ingest_visual_outcome` | `run['id']` | `run + DISPATCHING` | 1 |
| `visual` | `_record_reclaim` | `run['id']` | `run` | 1 |
| `visual` | `capture_all` | `run['id']` | `run` | 3 |
| `visual` | `job_capture` | `run['id']` | `run` | 3 |
| `visual` | `job_capture` | `run['id']` | `run + DISPATCHING` | 4 |
| `visual` | `job_visual_review` | `run['id']` | `run + DISPATCHING` | 2 |
| `visual` | `record_reviewer_launch` | `run['id']` | `run` | 1 |
| `watchdog` | `_store` | `run_id` | `run` | 2 |
| `web.fixtures` | `_add_resumable_run` | `run_id` | `run` | 1 |
| `web.synthetic` | `build_workspace` | `run_id` | `run + route-concurrency + session-binding` | 1 |
| `worktree_setup` | `record` | `run['id']` | `run` | 1 |
| `xl_review` | `_record_goldfish` | `run['id']` | `run` | 1 |
| `xl_review` | `audit_plan` | `run['id']` | `run` | 1 |
| `xl_review` | `audit_plan_job` | `run['id']` | `run` | 1 |
