"""Provider instructions and session-local adapter commands, without launching an agent or sbx."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import uuid
from unittest.mock import patch

from localvm import agent_context, host, vm
from localvm.snapshot import Refusal


class AgentContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / 'workspace'
        self.work.mkdir()
        (self.work / 'AGENTS.md').write_text('project rules\n')
        self.state = {'name': 'demo-t2', 'mode': 'snapshot', 'agent': 'codex', 'phase': 'ready',
                      'workdir': str(self.work), 'base': 'a' * 40, 'port': 18400}

    def test_context_distinguishes_snapshot_clone_and_the_host_merge_boundary(self):
        text = agent_context.instructions(self.state)
        self.assertIn('main branch is not guaranteed', text)
        self.assertIn('Both committed and uncommitted', text)
        self.assertIn('localvm review, localvm apply', text)
        self.assertIn('No project adapter', text)
        clone = agent_context.instructions({**self.state, 'mode': 'clone'})
        self.assertIn('only commits are returned', clone)
        self.assertNotIn('main branch is not guaranteed', clone)

    def test_native_provider_overrides_preserve_literal_text_and_user_prompt(self):
        text = 'quotes " and newlines\n$(must-not-run) `must-not-run` — é 🚀'
        args = agent_context.arguments('codex', text)
        self.assertEqual(tomllib.loads(args[1])['developer_instructions'], text)
        self.assertEqual(agent_context.arguments('claude', text), ['--append-system-prompt', text])
        for agent in ('codex', 'claude'):
            state = {**self.state, 'agent': agent}
            with patch.object(vm, 'require_agent_auth'), patch.object(vm, 'envelope'), \
                    patch.object(vm, 'sbx') as sbx:
                host.instance_operation({}, self.root, state, 'interactive', ['false', '', '', '--', 'literal prompt'])
            args = sbx.call_args.args
            self.assertEqual(args[:4], ('run', '--name', 'demo-t2', '--'))
            self.assertEqual(args[-2:], ('--', 'literal prompt'))
            self.assertIn('developer_instructions=' if agent == 'codex' else '--append-system-prompt',
                          ' '.join(args[4:-2]))
            self.assertTrue(sbx.call_args.kwargs['interactive'])

    def test_resume_model_effort_and_first_message_use_each_cli_spelling_once(self):
        context, extra = ['CONTEXT'], ['--no-alt-screen']
        self.assertEqual(agent_context.launch('codex', context, extra, resume=True, model='gpt-5.5', effort='high',
                                              message='-x'),
                         ['resume', '--last', 'CONTEXT', '--no-alt-screen', '-m', 'gpt-5.5',
                          '-c', 'model_reasoning_effort="high"', '--', '-x'])
        self.assertEqual(agent_context.launch('claude', context, [], resume=True, model='opus', effort='max',
                                              message='go on'),
                         ['--continue', 'CONTEXT', '--model', 'opus', '--effort', 'max', '--', 'go on'])
        for agent in ('codex', 'claude'):
            self.assertEqual(agent_context.launch(agent, context, extra), ['CONTEXT', '--no-alt-screen'])
        for model, effort in (('a b', ''), ('x' * 65, ''), ('', 'High'), ('', 'high"; x="y')):
            with self.subTest(model=model, effort=effort), self.assertRaises(Refusal):
                agent_context.launch('codex', context, [], model=model, effort=effort)
        with patch.object(vm, 'require_agent_auth'), patch.object(vm, 'envelope'), patch.object(vm, 'sbx') as sbx:
            host.instance_operation({}, self.root, {**self.state, 'agent': 'claude'}, 'interactive',
                                    ['true', 'opus', '', '--', 'first'])
        args = sbx.call_args.args
        self.assertEqual(args[4], '--continue')
        self.assertEqual(args[-4:], ('--model', 'opus', '--', 'first'))

    def test_configured_commands_are_dispatched_in_the_workspace_without_editing_project_instructions(self):
        remote = Path('/tmp/localvm-session-' + uuid.uuid4().hex[:10])
        remote.mkdir()
        self.addCleanup(lambda: shutil.rmtree(remote, ignore_errors=True))
        adapter = {'kind': 'commands', **{action: [sys.executable, '-c',
                   'from pathlib import Path;Path("preview-marker").write_text("fresh")']
                   for action in ('build', 'test', 'serve', 'health')}}
        state = {**self.state, 'adapter': adapter}

        def guest(state, *args, **kwargs):
            if args[0] == 'mktemp': return str(remote).encode()
            if args[0] == 'rm': shutil.rmtree(remote)
            return b''

        def sbx(*args, **kwargs):
            self.assertEqual(args[0], 'cp')
            shutil.copyfile(args[1], args[2].split(':', 1)[1])

        with patch.object(vm, 'guest', side_effect=guest), patch.object(vm, 'sbx', side_effect=sbx):
            with agent_context.session(self.root, state) as args:
                text = tomllib.loads(args[1])['developer_instructions']
                self.assertIn(f'python3 {remote}/dev.py serve', text)
                self.assertIn('UID=', text)
                self.assertIn('Source edits or Git commits alone do not update', text)
                # Replace only the Docker probe in this fake VM; the actual runner and env builder execute.
                (remote / 'sandbox_guest_common.py').write_text('def engine(host_id): return {"internal_engine":"fixture"}\n')
                r = subprocess.run([sys.executable, str(remote / 'dev.py'), 'serve'], cwd=self.work,
                                   capture_output=True, timeout=10)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual((self.work / 'preview-marker').read_text(), 'fresh')
                self.assertEqual((self.work / 'AGENTS.md').read_text(), 'project rules\n')
        self.assertFalse(remote.exists())
        self.assertFalse((self.work / 'AGENTS.override.md').exists())

    def test_untrusted_staging_path_is_never_used_or_removed(self):
        with patch.object(vm, 'guest', return_value=b'/tmp/../../unsafe') as guest, patch.object(vm, 'sbx') as sbx:
            with self.assertRaisesRegex(Refusal, 'unrecognized guest session'):
                with agent_context.session(self.root, {**self.state, 'adapter': {'kind': 'commands'}}):
                    pass
            self.assertEqual(guest.call_count, 1)
            sbx.assert_not_called()
