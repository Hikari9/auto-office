#!/usr/bin/env python3
import json, os, re, shlex, subprocess, sys, tempfile, unittest, shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class TestHooks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='office-hooks-test-')
        self.repo = Path(self.tmpdir)
        subprocess.run(['git', 'init'], cwd=self.repo, capture_output=True)
        subprocess.run(['git', 'commit', '--allow-empty', '-m', 'init'], cwd=self.repo, capture_output=True)
        self.state_dir = self.repo / '.office'
        self.state_dir.mkdir()
        runtime_dir = self.repo / 'scripts'
        runtime_dir.mkdir()
        (runtime_dir / 'office_runtime.py').write_text('# stand-in for the removed 3.0 runtime path the hook still recognises\n')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _reason(result):
        if not result.stdout.strip():
            return None
        return json.loads(result.stdout)["reason"]

    def _assert_allowed(self, result):
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self._reason(result), None)
        self.assertEqual(result.stdout, '')

    def _assert_blocked(self, result, reason):
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self._reason(result), reason)

    def _write_run(self, phase, state_text=None, approval_quote=None, run_id='run-123', repo_root=None):
        canonical_state = self.repo / 'canonical-state' / run_id
        canonical_state.mkdir(parents=True)
        if state_text is None:
            state = {
                'run_id': run_id,
                'phase': phase,
                'repo_root': str((repo_root or self.repo).resolve()),
            }
            if approval_quote is not None:
                state['approval'] = {'quote': approval_quote}
            state_text = json.dumps(state)
        (canonical_state / 'state.json').write_text(state_text)
        pointer_dir = self.state_dir / 'runs'
        pointer_dir.mkdir(exist_ok=True)
        (pointer_dir / f'{run_id}.ref').write_text(str(canonical_state) + '\n')

    def _run_state_dir(self):
        return self.repo / 'canonical-state' / 'run-123'

    def _trusted_runtime(self):
        return self.repo / 'scripts' / 'office_runtime.py'

    def _approval_command(self, suffix=''):
        return (
            f'python3 {shlex.quote(str(self._trusted_runtime()))} approve-plan '
            f'--state-dir {shlex.quote(str(self._run_state_dir()))} '
            '--approved-by user --quote "I approve this plan."' + suffix
        )

    def _assert_stop_hook_uses_executable_node(self, commands):
        stop_command = next(
            (command for command in commands if 'close_finished_panes.mjs' in command),
            None,
        )
        self.assertIsNotNone(stop_command, 'Stop hook must invoke close_finished_panes.mjs')
        command_parts = shlex.split(stop_command)
        self.assertGreaterEqual(len(command_parts), 2)
        if command_parts[0] == ':':
            # install_hooks.sh found no Node and wrote its documented no-op.
            self.assertIsNone(shutil.which('node'), 'Node is installed but the Stop hook is a no-op')
            return
        node_path = Path(command_parts[0])
        if sys.platform == 'win32' and not node_path.suffix:
            node_path = node_path.with_name(node_path.name + '.exe')  # Git Bash names it C:/Program Files/nodejs/node
        self.assertTrue(node_path.is_file(), f'Node binary does not exist: {node_path}')
        self.assertTrue(os.access(node_path, os.X_OK), f'Node binary is not executable: {node_path}')

    def _run_pre_tool_use(
        self,
        payload,
        cwd=None,
        with_state_dir=True,
        run_id='run-123',
        office_state_dir=None,
    ):
        hook = ROOT / 'scripts' / 'hooks' / 'pre_tool_use.py'
        env = {**os.environ}
        if with_state_dir:
            env['OFFICE_STATE_DIR'] = str(office_state_dir or self.state_dir)
        else:
            env.pop('OFFICE_STATE_DIR', None)
        if run_id is None:
            env.pop('OFFICE_RUN_ID', None)
        else:
            env['OFFICE_RUN_ID'] = run_id
        return subprocess.run(
            [sys.executable, str(hook)],
            cwd=cwd or self.repo,
            env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
        )

    def test_pre_tool_use_no_run_state_allows_mutation(self):
        r = self._run_pre_tool_use({'tool_name': 'Edit', 'tool_input': {'file_path': 'x'}})
        self._assert_allowed(r)

    def test_pre_tool_use_invalid_json_fails_closed(self):
        hook = ROOT / 'scripts' / 'hooks' / 'pre_tool_use.py'
        r = subprocess.run(
            [sys.executable, str(hook)],
            cwd=self.repo,
            env={**os.environ, 'OFFICE_STATE_DIR': str(self.state_dir)},
            input='{not-json',
            capture_output=True,
            text=True,
        )
        self._assert_blocked(r, 'invalid_payload')

    def test_pre_tool_use_intake_blocks_mutation(self):
        self._write_run('intake')
        r = self._run_pre_tool_use({'tool_name': 'Write', 'tool_input': {'file_path': 'x'}})
        self._assert_blocked(r, 'approval_required')
        self.assertIn('approve-plan', r.stdout)
        self.assertIn("phase 'intake'", r.stdout)

    def test_pre_tool_use_planned_blocks_mutation(self):
        self._write_run('planned')
        r = self._run_pre_tool_use({'tool_name': 'NotebookEdit', 'tool_input': {'notebook_path': 'x'}})
        self._assert_blocked(r, 'approval_required')
        self.assertIn('approve-plan', r.stdout)
        self.assertIn("phase 'planned'", r.stdout)

    def test_pre_tool_use_approved_allows_mutation(self):
        self._write_run('approved', approval_quote='I approve this plan.')
        r = self._run_pre_tool_use({'tool_name': 'Edit', 'tool_input': {'file_path': 'x'}})
        self._assert_allowed(r)

    def test_pre_tool_use_single_valid_pointer_without_run_id_allows(self):
        with tempfile.TemporaryDirectory(prefix='office-hooks-canonical-') as canonical_dir:
            canonical_state = Path(canonical_dir)
            (canonical_state / 'state.json').write_text(json.dumps({
                'run_id': 'run-123',
                'phase': 'approved',
                'approval': {'by': 'user', 'quote': 'go'},
            }))
            pointer_dir = self.state_dir / 'runs'
            pointer_dir.mkdir()
            (pointer_dir / 'run-123.ref').write_text(str(canonical_state) + '\n')
            r = self._run_pre_tool_use(
                {'tool_name': 'Edit', 'tool_input': {'file_path': 'x'}},
                run_id=None,
                with_state_dir=False,
            )
        self._assert_allowed(r)

    def test_pre_tool_use_approved_without_quote_blocks_mutation(self):
        self._write_run('approved')
        r = self._run_pre_tool_use({'tool_name': 'Edit', 'tool_input': {'file_path': 'x'}})
        self._assert_blocked(r, 'approval_required')
        self.assertIn('approval.quote', r.stdout)

    def test_pre_tool_use_default_state_is_found_from_repo_root(self):
        self._write_run('planned')
        nested = self.repo / 'nested' / 'directory'
        nested.mkdir(parents=True)
        r = self._run_pre_tool_use(
            {'tool_name': 'Write', 'tool_input': {'file_path': 'x'}},
            cwd=nested,
            with_state_dir=False,
        )
        self._assert_blocked(r, 'approval_required')
        self.assertIn("phase 'planned'", r.stdout)

    def test_pre_tool_use_scratch_write_outside_repository_allows(self):
        r = self._run_pre_tool_use(
            {
                'cwd': '/tmp',
                'tool_name': 'Write',
                'tool_input': {'file_path': '/tmp/scratch.md'},
            },
            cwd=ROOT,
            with_state_dir=False,
        )
        self._assert_allowed(r)

    def test_pre_tool_use_scratch_bash_redirect_outside_repository_allows(self):
        r = self._run_pre_tool_use(
            {
                'cwd': '/tmp',
                'tool_name': 'Bash',
                'tool_input': {'command': 'echo hi > /tmp/x'},
            },
            cwd=ROOT,
            with_state_dir=False,
        )
        self._assert_allowed(r)

    def test_pre_tool_use_plain_git_repository_without_run_allows(self):
        plain_repo = Path(tempfile.mkdtemp(prefix='office-hooks-plain-repo-'))
        (plain_repo / '.git').mkdir()
        try:
            r = self._run_pre_tool_use(
                {'tool_name': 'Write', 'tool_input': {'file_path': 'target.txt'}},
                cwd=plain_repo,
                with_state_dir=False,
            )
        finally:
            shutil.rmtree(plain_repo, ignore_errors=True)
        self._assert_allowed(r)

    def test_pre_tool_use_malformed_target_blocks_when_run_is_active(self):
        self._write_run('planned')
        r = self._run_pre_tool_use(
            {
                'cwd': None,
                'tool_name': 'Write',
                'tool_input': {'file_path': 'target.txt'},
            },
            cwd=self.repo,
            with_state_dir=False,
        )
        self._assert_blocked(r, 'unresolvable_target')

    def test_pre_tool_use_malformed_target_without_run_allows(self):
        plain_repo = Path(tempfile.mkdtemp(prefix='office-hooks-plain-repo-'))
        (plain_repo / '.git').mkdir()
        try:
            r = self._run_pre_tool_use(
                {'cwd': None, 'tool_name': 'Write', 'tool_input': {'file_path': 'target.txt'}},
                cwd=plain_repo,
                with_state_dir=False,
            )
        finally:
            shutil.rmtree(plain_repo, ignore_errors=True)
        self._assert_allowed(r)

    def test_pre_tool_use_payload_cwd_selects_target_repository(self):
        self._write_run('planned')
        unrelated = Path(tempfile.mkdtemp(prefix='office-hooks-unrelated-'))
        (unrelated / '.git').mkdir()
        try:
            r = self._run_pre_tool_use(
                {
                    'cwd': str(self.repo),
                    'tool_name': 'Write',
                    'tool_input': {'file_path': 'target.txt'},
                },
                cwd=unrelated,
                with_state_dir=False,
            )
        finally:
            shutil.rmtree(unrelated, ignore_errors=True)
        self._assert_blocked(r, 'approval_required')
        self.assertIn("phase 'planned'", r.stdout)

    def test_pre_tool_use_file_path_selects_target_repository(self):
        self._write_run('planned')
        unrelated = Path(tempfile.mkdtemp(prefix='office-hooks-unrelated-'))
        (unrelated / '.git').mkdir()
        try:
            r = self._run_pre_tool_use(
                {
                    'tool_name': 'Write',
                    'tool_input': {'file_path': str(self.repo / 'target.txt')},
                },
                cwd=unrelated,
                with_state_dir=False,
            )
        finally:
            shutil.rmtree(unrelated, ignore_errors=True)
        self._assert_blocked(r, 'approval_required')
        self.assertIn("phase 'planned'", r.stdout)

    def test_pre_tool_use_resolves_complete_symlinked_file_target(self):
        self._write_run('planned')
        target = self.repo / 'target.txt'
        target.write_text('target')
        with tempfile.TemporaryDirectory(prefix='office-hooks-links-') as outside_dir:
            link = Path(outside_dir) / 'linked-target.txt'
            link.symlink_to(target)
            r = self._run_pre_tool_use(
                {'tool_name': 'Write', 'tool_input': {'file_path': str(link)}},
                cwd=ROOT,
                with_state_dir=False,
            )
        self._assert_blocked(r, 'approval_required')
        self.assertIn("phase 'planned'", r.stdout)

    def test_pre_tool_use_resolves_symlinked_repository_cwd(self):
        self._write_run('planned')
        with tempfile.TemporaryDirectory(prefix='office-hooks-links-') as outside_dir:
            linked_repo = Path(outside_dir) / 'linked-repo'
            linked_repo.symlink_to(self.repo, target_is_directory=True)
            r = self._run_pre_tool_use(
                {
                    'cwd': str(linked_repo),
                    'tool_name': 'Write',
                    'tool_input': {'file_path': 'target.txt'},
                },
                cwd=ROOT,
                with_state_dir=False,
            )
        self._assert_blocked(r, 'approval_required')

    def test_pre_tool_use_rejects_office_state_dir_redirect(self):
        self._write_run('planned')
        with tempfile.TemporaryDirectory(prefix='office-hooks-attacker-state-') as redirect_dir:
            redirect = Path(redirect_dir)
            redirected_state = redirect / 'run-123'
            redirected_state.mkdir()
            (redirected_state / 'state.json').write_text(json.dumps({
                'run_id': 'run-123',
                'phase': 'approved',
                'approval': {'quote': 'attacker-controlled'},
            }))
            (redirect / 'runs').mkdir()
            (redirect / 'runs' / 'run-123.ref').write_text(str(redirected_state) + '\n')
            r = self._run_pre_tool_use(
                {'tool_name': 'Write', 'tool_input': {'file_path': 'target.txt'}},
                office_state_dir=redirect,
            )
        self._assert_blocked(r, 'state_configuration')
        self.assertIn('state_configuration', r.stdout)

    def test_pre_tool_use_denies_ambiguous_pointers_without_run_id(self):
        self._write_run('planned')
        self._write_run('approved', approval_quote='I approve this plan.', run_id='run-456')
        r = self._run_pre_tool_use(
            {'tool_name': 'Write', 'tool_input': {'file_path': 'target.txt'}},
            run_id=None,
        )
        self._assert_blocked(r, 'ambiguous_run_state')

    def test_pre_tool_use_rejects_run_identity_mismatch(self):
        self._write_run(
            'approved',
            state_text=json.dumps({
                'run_id': 'different-run',
                'phase': 'approved',
                'repo_root': str(self.repo.resolve()),
                'approval': {'quote': 'I approve this plan.'},
            }),
        )
        r = self._run_pre_tool_use({'tool_name': 'Write', 'tool_input': {'file_path': 'target.txt'}})
        self._assert_blocked(r, 'unreadable_run_state')

    def test_pre_tool_use_rejects_run_repository_mismatch(self):
        with tempfile.TemporaryDirectory(prefix='office-hooks-other-repo-') as other_repo_dir:
            self._write_run(
                'approved',
                state_text=json.dumps({
                    'run_id': 'run-123',
                    'phase': 'approved',
                    'repo_root': str(Path(other_repo_dir).resolve()),
                    'approval': {'quote': 'I approve this plan.'},
                }),
            )
            r = self._run_pre_tool_use({'tool_name': 'Write', 'tool_input': {'file_path': 'target.txt'}})
        self._assert_blocked(r, 'unreadable_run_state')

    def test_pre_tool_use_denies_unrecognized_tools_during_unapproved_run(self):
        self._write_run('planned')
        for tool_name in ('apply_patch', 'MultiEdit', 'SomeHarnessEditor'):
            with self.subTest(tool_name=tool_name):
                r = self._run_pre_tool_use(
                    {'tool_name': tool_name, 'tool_input': {'file_path': 'target.txt'}},
                )
                self._assert_blocked(r, 'approval_required')

    def test_pre_tool_use_does_not_inspect_bash(self):
        """Bash is uninspected by decision: references/why-trust-not-enforcement.md.

        These commands mutate. They are allowed below approval because the brief
        governs the executor, not this hook. A future reviewer who finds one of
        these and calls it a bypass should read the reference first.
        """
        self._write_run('planned')
        for command in (
            'rm -rf src',
            'git commit -am wip',
            self._approval_command(' && rm -f victim'),
            'echo pwned > victim',
            'node -p "require(\'fs\').writeFileSync(\'victim\',\'x\')"',
        ):
            with self.subTest(command=command):
                r = self._run_pre_tool_use(
                    {'tool_name': 'Bash', 'tool_input': {'command': command}},
                    cwd=self.repo,
                )
                self._assert_allowed(r)

    def test_pre_tool_use_matcher_excludes_bash(self):
        """The installed matcher must not route Bash to a hook that trusts it."""
        source = (ROOT / 'scripts' / 'hooks' / 'install_hooks.sh').read_text()
        matcher = re.search(r"'PreToolUse': \[\{'matcher': '([^']+)'", source)
        self.assertIsNotNone(matcher, 'PreToolUse matcher not found in install_hooks.sh')
        tools = matcher.group(1).split('|')
        self.assertNotIn('Bash', tools)
        for editor in ('Edit', 'MultiEdit', 'Write', 'NotebookEdit', 'ApplyPatch'):
            self.assertIn(editor, tools)

    def test_pre_tool_use_malformed_state_blocks_mutation(self):
        self._write_run('intake', '{not-json')
        r = self._run_pre_tool_use({'tool_name': 'Write', 'tool_input': {'file_path': 'x'}})
        self._assert_blocked(r, 'unreadable_run_state')
        self.assertIn('fails closed', r.stdout)

    def test_pre_tool_use_non_mutating_tool_allows_with_unapproved_run(self):
        self._write_run('intake')
        r = self._run_pre_tool_use({'tool_name': 'Bash', 'tool_input': {'command': 'git status --short'}})
        self._assert_allowed(r)


    def test_close_panes_idempotent(self):
        close_panes = ROOT / 'scripts' / 'hooks' / 'close_panes.sh'
        env = {**os.environ, 'OFFICE_STATE_DIR': str(self.state_dir)}
        r = subprocess.run([str(close_panes)], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)

import pytest as _pytest  # noqa: E402

pytestmark = _pytest.mark.legacy  # tests the 3.0 scripts/ surface


if __name__ == '__main__':
    unittest.main()
