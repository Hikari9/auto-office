"""Tests that cannot pass on Windows for a documented reason, skipped there only.

Each group is a known Windows limit; the tests keep running on POSIX. Names are `module::test id` exactly as
pytest reports them. A test that is POSIX by nature carries its own `skipif` with the reason instead; this
list is for the few that only a host difference stops.
"""
import sys

WINDOWS_LIMITS = {
    'The hc launcher line is a POSIX sh command line; hc (herdr-core) is untested on Windows (listed Windows limit)': {
        'test_hc_launcher::test_hc_line_runs_the_supervisor_tails_its_log_and_exits_with_its_code',
        'test_hc_launcher::test_hc_line_missing_env_file_exits_without_starting_the_supervisor',
        'test_hc_launcher::test_hc_line_drops_the_herdr_pane_identity_before_the_supervisor_starts',
    },
    "hc's PATH check compares `:`-separated POSIX PATHs read through `/bin/sh` in the hc core; hc is untested on Windows (listed Windows limit)": {
        'test_hc_launcher::test_doctor_lines_report_version_core_and_a_minimal_core_path',
    },
    'the daily sweep is a launchd job (macOS only): its plist carries a `:`-separated POSIX PATH': {
        'test_issue_1393_worktree_lifecycle::test_schedule_plist_is_independent_of_the_callers_path_and_carries_state_home',
    },
    'the fake `du` is a launcher whose shell child keeps the output pipe open after the timeout ends the launcher; a real du.exe has no such child': {
        'test_issue_1393_worktree_lifecycle::test_size_gives_up_on_a_slow_du_without_walking',
        'test_issue_1460_g3b_g4::test_the_worktrees_root_total_is_inexact_once_its_budget_runs_out',
    },
}


def windows_skip_reason(module, name):
    if sys.platform != "win32":
        return None
    key = f"{module}::{name}"
    for reason, names in WINDOWS_LIMITS.items():
        if key in names:
            return reason
    return None
