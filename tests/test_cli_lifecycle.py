"""Run the real Bash lifecycle beside a test-only recording helper, with no sbx dependency."""
import fcntl
import json
import os
from pathlib import Path
import pty
import shutil
import subprocess
import tempfile
import unittest

from localvm.snapshot import clean_env
from tests.support import CHECKOUT, CLI, in_terminal

CODEX_TEXT_ARGS = ['--no-alt-screen', '-c', 'tui.copy_on_select="never"']
# The interactive operation receives --resume, --model and --effort first: none by default.
SESSION = ['interactive', 'false', '', '']

FAKE_HOST = '''import fcntl,json,sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
state=json.loads((root/'scenario.json').read_text())
config,instance,op,*args=sys.argv[1:]
with (root/'operations.jsonl').open('a') as out:
 out.write(json.dumps([op,*args])+'\\n')
lock=root/'private state'/('.'+instance+'.lock')
if lock.exists():
 with (root/'holders.jsonl').open('a') as out:
  out.write(json.dumps(lock.read_text().strip())+'\\n')
if state.get('source'):
 held=root/'private state'/('.'+state['source']+'.lock')
 if held.exists():
  with held.open() as probe:
   try:
    fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB); free=True
   except OSError:
    free=False
  with (root/'sources.jsonl').open('a') as out:
   out.write(json.dumps([op,held.read_text().strip(),free])+'\\n')
if op == state.get('fail'):
 sys.exit(19)
if op == 'context':
 values=[root/'fixture.json',root/'private state']
elif op == 'resolve':
 name=args[1] or 't9'
 full=name if name.startswith('demo-') else 'demo-'+name
 values=[full,full[5:],'new' if state.get('new') else 'existing']
elif op == 'resolve-handoff':
 name=args[0] or 't9'
 full=name if name.startswith('demo-') else 'demo-'+name
 source=args[2] if args[2].startswith('demo-') else 'demo-'+args[2]
 values=[full,full[5:],'new' if state.get('new') else 'existing',source,source[5:]]
elif op == 'copy-name':
 remote=next(a.split(':',1)[0] for a in args if ':' in a)
 values=['' if remote=='vm' else remote]
elif op == 'vm-exists':
 values=['no' if state.get('novm') else 'yes']
elif op == 'fields':
 values=[state['agent'],state['phase'],18400,state['id']]
elif op == 'create-args':
 values=['create','--name',instance,'--publish','127.0.0.1:18400:9010','/repo with spaces']
else:
 values=[]
 if op=='record-created': state.update(phase='created',id='owned-id')
 if op=='ready': state['phase']='ready'
 (root/'scenario.json').write_text(json.dumps(state))
for value in values: sys.stdout.buffer.write(str(value).encode()+b'\\0')
'''


class BashLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='bash lifecycle ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'bin').mkdir()
        shutil.copyfile(CLI, self.root / 'bin/localvm')
        (self.root / 'localvm').mkdir()
        (self.root / 'localvm/host.py').write_text(FAKE_HOST)
        (self.root / 'private state').mkdir(mode=0o700)

    def scenario(self, phase='ready', vm_id='owned-id', fail='', mode='snapshot', agent='codex', new=False,
                 novm=False, source=''):
        (self.root / 'scenario.json').write_text(json.dumps(
            {'phase': phase, 'id': vm_id, 'fail': fail, 'mode': mode, 'agent': agent, 'new': new, 'novm': novm,
             'source': source}))
        for name in ('operations.jsonl', 'sources.jsonl'):
            (self.root / name).unlink(missing_ok=True)
        return self.root / 'operations.jsonl'

    def source_locks(self):
        """For each helper call: what the source lock file held, and whether it was free."""
        log = self.root / 'sources.jsonl'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def execute(self, action, *extra, command=None, cwd=None, terminal=None, **scenario):
        """agent and shell refuse without a terminal, so they run on one unless terminal=False."""
        if terminal if terminal is not None else action in ('agent', 'start', 'handoff', 'shell', 'ssh'):
            code, out, err, calls = self.execute_in_terminal(action, *extra, **scenario)
            return subprocess.CompletedProcess([action], code, out, err), calls
        log = self.scenario(**scenario)
        argv = [str(command or self.root / 'bin/localvm'), action, *extra]
        result = subprocess.run(['/bin/bash', *argv], env=clean_env(), capture_output=True, text=True,
                                timeout=10, cwd=cwd)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, calls

    def execute_in_terminal(self, *args, **scenario):
        """Run with stdin and stdout on a pseudo-terminal, as an operator would."""
        log = self.scenario(**scenario)
        result = in_terminal(['/bin/bash', str(self.root / 'bin/localvm'), *args], clean_env(), self.root)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result.returncode, result.stdout, result.stderr, calls

    def assert_stops_at_each_guard(self, action, extra, expected, guards, **kwargs):
        for guard in guards:
            with self.subTest(action=action, guard=guard):
                result, calls = self.execute(action, *extra, fail=guard, **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual([c[0] for c in calls], expected[:expected.index(guard) + 1])

    def test_create_and_bootstrap_order_and_guard_failures(self):
        expected = ['context', 'resolve', 'fields', 'create-guard', 'create-args', 'transport', 'record-created',
                    'network', 'envelope', 'fields', 'seed', 'engine-check', 'ready', 'fields']
        result, calls = self.execute('create', 'demo-test', phase='prepared', vm_id='')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], expected)
        self.assertEqual(calls[1], ['resolve', 'create', 'demo-test', '', 'false'])
        # The helper builds the arguments from the state; Bash passes them on literally.
        self.assertEqual(calls[5], ['transport', 'create', '--name', 'demo-test', '--publish', '127.0.0.1:18400:9010',
                                    '/repo with spaces'])
        self.assertEqual(calls[11], ['engine-check', 'report'])
        self.assertIn('next: localvm agent test', result.stdout)
        self.assert_stops_at_each_guard('create', ['demo-test'], expected, expected[1:-1],
                                        phase='prepared', vm_id='')

    def test_start_orders_envelope_auth_and_engine_before_literal_prompt(self):
        prompt = 'spaces "quotes"\n$(fictive) ; `fictive`'
        result, calls = self.execute('agent', 'demo-test', '--text-terminal', '--prompt', prompt)
        expected = ['context', 'resolve', 'fields', 'create-guard', 'network', 'envelope', 'fields', 'fields',
                    'auth', 'engine-check', 'interactive']
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], expected)
        self.assertEqual(calls[-2], ['engine-check', 'quiet'])
        self.assertEqual(calls[-1], [*SESSION, *CODEX_TEXT_ARGS, '--', prompt])
        self.assertIn('Opening codex in test (demo-test).', result.stdout)
        # On a terminal, the label is bold.
        self.assertTrue(result.stdout.endswith('\n\n\x1b[1mnext:\x1b[0m localvm review test\n'), result.stdout)
        self.assert_stops_at_each_guard('agent', ['demo-test'], expected,
                                        ('resolve', 'create-guard', 'network', 'envelope', 'auth', 'engine-check'))

    def test_start_remains_an_alias_for_agent_including_help_and_options(self):
        result, expected = self.execute('agent', 'test', '--agent', 'codex', '--prompt', 'hello')
        alias, calls = self.execute('start', 'test', '--agent', 'codex', '--prompt', 'hello')
        self.assertEqual((alias.returncode, alias.stdout, alias.stderr, calls),
                         (result.returncode, result.stdout, result.stderr, expected))
        help_text, _ = self.execute('help', 'agent')
        for args in (('help', 'start'), ('start', '--help'), ('start', '-h')):
            alias, calls = self.execute(*args, terminal=False)
            self.assertEqual((alias.returncode, alias.stdout, calls), (0, help_text.stdout, []))

    def test_positional_agents_select_the_provider_without_becoming_an_instance_name(self):
        cases = ((('codex',), '', 'codex'), (('t2', 'codex'), 't2', 'codex'),
                 (('claude',), '', 'claude'), (('demo-t2', 'claude'), 'demo-t2', 'claude'),
                 (('--prompt', 'hello', 'codex'), '', 'codex'))
        for args, name, agent in cases:
            with self.subTest(args=args):
                result, calls = self.execute('agent', *args, agent=agent, new=True, phase='prepared', vm_id='')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls[1], ['resolve', 'agent', name, agent, 'false'])
                self.assertEqual(calls[2], ['prepare', agent, 'HEAD', '', 'false'])
        # The original --agent spelling selects exactly the same launch arguments.
        positional, a = self.execute('agent', 't2', 'codex')
        legacy, b = self.execute('agent', 't2', '--agent', 'codex')
        self.assertEqual((positional.returncode, positional.stdout, a), (legacy.returncode, legacy.stdout, b))

    def test_ambiguous_agent_and_terminal_modes_refuse_before_any_side_effect(self):
        cases = (('codex', 'claude'), ('t2', 'unknown'), ('codex', 't2'),
                 ('codex', '--agent', 'codex'), ('--agent', 'codex', 'claude'),
                 ('codex', '--text-terminal', '--fullscreen'), ('claude', '--fullscreen'))
        for args in cases:
            with self.subTest(args=args):
                result, calls = self.execute('agent', *args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, [])
        result, calls = self.execute('agent', 'codex', terminal=False)
        self.assertIn('needs a terminal', result.stderr)
        self.assertEqual(calls, [])

    def test_resume_model_and_effort_reach_the_session_literally(self):
        result, calls = self.execute('agent', 't2', '--resume', '--model', 'gpt-5.5', '--effort', 'high',
                                     '--prompt', 'go on')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1], ['interactive', 'true', 'gpt-5.5', 'high', *CODEX_TEXT_ARGS, '--', 'go on'])
        for args, message in ((('--model', 'a b'), '--model takes one word'),
                              (('--model', ''), '--model takes one word'),
                              (('--model', 'x' * 65), '--model takes one word'),
                              (('--effort', 'High'), '--effort takes one lowercase word'),
                              (('--effort', '$(id)'), '--effort takes one lowercase word')):
            with self.subTest(args=args):
                result, calls = self.execute('agent', 't2', *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
                self.assertEqual(calls, [])
        # A new instance has no conversation yet: refused after resolution, before the lock or prepare.
        result, calls = self.execute('agent', 't3', 'codex', '--resume', new=True, phase='prepared', vm_id='')
        self.assertEqual(result.returncode, 2)
        self.assertIn('t3 has no conversation to resume yet', result.stderr)
        self.assertEqual([c[0] for c in calls], ['context', 'resolve'])
        self.assertFalse((self.root / 'private state/.demo-t3.lock').exists())

    def test_handoff_to_a_new_instance_reads_the_source_then_creates_carries_and_opens_it(self):
        expected = ['context', 'resolve-handoff', 'handoff-read', 'fields', 'create-guard', 'create-args', 'transport',
                    'record-created', 'network', 'envelope', 'fields', 'seed', 'carry', 'engine-check', 'ready',
                    'fields', 'auth', 'engine-check', 'interactive']
        new = {'new': True, 'phase': 'prepared', 'vm_id': '', 'source': 'demo-t1'}
        result, calls = self.execute('handoff', 'codex', '--from', 't1', **new)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], expected)
        self.assertEqual(calls[1], ['resolve-handoff', '', 'codex', 't1', 'false', 'false'])
        self.assertEqual(calls[2], ['handoff-read', 'demo-t1', 'codex', '', 'false', '', '', '', ''])
        self.assertEqual(calls[-1], [*SESSION, *CODEX_TEXT_ARGS])
        self.assertIn('Opening codex in t9 (demo-t9).', result.stdout)
        self.assertTrue(result.stdout.endswith('\n\n\x1b[1mnext:\x1b[0m\n  localvm review t9\n'
                                               '  localvm stop t1    # optional: frees the memory of t1\n'))
        # The source is locked for the read only, then emptied and released before the VM is created.
        locks = self.source_locks()
        self.assertEqual(locks[0], ['handoff-read', 'handoff', False])
        self.assertEqual(locks[1], ['fields', '', True])
        self.assert_stops_at_each_guard('handoff', ['codex', '--from', 't1'], expected,
                                        ('resolve-handoff', 'handoff-read', 'transport', 'seed', 'carry', 'ready'),
                                        **new)

    def test_handoff_back_to_an_existing_instance_carries_into_it_and_resumes(self):
        expected = ['context', 'resolve-handoff', 'handoff-read', 'fields', 'create-guard', 'network', 'envelope',
                    'fields', 'carry', 'fields', 'auth', 'engine-check', 'interactive']
        result, calls = self.execute('handoff', 't1', '--from', 't2', agent='claude', source='demo-t2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], expected)
        self.assertEqual(calls[-1], SESSION)
        self.assertIn('Opening claude in t1, resuming its last conversation.', result.stdout)
        self.assertIn('  localvm review t1\n  localvm stop t2    # optional: frees the memory of t2\n', result.stdout)

    def test_handoff_options_reach_the_helper_literally(self):
        new = {'new': True, 'phase': 'prepared', 'vm_id': '', 'agent': 'claude'}
        result, calls = self.execute('handoff', 't5', 'claude', '--from', 'demo-t1', '--note', 'generate', '--send',
                                     '--model', 'opus', '--effort', 'max', '--port', '18401', **new)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[1], ['resolve-handoff', 't5', 'claude', 'demo-t1', 'true', 'false'])
        self.assertEqual(calls[2], ['handoff-read', 'demo-t1', 'claude', '18401', 'false', 'generate', 'true', 'opus',
                                    'max'])
        _, legacy = self.execute('handoff', 't5', '--agent', 'claude', '--from', 'demo-t1', '--note', 'generate',
                                 '--send', '--model', 'opus', '--effort', 'max', '--port', '18401', **new)
        self.assertEqual(legacy, calls)
        _, calls = self.execute('handoff', 'codex', '--from', 't1', '--committed-only', **new)
        self.assertEqual(calls[1], ['resolve-handoff', '', 'codex', 't1', 'false', 'true'])
        self.assertEqual(calls[2], ['handoff-read', 'demo-t1', 'codex', '', 'true', '', '', '', ''])

    def test_handoff_refuses_bad_arguments_before_any_helper_call(self):
        cases = (('codex',), ('codex', 'claude', '--from', 't1'), ('codex', '--agent', 'codex', '--from', 't1'),
                 ('t1', 't2', '--from', 't3'), ('codex', '--from', 't1', '--from', 't2'),
                 ('codex', '--from', 't1', '--note', 'maybe'), ('codex', '--from', 't1', '--note', 'none', '--send'),
                 ('codex', '--from', 't1', '--model', 'a b'), ('codex', '--from', 't1', '--effort', 'High'),
                 ('codex', '--from', 't1', '--port', 'x'), ('codex', '--from', 't1', '--resume'),
                 ('codex', '--from', 't1', '--prompt', 'hello'), ('codex', '--from', 't1', '--fullscreen'))
        for args in cases:
            with self.subTest(args=args):
                result, calls = self.execute('handoff', *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn('refused:', result.stderr)
                self.assertEqual(calls, [])
        result, calls = self.execute('handoff', 'codex', '--from', 't1', terminal=False)
        self.assertIn('handoff needs a terminal', result.stderr)
        self.assertEqual(calls, [])
        # Same source and target, clone mode, an unknown source: refused by the resolution, before any lock.
        result, calls = self.execute('handoff', 'codex', '--from', 't1', fail='resolve-handoff')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c[0] for c in calls], ['context', 'resolve-handoff'])
        self.assertFalse(list((self.root / 'private state').glob('.*.lock')))

    def test_handoff_locks_the_target_then_reads_beside_a_source_session_only(self):
        source = self.root / 'private state/.demo-t1.lock'
        for holder, refusal in (('session', ''),
                                ('review', 't1 is in use by localvm review; wait for it to finish, then retry'),
                                ('', 't1 has an operation in progress; wait for it to finish, then retry')):
            with self.subTest(holder=holder), source.open('w') as held:
                held.write(holder + '\n')
                held.flush()
                fcntl.flock(held, fcntl.LOCK_EX)
                result, calls = self.execute('handoff', 'codex', '--from', 't1', new=True, phase='prepared',
                                             vm_id='', source='demo-t1')
                if refusal:
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stderr, f'refused: {refusal}\n')
                    self.assertEqual([c[0] for c in calls], ['context', 'resolve-handoff'])
                    # The target was locked first, and released.
                    self.assertEqual((self.root / 'private state/.demo-t9.lock').read_text(), '')
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(['handoff-read', holder, False], self.source_locks())
                self.assertEqual(source.read_text(), holder + '\n')
        target = self.root / 'private state/.demo-t1.lock'
        with target.open('w') as held:
            held.write('session\n')
            held.flush()
            fcntl.flock(held, fcntl.LOCK_EX)
            result, calls = self.execute('handoff', 't1', '--from', 't2')
            self.assertEqual(result.stderr, 'refused: t1 has an open session; quit it first '
                                            '(its conversation is resumed afterwards)\n')
            self.assertEqual([c[0] for c in calls], ['context', 'resolve-handoff'])

    def test_codex_uses_text_mode_by_default_with_an_explicit_fullscreen_escape(self):
        for args in ((), ('--text-terminal',)):
            result, calls = self.execute('agent', 't2', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls[-1], [*SESSION, *CODEX_TEXT_ARGS])
        result, calls = self.execute('agent', 't2', 'codex', '--fullscreen')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1], [*SESSION, '-c', 'tui.alternate_screen="always"'])

    def test_short_aliases_use_the_same_operations_options_and_help(self):
        cases = (('ls', 'list', ()), ('ls', 'list', ('--names',)),
                 ('cp', 'copy', ('./scan', 't1:data/')), ('ssh', 'shell', ('t1',)))
        for alias, command, args in cases:
            with self.subTest(alias=alias, args=args):
                result, expected = self.execute(command, *args)
                short, calls = self.execute(alias, *args)
                self.assertEqual((short.returncode, short.stdout, short.stderr, calls),
                                 (result.returncode, result.stdout, result.stderr, expected))
                canonical, _ = self.execute('help', command)
                for form in (('help', alias), (alias, '--help'), (alias, '-h')):
                    result, calls = self.execute(*form, terminal=False)
                    self.assertEqual((result.returncode, result.stdout, calls), (0, canonical.stdout, []))

    def test_start_of_a_new_name_prepares_and_creates_under_one_lock(self):
        result, calls = self.execute('agent', 't2', '--agent', 'claude', '--port', '18401', '--commit', 'v1',
                                     phase='prepared', vm_id='', new=True, agent='claude')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls][:7], ['context', 'resolve', 'prepare', 'fields', 'create-guard',
                                                     'create-args', 'transport'])
        self.assertEqual(calls[1], ['resolve', 'agent', 't2', 'claude', 'true'])
        self.assertEqual(calls[2], ['prepare', 'claude', 'v1', '18401', 'false'])
        self.assertEqual(calls[-1], SESSION)
        self.assertNotIn('next: localvm create', result.stdout)
        # An existing instance is not prepared again: resolve decides, and refuses prepare options.
        _, calls = self.execute('agent', phase='ready')
        self.assertEqual(calls[1], ['resolve', 'agent', '', '', 'false'])
        self.assertNotIn('prepare', [c[0] for c in calls])
        result, calls = self.execute('agent', 'test', '--agent', 'codex')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[1], ['resolve', 'agent', 'test', 'codex', 'false'])
        self.assertNotIn('prepare', [c[0] for c in calls])
        self.assertEqual(calls[-1], [*SESSION, *CODEX_TEXT_ARGS])

    def test_every_instance_command_stops_at_each_failed_guard(self):
        scenarios = {
            'stop': (['idle', 'transport'], ()),
            'review': (['quiet', 'envelope', 'review'], ()),
            'apply': (['apply'], ()),
            'destroy': (['vm-exists', 'quiet', 'envelope', 'delete-guard', 'transport', 'removed'],
                        ('--confirm', 'demo-test')),
            'test': (['envelope', 'development'], ()),
            'engine': (['envelope', 'development'], ()),
            'agent-smoke': (['envelope', 'auth', 'engine-check', 'smoke'], ()),
        }
        for action, (sequence, extra) in scenarios.items():
            with self.subTest(action=action):
                expected = ['context', 'resolve', 'fields', *sequence]
                result, calls = self.execute(action, 'demo-test', *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([c[0] for c in calls], expected)
                if action == 'destroy':
                    self.assertEqual(calls[-2], ['transport', 'rm', '--force', 'demo-test'])
                self.assert_stops_at_each_guard(action, ['demo-test', *extra], expected, sequence[:-1])

    def test_lifecycle_commands_end_with_the_next_command_by_short_name(self):
        result, _ = self.execute('stop', 'test')
        self.assertEqual(result.stdout, '\nnext: localvm agent test    # resume\n  or: localvm review test\n')
        result, _ = self.execute('destroy', 'test', '--confirm', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('next: localvm agent codex    # a new instance', result.stdout)
        result, calls = self.execute('prepare', 'test', '--agent', 'claude')
        self.assertIn('next: localvm create test', result.stdout)

    def test_claude_start_relies_on_the_kit_bypass_flag_and_passes_the_prompt_literally(self):
        result, calls = self.execute('agent', 'demo-test', '--prompt', '-x', agent='claude')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1], [*SESSION, '--', '-x'])
        _, calls = self.execute('agent', 'demo-test', agent='claude')
        self.assertEqual(calls[-1], SESSION)

    def test_review_apply_and_status_pass_their_options_literally(self):
        _, calls = self.execute('review', 'demo-test', '--no-pager')
        self.assertEqual(calls[-1], ['review', 'print', 'false'])
        _, calls = self.execute('review', 'demo-test', '--export')
        self.assertEqual(calls[-1], ['review', 'file', 'false'])
        _, calls = self.execute('review', 'demo-test', '--squash')
        self.assertEqual(calls[-1], ['review', '', 'true'])
        result, calls = self.execute('review', 'demo-test', '--export', '--no-pager')
        self.assertEqual(result.returncode, 2)
        self.assertIn('use --no-pager or --export, not both', result.stderr)
        self.assertNotIn(['review', 'file', 'false'], calls)
        _, calls = self.execute('apply', 'demo-test')
        self.assertEqual(calls[-1], ['apply', 'false', '', 'false', 'false'])
        _, calls = self.execute('apply', 'demo-test', '--allow-control-files', '--ref', 'feature/x', '--replace',
                                '--squash')
        self.assertEqual(calls[-1], ['apply', 'true', 'feature/x', 'true', 'true'])
        _, calls = self.execute('status', '--json')
        self.assertEqual(calls[-1], ['status', '--json'])
        _, calls = self.execute('status')
        self.assertEqual(calls[-1], ['status'])

    def test_prepare_defaults_to_head_and_lets_the_helper_choose_name_and_port(self):
        result, calls = self.execute('prepare', 'demo-test', '--agent', 'claude', new=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [['context'], ['resolve', 'prepare', 'demo-test', 'claude', 'false'],
                                 ['prepare', 'claude', 'HEAD', '', 'false']])
        _, calls = self.execute('prepare', '--agent', 'codex', '--commit', 'v1', '--port', '18401',
                                '--committed-only', new=True)
        self.assertEqual(calls[1], ['resolve', 'prepare', '', 'codex', 'true'])
        self.assertEqual(calls[-1], ['prepare', 'codex', 'v1', '18401', 'true'])

    def test_project_commands_take_no_instance_and_no_lock(self):
        for action in ('config', 'list'):
            with self.subTest(action=action):
                result, calls = self.execute(action)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [['context'], [action]])
        for extra in (['edit'], ['--path']):
            with self.subTest(extra=extra):
                result, calls = self.execute('config', *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [['context'], ['config', *extra]])
        self.assertFalse(list((self.root / 'private state').glob('.*.lock')))
        _, calls = self.execute('init', '--mode', 'clone')
        self.assertEqual(calls, [['init', '', 'clone']])
        _, calls = self.execute('init')
        self.assertEqual(calls, [['init', '', 'snapshot']])
        # Both run without a validated configuration: they report problems themselves.
        _, calls = self.execute('doctor')
        self.assertEqual(calls, [['doctor']])
        _, calls = self.execute('list', '--names')
        self.assertEqual(calls, [['names']])
        result, _ = self.execute('doctor', fail='doctor')
        self.assertNotEqual(result.returncode, 0)

    def test_a_failed_resolution_takes_no_lock_and_runs_nothing_else(self):
        result, calls = self.execute('review', fail='resolve')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c[0] for c in calls], ['context', 'resolve'])
        self.assertFalse(list((self.root / 'private state').glob('.*.lock')))

    def test_parser_refuses_before_any_helper_call(self):
        for args in (('prepare', 'demo-a', '--agent', 'other'), ('prepare', 'demo-a'),
                     ('agent', '--agent', 'other'),
                     ('prepare', 'demo-a', '--agent', 'codex', '--port', 'x'),
                     ('prepare', 'demo-a', '--agent', 'codex', '--commit', '--upload-pack=x'),
                     ('test', 'demo-a', '--scope', 'fast'), ('migrate', 'demo-a'), ('export', 'demo-a'),
                     ('check-config',), ('preflight',), ('agent', 'demo-a', '--prompt', 'x', '--prompt', 'y'),
                     ('review', 'demo-a', '--ref', 'x'), ('status', '--verbose'), ('list', '--json'),
                     ('list', 'demo-a'), ('config', '--mode', 'clone'), ('completion', 'zsh'),
                     ('help', 'nope'), ('help', 'agent', 'review'), ('init', '--mode')):
            with self.subTest(args=args):
                result, calls = self.execute(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, [])
                self.assertIn('refused:', result.stderr)

    def test_destroy_confirmation_is_checked_before_the_lock_and_typed_on_a_terminal(self):
        for args in (('destroy', 'test'), ('destroy', 'test', '--confirm', 'other'),
                     ('destroy', 'test', '--confirm', 'demo-other')):
            with self.subTest(args=args):
                result, calls = self.execute(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn('destroy needs --confirm test', result.stderr)
                self.assertEqual([c[0] for c in calls], ['context', 'resolve'])
        for confirmation in ('test', 'demo-test'):
            result, calls = self.execute('destroy', 'test', '--confirm', confirmation)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls[6], ['delete-guard', confirmation])
        # On a terminal, the helper asks for the name at the end of its checks.
        code, _, stderr, calls = self.execute_in_terminal('destroy', 'test')
        self.assertEqual(code, 0, stderr)
        self.assertEqual(calls[6], ['delete-guard', ''])

    def test_forced_destroy_skips_the_start_and_the_work_check(self):
        expected = ['context', 'resolve', 'fields', 'vm-exists', 'force-guard', 'transport', 'removed']
        result, calls = self.execute('destroy', 'test', '--force', '--confirm', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], expected)
        self.assertEqual(calls[4:6], [['force-guard', 'test'], ['transport', 'rm', '--force', 'demo-test']])
        self.assert_stops_at_each_guard('destroy', ['test', '--force', '--confirm', 'test'], expected, expected[3:-1])

    def test_an_instance_without_a_vm_is_only_marked_removed(self):
        expected = ['context', 'resolve', 'fields', 'vm-exists', 'delete-guard', 'removed']
        result, calls = self.execute('destroy', 'test', '--confirm', 'test', phase='prepared', vm_id='', novm=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], expected)
        self.assert_stops_at_each_guard('destroy', ['test', '--confirm', 'test'], expected, expected[3:-1],
                                        phase='prepared', vm_id='', novm=True)

    def test_start_and_shell_without_a_terminal_refuse_before_anything_happens(self):
        for args in (('agent', '--agent', 'claude'), ('agent', 't1'), ('shell',)):
            with self.subTest(args=args):
                result, calls = self.execute(*args, new=args[1:2] == ('--agent',), terminal=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn('needs a terminal', result.stderr)
                self.assertEqual(calls, [])

    def test_a_held_lock_names_the_command_that_holds_it(self):
        lock = self.root / 'private state/.demo-test.lock'
        cases = (('session', 'test is in use by localvm agent (the agent session); quit it first'),
                 ('agent', 'test is in use by localvm agent; wait for it to finish, then retry'),
                 ('review', 'test is in use by localvm review; wait for it to finish, then retry'),
                 ('', 'test has an operation in progress; wait for it to finish, then retry'),
                 ('$(id) x', 'test has an operation in progress; wait for it to finish, then retry'))
        for holder, message in cases:
            with self.subTest(holder=holder), lock.open('w') as held:
                held.write(holder + '\n')
                held.flush()
                fcntl.flock(held, fcntl.LOCK_EX)
                result, calls = self.execute('apply', 'test')
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, f'refused: {message}\n')
                self.assertEqual([c[0] for c in calls], ['context', 'resolve'])
        # The holder records itself (agent says 'session' just before the session opens), then empties
        # the file on exit. The fake helper logs what the lock file held at each step.
        holders = self.root / 'holders.jsonl'
        holders.unlink(missing_ok=True)
        result, _ = self.execute('review', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(map(json.loads, holders.read_text().splitlines()[2:])), {'review'})
        self.assertEqual(lock.read_text(), '')
        holders.unlink()
        result, calls = self.execute('agent', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = [json.loads(line) for line in holders.read_text().splitlines()]
        self.assertEqual((seen[2], seen[-1]), ('agent', 'session'))
        self.assertEqual(calls[-1], [*SESSION, *CODEX_TEXT_ARGS])
        self.assertEqual(lock.read_text(), '')

    def test_only_the_commands_that_write_or_stop_wait_for_an_agent_session(self):
        lock = self.root / 'private state/.demo-test.lock'
        with lock.open('w') as held:
            held.write('session\n')
            held.flush()
            fcntl.flock(held, fcntl.LOCK_EX)
            for args, last in ((('status', 'test'), 'status'), (('serve', 'test'), 'development'),
                               (('shell', 'test'), 'shell'), (('copy', './scan', 'test:data/'), 'copy'),
                               (('agent-smoke', 'test'), 'smoke')):
                with self.subTest(args=args):
                    result, calls = self.execute(*args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls[-1][0], last)
            for args in (('review', 'test'), ('destroy', 'test', '--confirm', 'test'), ('stop', 'test')):
                with self.subTest(args=args):
                    result, calls = self.execute(*args)
                    self.assertEqual(result.stderr, 'refused: test is in use by localvm agent (the agent session); '
                                                    'quit it first\n')
                    self.assertEqual([c[0] for c in calls], ['context', 'resolve'])
            self.assertEqual(lock.read_text(), 'session\n')

    def test_shell_opens_after_the_envelope_without_the_lock(self):
        result, calls = self.execute('shell', 't1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c[0] for c in calls], ['context', 'resolve', 'fields', 'envelope', 'shell'])
        # An open shell never blocks agent, review or any other command.
        self.assertFalse((self.root / 'private state/.demo-t1.lock').exists())
        self.assertIn('\x1b[1mnext:\x1b[0m localvm review t1', result.stdout)
        self.assert_stops_at_each_guard('shell', ['t1'], [c[0] for c in calls], ['resolve', 'envelope'])

    def test_copy_selects_the_endpoint_instance_then_checks_the_envelope(self):
        for source, target, name in (('./data/scan', 't1:data/runs/', 't1'),
                                     ('vm:data/scan', '../exports/', '')):
            result, calls = self.execute('copy', source, target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([c[0] for c in calls], ['context', 'copy-name', 'resolve', 'fields', 'envelope', 'copy'])
            self.assertEqual(calls[2], ['resolve', 'copy', name, '', 'false'])
            self.assertEqual(calls[-1], ['copy', source, target])
        for guard in ('copy-name', 'resolve', 'envelope'):
            result, calls = self.execute('copy', './scan', 't1:data/', fail=guard)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('copy', [c[0] for c in calls])

    def test_text_terminal_for_claude_is_refused_before_anything_is_prepared(self):
        result, calls = self.execute('agent', '--agent', 'claude', '--text-terminal', new=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(calls, [])

    def test_installed_symlink_runs_the_checkout_never_the_current_directory(self):
        elsewhere = self.root / 'installed bin'
        elsewhere.mkdir()
        (elsewhere / 'localvm').symlink_to(self.root / 'bin/localvm')
        decoy = self.root / 'project'
        (decoy / 'localvm').mkdir(parents=True)
        marker = self.root / 'MUST_NOT_EXIST'
        (decoy / 'localvm/host.py').write_text(f'open({str(marker)!r}, "w")\n')
        (decoy / 'json.py').write_text(f'open({str(marker)!r}, "w")\n')
        result, calls = self.execute('list', command=elsewhere / 'localvm', cwd=decoy)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [['context'], ['list']])
        self.assertFalse(marker.exists())

    def test_help_and_completion_need_no_configuration(self):
        result, calls = self.execute('--help')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, [])
        commands = (CHECKOUT / 'docs/commands.md').read_text()
        documented = commands.split('## Synopsis\n\n```\n', 1)[1].split('```', 1)[0]
        self.assertIn(documented.strip(), result.stdout)
        result, _ = self.execute('completion', 'bash')
        self.assertEqual(result.returncode, 0)
        self.assertIn('complete -F _localvm localvm', result.stdout)
        subprocess.run(['/bin/bash', '-n'], input=result.stdout, text=True, check=True)

    def test_every_command_has_its_own_help_with_options_and_an_example(self):
        commands = ('init config doctor init-policy list completion help agent handoff review apply destroy status '
                    'stop prepare create engine build test serve health agent-smoke copy').split()
        overview, _ = self.execute('help')
        for command in commands:
            with self.subTest(command=command):
                self.assertIn(command, overview.stdout)
                forms = [('help', command), (command, '--help'), (command, '-h')]
                if command not in ('help', 'completion', 'init', 'config', 'doctor', 'init-policy', 'list', 'copy'):
                    forms.append((command, 't1', '--help'))
                texts = set()
                for form in forms:
                    result, calls = self.execute(*form)
                    self.assertEqual((result.returncode, calls), (0, []), form)
                    texts.add(result.stdout)
                self.assertEqual(len(texts), 1)
                text = texts.pop()
                self.assertTrue(text.startswith('localvm ' if command not in ('engine', 'build', 'test',
                                                                              'health') else 'localvm engine|'))
                self.assertIn('\nExample: ', text)
        # A literal -h given as a value is never taken for help.
        _, calls = self.execute('agent', 'demo-test', '--prompt', '-h')
        self.assertEqual(calls[-1], [*SESSION, *CODEX_TEXT_ARGS, '--', '-h'])

    def test_completion_offers_instance_names_from_the_state_only_listing(self):
        script = subprocess.run(['/bin/bash', str(self.root / 'bin/localvm'), 'completion', 'bash'],
                                capture_output=True, text=True, env=clean_env()).stdout
        # A stand-in `localvm` on PATH records how completion calls it.
        fake = self.root / 'fake bin'
        fake.mkdir()
        (fake / 'localvm').write_text('#!/bin/sh\necho "$@" >> "$LOG"\necho t1; echo t2\n')
        (fake / 'localvm').chmod(0o755)
        log = self.root / 'completion.log'
        probe = (script + '\nCOMP_WORDS=(localvm review t); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm --config f.json destroy ""); COMP_CWORD=4; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm review t1 --); COMP_CWORD=3; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm ssh t); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm ls --); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm cp copy); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm agent co); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm agent t2 cla); COMP_CWORD=3; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm agent codex co); COMP_CWORD=3; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm agent t2 --model x --e); COMP_CWORD=5; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm agent t2 --model c); COMP_CWORD=4; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm handoff co); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm handoff codex --from ""); COMP_CWORD=4; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm handoff codex --note g); COMP_CWORD=4; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm handoff codex --from t1 --s); COMP_CWORD=5; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm s); COMP_CWORD=1; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm ss); COMP_CWORD=1; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm help l); COMP_CWORD=2; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm ls); COMP_CWORD=1; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm c); COMP_CWORD=1; _localvm; echo "${COMPREPLY[*]}"\n'
                 'COMP_WORDS=(localvm ""); COMP_CWORD=1; _localvm; echo "${COMPREPLY[*]}"\n')
        env = {**clean_env(), 'PATH': f'{fake}:{clean_env()["PATH"]}', 'LOG': str(log)}
        (self.root / 'copy-input').touch()
        out = subprocess.run(['/bin/bash', '-c', probe], capture_output=True, text=True, env=env,
                             cwd=self.root).stdout.splitlines()
        self.assertEqual(out[0], 't1 t2')
        self.assertEqual(out[1].split(), ['t1', 't2', '--confirm', '--force'])
        self.assertEqual(out[2], '--no-pager --export --squash')
        self.assertEqual(out[3], 't1 t2')
        self.assertEqual(out[4], '--names')
        self.assertEqual(out[5], 'copy-input')
        self.assertEqual(out[6], 'codex')
        self.assertEqual(out[7], 'claude')
        self.assertEqual(out[8], '')
        # The model is one free word: the value after --model is never completed nor taken for an agent.
        self.assertEqual(out[9], '--effort')
        self.assertEqual(out[10], '')
        self.assertEqual(out[11], 'codex')
        self.assertEqual(out[12], 't1 t2')
        self.assertEqual(out[13], 'generate')
        self.assertEqual(out[14], '--send')
        # An alias only when the typed word does not also start its command.
        self.assertEqual(out[15].split(), ['status', 'shell', 'stop', 'serve', 'start'])
        self.assertEqual(out[16], 'ssh')
        self.assertEqual(out[17], 'list')
        self.assertEqual(out[18], 'ls')
        self.assertEqual(out[19].split(), ['config', 'completion', 'create', 'copy'])
        self.assertFalse({'ls', 'cp', 'ssh', 'start'} & set(out[20].split()))
        self.assertEqual(log.read_text().splitlines(), ['list --names', '--config f.json list --names',
                                                       'list --names', 'list --names', 'list --names',
                                                       'list --names'])


if __name__ == '__main__':
    unittest.main()
