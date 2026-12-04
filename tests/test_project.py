"""Configuration discovery, init, binding and the real Bash parser against real Git repositories."""
from contextlib import redirect_stderr
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from localvm import host, project, review, vm as dev
from localvm.snapshot import Refusal, clean_env, git
from tests.support import CLI, Workspace, config_data, cwd, in_terminal, make_repo


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.repo = make_repo(self.space.root / 'repo with spaces')
        self.data = config_data(self.repo)
        self.path = self.space.write_config(self.data)

    def cli(self, *args, where=None):
        env = {**clean_env(), **self.space.env}
        if args[:1] in (('agent',), ('start',)):  # Both names require a terminal before anything else.
            return in_terminal(['/bin/bash', str(CLI), *args], env, where or self.repo)
        return subprocess.run(['/bin/bash', str(CLI), *args], capture_output=True, text=True, env=env,
                              timeout=20, cwd=where or self.repo)

    def test_discovery_matches_the_repository_root_from_any_subdirectory(self):
        (self.repo / 'deep/er').mkdir(parents=True)
        self.assertEqual(project.discover(self.repo / 'deep/er'), self.path)
        other = make_repo(self.space.root / 'other')
        with self.assertRaisesRegex(Refusal, 'no configuration for .*localvm init'):
            project.discover(other)
        with self.assertRaisesRegex(Refusal, 'not inside a Git repository'):
            project.discover(self.space.root)

    def test_discovery_refuses_several_matches_and_misnamed_files(self):
        self.space.write_config({**self.data, 'namespace': 'second'})
        with self.assertRaisesRegex(Refusal, 'several configurations'):
            project.discover(self.repo)
        (self.space.projects / 'second.json').unlink()
        self.space.write_config(self.data, name='misnamed')
        with self.assertRaisesRegex(Refusal, 'must be <namespace>.json'):
            project.discover(self.repo)

    def test_state_lives_in_the_private_xdg_state_home_outside_the_repository(self):
        config = project.load(self.path)
        self.assertEqual(config['state_root'], str(self.space.root / 'state/localvm/fixture'))
        with patch.dict(os.environ, {'XDG_STATE_HOME': str(self.repo / '.state')}):
            with self.assertRaisesRegex(Refusal, 'outside the repository'):
                project.load(self.path)
        with patch.dict(os.environ, {'XDG_STATE_HOME': 'relative'}):
            self.assertEqual(project.state_home(), Path.home() / '.local/state/localvm')

    def test_configuration_inside_the_repository_or_with_a_relative_repo_is_refused(self):
        inside = self.repo / 'localvm.json'
        inside.write_text(json.dumps(self.data))
        with self.assertRaisesRegex(Refusal, 'outside the repository'):
            project.load(inside)
        self.path.write_text(json.dumps({**self.data, 'repo': 'repo with spaces'}))
        with self.assertRaisesRegex(Refusal, 'absolute'):
            project.load(self.path)

    def test_init_writes_a_valid_starter_and_never_overwrites(self):
        self.path.unlink()
        repo = make_repo(self.space.root / 'My_Project.v2')
        written = project.init(repo, '', 'clone')
        self.assertEqual(written, self.space.projects / 'my-project-v2.json')
        config = project.load(written)
        self.assertEqual((config['mode'], config['repo'], config['namespace']), ('clone', str(repo), 'my-project-v2'))
        self.assertEqual(oct(self.space.projects.stat().st_mode & 0o777), '0o700')
        with self.assertRaisesRegex(Refusal, 'already has a configuration'):
            project.init(repo, 'another', 'snapshot')
        third = make_repo(self.space.root / 'third')
        with self.assertRaisesRegex(Refusal, 'already exists'):
            project.init(third, 'my-project-v2', 'snapshot')
        for namespace, mode in (('Bad Name', 'snapshot'), ('ok', 'bind'), ('ok', 'other')):
            with self.assertRaises(Refusal):
                project.init(third, namespace, mode)
        with self.assertRaisesRegex(Refusal, '--namespace'):
            project.init(make_repo(self.space.root / '0-digits-first'), '', 'snapshot')

    def test_a_failed_init_leaves_no_configuration_behind(self):
        fresh = make_repo(self.space.root / 'fresh')
        with patch.dict(os.environ, {'XDG_STATE_HOME': str(fresh / 'state')}):
            with self.assertRaisesRegex(Refusal, 'outside the repository'):
                project.init(fresh, '', 'snapshot')
        self.assertFalse((self.space.projects / 'fresh.json').exists())

    def test_config_command_shows_path_mode_and_binding(self):
        outcome = self.cli('config')
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        binding = project.load(self.path)['binding']
        for value in (str(self.path), 'snapshot', binding):
            self.assertIn(value, outcome.stdout)
        explicit = self.space.root / 'explicit.json'
        explicit.write_text(json.dumps({**self.data, 'mode': 'clone'}))
        outcome = self.cli('--config', str(explicit), 'config', where=self.space.root)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn('clone', outcome.stdout)

    def test_unknown_keys_and_duplicate_keys_refused(self):
        for key in ('egress', 'mounts', 'settings', 'host_command', 'secrets', 'state_root'):
            with self.subTest(key=key):
                self.path.write_text(json.dumps({**self.data, key: 'unsafe'}))
                self.assertNotEqual(self.cli('config').returncode, 0)
        self.path.write_text('{"version":1,"version":1}')
        self.assertIn('duplicate', self.cli('config').stderr)

    def test_malformed_values_fail_before_sbx_or_host_commands(self):
        cases = [('mode', 'bind'), ('mode', None), ('namespace', '../escape'), ('namespace', 'fixture-$(id)'),
                 ('agents', {'codex': 'foreign/kit:latest'}),
                 ('resources', {'cpus': True, 'memory': '8g'}),
                 ('ports', {'guest': 9010, 'min': 8020, 'max': 8000}),
                 ('network', ['*.docker.io:443']), ('network', ['10.0.0.0/8:443']),
                 ('network', ['https://pypi.org:443']), ('network', ['pypi.org']),
                 ('network', ['pypi.org:443', 'pypi.org:443']), ('network', 'pypi.org:443'),
                 ('adapter', {'kind': 'commands', 'build': 'sh -c id'})]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                changed = copy.deepcopy(self.data)
                changed[key] = value
                self.path.write_text(json.dumps(changed))
                with self.assertRaises(Refusal):
                    project.load(self.path)

    def test_review_control_paths_is_optional_validated_like_network_and_bound(self):
        original = project.load(self.path)['binding']
        accepted = ['Deploy.sh', 'scripts/', 'tools/ci/', 'release notes.md', *[f'extra{i}' for i in range(60)]]
        self.path.write_text(json.dumps({**self.data, 'review': {'control_paths': accepted}}))
        bound = project.load(self.path)['binding']
        self.assertNotEqual(bound, original)
        outcome = self.cli('config')
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn('controls:  Deploy.sh, scripts/, tools/ci/', outcome.stdout)
        self.path.write_text(json.dumps({**self.data, 'review': {'control_paths': accepted[:3]}}))
        self.assertNotEqual(project.load(self.path)['binding'], bound)
        refused = [['*.sh'], ['scripts/*'], ['build[12].sh'], ['{a,b}'], ['!keep'], ['back\\slash'],
                   ['/scripts/'], ['tools/ci'], ['../up/'], ['./'], ['a/./b/'], ['a//b/'], [''], [' '],
                   ['bad\nname'], ['x' * 256], ['Rakefile', 'rakefile'], ['ci/', 'ci/'],
                   [f'n{i}' for i in range(65)], 'scripts/', [7]]
        for value in refused:
            with self.subTest(value=value):
                self.path.write_text(json.dumps({**self.data, 'review': {'control_paths': value}}))
                with self.assertRaises(Refusal):
                    project.load(self.path)
        self.path.write_text(json.dumps({**self.data, 'review': {'squash': True}}))
        self.assertTrue(review.squash_default(project.load(self.path)))
        self.assertIn('apply:     one commit per review', self.cli('config').stdout)
        for value in ({}, [], {'control_paths': [], 'allow': ['AGENTS.md']}, {'allowed_paths': []},
                      {'squash': 'yes'}, {'squash': 1}):
            with self.subTest(review=value):
                self.path.write_text(json.dumps({**self.data, 'review': value}))
                with self.assertRaises(Refusal):
                    project.load(self.path)
        self.path.write_text(json.dumps(self.data))
        self.assertEqual(project.load(self.path)['binding'], original)
        self.assertIn('built-in list only', self.cli('config').stdout)

    def test_binding_covers_mode_adapter_ports_resources_and_repo_and_symlinks_refused(self):
        original = project.load(self.path)['binding']
        other = make_repo(self.space.root / 'other repo')
        for key, value in [('mode', 'clone'), ('namespace', 'other'), ('resources', {'cpus': 3, 'memory': '2g'}),
                           ('network', ['registry-1.docker.io:443', 'pypi.org:443']), ('repo', str(other)),
                           ('ports', {'guest': 9011, 'min': 22110, 'max': 22199})]:
            with self.subTest(key=key):
                self.path.write_text(json.dumps({**self.data, key: value}))
                self.assertNotEqual(project.load(self.path)['binding'], original)
        self.path.write_text(json.dumps(self.data))
        linked = self.space.root / 'linked.json'
        linked.symlink_to(self.path)
        with self.assertRaisesRegex(Refusal, 'symlink'):
            project.load(linked)

    def test_real_bash_prepare_from_the_repository_binds_state_to_the_configuration(self):
        outcome = self.cli('prepare', 'fixture-codex', '--agent', 'codex')
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn('port 22010', outcome.stdout)
        config = project.load(self.path)
        directory, state = project.read_state(config, 'fixture-codex')
        self.assertEqual(oct(Path(config['state_root']).stat().st_mode & 0o777), '0o700')
        self.assertEqual(state['source_commit'], git(self.repo, 'rev-parse', 'HEAD').decode().strip())
        self.assertEqual((state['mode'], state['workdir']), ('snapshot', dev.SNAPSHOT_WORK))
        self.assertIn('code.txt', state['files'])
        self.assertEqual(state['adapter'], self.data['adapter'])
        self.assertEqual(self.cli('status', 'fixture-codex').returncode, 0)
        second = self.cli('prepare', 'fixture-second', '--agent', 'claude')
        self.assertIn('port 22011', second.stdout)
        self.assertEqual(self.cli('list', '--names').stdout.split(), ['codex', 'second'])
        self.path.write_text(json.dumps({**self.data, 'mode': 'clone'}))
        refused = self.cli('status', 'fixture-codex')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('restore the previous configuration', refused.stderr)
        self.assertTrue((directory / 'source.tar').is_file())

    def test_an_unknown_mode_is_refused_with_the_valid_ones(self):
        self.path.write_text(json.dumps({**self.data, 'mode': 'other'}))
        with self.assertRaises(Refusal) as error:
            project.load(self.path)
        self.assertEqual(str(error.exception), 'mode must be "snapshot" or "clone"')
        self.assertIn('mode must be "snapshot" or "clone"', self.cli('config').stderr)

    def test_the_adapter_is_optional_and_a_configuration_with_one_keeps_its_binding(self):
        config = project.load(self.path)
        unvalidated = {k: v for k, v in config.items() if k not in ('binding', 'config', 'state_root')}
        # The binding is the hash of the validated keys, exactly as before the adapter became optional.
        self.assertEqual(config['binding'], hashlib.sha256(json.dumps(unvalidated, sort_keys=True).encode()).hexdigest())
        bare = {k: v for k, v in self.data.items() if k != 'adapter'}
        self.path.write_text(json.dumps(bare))
        self.assertNotIn('adapter', project.load(self.path))
        self.assertNotEqual(project.load(self.path)['binding'], config['binding'])
        self.assertIn('adapter:   none', self.cli('config').stdout)
        refused = self.cli('build', 't1')
        self.assertIn(f'no adapter in {self.path}; see docs/configuration.md', refused.stderr)
        self.path.write_text(json.dumps({**bare, 'adapter': {'kind': 'commands'}}))
        with self.assertRaises(Refusal):
            project.load(self.path)

    def test_init_writes_no_adapter_and_no_network(self):
        self.path.unlink()
        config = project.load(project.init(self.repo, '', 'snapshot'))
        self.assertEqual((config['network'], config.get('adapter'), config['mode']), ([], None, 'snapshot'))

    def test_network_profiles_are_optional_bound_to_state_and_udp_requires_open(self):
        old = project.load(self.path)
        self.assertNotIn('network_mode', old)
        self.assertEqual(self.cli('prepare', 't1', '--agent', 'codex').returncode, 0)
        for data in ({'network_mode': 'open'}, {'network_mode': 'restricted'},
                     {'network_mode': 'open', 'network_udp': True}):
            self.path.write_text(json.dumps({**self.data, **data}))
            config = project.load(self.path)
            self.assertNotEqual(config['binding'], old['binding'])
            with self.assertRaisesRegex(Refusal, 'another configuration'):
                project.read_state(config, 'fixture-t1')
        for data in ({'network_mode': 'allow-all'}, {'network_mode': []}, {'network_udp': True},
                     {'network_mode': 'open', 'network_udp': 'true'}):
            with self.subTest(data=data):
                self.path.write_text(json.dumps({**self.data, **data}))
                with self.assertRaises(Refusal): project.load(self.path)

    def test_init_gives_each_project_a_port_range_no_other_project_touches(self):
        # The fixture project uses 22010-22099; one more holds part of the first block.
        (self.space.projects / 'busy.json').write_text(json.dumps({'ports': {'min': 18450, 'max': 18460}}))
        first = project.load(project.init(make_repo(self.space.root / 'one'), '', 'snapshot'))
        self.assertEqual((first['ports']['min'], first['ports']['max']), (18500, 18599))
        second = project.load(project.init(make_repo(self.space.root / 'two'), '', 'clone'))
        self.assertEqual((second['ports']['min'], second['ports']['max']), (18600, 18699))
        self.assertEqual(project.free_range(self.space.projects, 21950), {'min': 22150, 'max': 22249})
        with self.assertRaisesRegex(Refusal, 'no free block of 100 host ports above 65500'):
            project.free_range(self.space.projects, 65500)

    def test_short_names_expand_and_full_names_are_kept(self):
        config = {'namespace': 'fixture'}
        self.assertEqual(project.expand(config, 't1'), 'fixture-t1')
        self.assertEqual(project.expand(config, 'fixture-t1'), 'fixture-t1')
        self.assertEqual(project.short(config, 'fixture-t1'), 't1')
        for value in ('../x', 'T1', 'a;id', '-x', ''):
            with self.subTest(value=value), self.assertRaises(Refusal):
                project.expand(config, value)

    def test_real_bash_short_names_and_the_only_active_instance(self):
        self.assertIn('no active instance; start one with: localvm agent codex', self.cli('status').stderr)
        first = self.cli('prepare', '--agent', 'codex')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('prepared t1 (snapshot, port 22010)', first.stdout)
        self.assertIn('next: localvm create t1', first.stdout)
        status = self.cli('status')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertTrue(status.stdout.startswith('t1 (fixture-t1): prepared'))
        self.assertIn('next: localvm agent t1', status.stdout)
        self.assertEqual(json.loads(self.cli('status', 't1', '--json').stdout)['name'], 'fixture-t1')
        self.assertEqual(self.cli('prepare', '--agent', 'codex').returncode, 0)
        several = self.cli('status')
        self.assertIn('several active instances: t1, t2; name one, as in: localvm status t1', several.stderr)
        self.assertEqual(self.cli('status', 'fixture-t2').returncode, 0)
        self.assertEqual(self.cli('list', '--names').stdout.split(), ['t1', 't2'])
        config = project.load(self.path)
        with patch.object(dev, 'listing', return_value={}), patch('sys.stdout', io.StringIO()) as out:
            host.list_instances(config, Path(config['state_root']))  # In process: list asks sbx for live VMs.
        self.assertEqual([line.split()[0] for line in out.getvalue().splitlines()[1:]], ['t1', 't2'])
        self.assertEqual(self.cli('list', '--names', where=self.space.root).stdout, '')
        self.assertEqual(self.cli('list', '--names', where=self.space.root).returncode, 0)

    def test_start_prepare_options_and_removed_names_are_refused_with_the_command_to_run(self):
        self.assertEqual(self.cli('prepare', 't1', '--agent', 'codex').returncode, 0)
        refused = self.cli('agent', 't1', '--agent', 'claude')
        self.assertIn('t1 uses codex; its agent is fixed at creation', refused.stderr)
        self.assertIn('localvm agent t2 claude', refused.stderr)
        refused = self.cli('agent', '--port', '22050')
        self.assertIn('t1 already exists', refused.stderr)
        self.assertIn('prepare it with: localvm agent t5 codex', self.cli('agent', 't5').stderr)
        config = project.load(self.path)
        directory, state = project.read_state(config, 'fixture-t1')
        state['phase'] = 'removed'
        dev.save(directory, state)
        for args in (('agent', 't1'), ('review', 't1'), ('prepare', 't1', '--agent', 'codex')):
            with self.subTest(args=args):
                self.assertIn('t1 was destroyed, and names are never reused', self.cli(*args).stderr)
        self.assertIn('removed', self.cli('status', 't1').stdout)
        self.assertIn('no active instance', self.cli('review').stderr)
        # Removed names still count: the next new instance is t2, never t1 again.
        self.assertIn('prepared t2', self.cli('prepare', '--agent', 'codex').stdout)

    def test_start_accepts_the_saved_agent_and_requires_a_name_when_several_exist(self):
        config = project.load(self.path)
        root = Path(config['state_root'])
        # The real parser prepares both agent profiles; resolution never launches sbx.
        for number, agent in enumerate(('codex', 'claude'), 1):
            name = f't{number}'
            self.assertEqual(self.cli('prepare', name, '--agent', agent).returncode, 0)
            for value in (name, f'fixture-{name}'):
                self.assertEqual(host.resolve(config, root, 'agent', value, agent, False),
                                 (f'fixture-{name}', name, 'existing'))
            if number == 1:
                self.assertEqual(host.resolve(config, root, 'agent', '', agent, False),
                                 ('fixture-t1', 't1', 'existing'))
            other = 'claude' if agent == 'codex' else 'codex'
            with self.assertRaisesRegex(Refusal, f'{name} uses {agent}; its agent is fixed'):
                host.resolve(config, root, 'agent', name, other, False)
            with self.assertRaisesRegex(Refusal, f'{name} already exists'):
                host.resolve(config, root, 'agent', name, agent, True)
        with self.assertRaisesRegex(Refusal, 'several active instances: t1, t2'):
            host.resolve(config, root, 'agent', '', 'codex', False)
        self.assertEqual(host.resolve(config, root, 'agent', 't3', 'codex', False),
                         ('fixture-t3', 't3', 'new'))

    def test_removed_states_of_an_older_configuration_do_not_break_list(self):
        root = Path(project.load(self.path)['state_root'])
        project.private(root)
        (root / 'fixture-old').mkdir()
        (root / 'fixture-old/state.json').write_text(json.dumps(
            {'name': 'fixture-old', 'phase': 'removed', 'mode': 'unknown', 'agent': 'claude', 'port': 22010,
             'project_binding': 'older'}))
        with patch.object(dev, 'listing', return_value={}), patch('sys.stdout', io.StringIO()) as out:
            host.list_instances(project.load(self.path), root)
        self.assertEqual(out.getvalue().splitlines()[1].split()[:3], ['old', 'removed', 'unknown'])
        self.assertEqual(self.cli('list', '--names').stdout, '')
        prepared = self.cli('prepare', '--agent', 'codex')
        self.assertIn('prepared t1', prepared.stdout, prepared.stderr)

    def test_names_cannot_be_options_paths_or_shell_programs(self):
        for name in ('--all', '../fixture-a', 'fixture-$(id)', 'fixture-a;id', 'fixture-', 'other'):
            with self.subTest(name=name), self.assertRaises(Refusal):
                project.name({'namespace': 'fixture'}, name)
        self.assertEqual(project.name({'namespace': 'fixture'}, 'fixture-codex-a'), 'fixture-codex-a')

    def test_argv_prompt_stays_literal_without_shell_execution(self):
        marker = self.space.root / 'MUST_NOT_EXIST'
        prompt = 'spaces "quote"\n$(touch ' + str(marker) + ') ; `id`'
        outcome = self.cli('agent', 'fixture-missing', '--prompt', prompt)
        self.assertIn('missing has no state yet', outcome.stderr)
        self.assertFalse(marker.exists())

    def test_transport_cannot_mutate_foreign_name_or_publish_another_port(self):
        config = project.load(self.path)
        state = {'name': 'fixture-owned', 'agent': 'codex', 'port': 22010, 'mode': 'snapshot', 'repo': str(self.repo)}
        for args in (['stop', 'fixture-foreign'], ['rm', '--force', 'demo-other'],
                     ['run', '-d', '--name', 'fixture-owned', '--mount', '/private:/private'],
                     ['create', '--name', 'fixture-owned', '--publish', '0.0.0.0:22010:9010'],
                     host.expected_create(config, {**state, 'mode': 'clone'})):
            with self.assertRaisesRegex(Refusal, 'transport arguments'):
                host.transport_arguments(config, state, args)
        host.transport_arguments(config, state, ['stop', 'fixture-owned'])
        clone_state = {**state, 'mode': 'clone'}
        argv = host.expected_create(config, clone_state)
        self.assertEqual(argv[3], '--clone')
        self.assertEqual(argv[-1], str(self.repo))
        host.transport_arguments(config, clone_state, argv)

    def test_creation_intent_survives_timeout_and_prepared_state_cannot_adopt(self):
        result = self.cli('prepare', 'fixture-partial', '--agent', 'codex')
        self.assertEqual(result.returncode, 0, result.stderr)
        config = project.load(self.path)
        directory, original = project.read_state(config, 'fixture-partial')
        argv = host.expected_create(config, original)
        with patch.object(dev, 'CONTROL_CWD'), patch.object(dev, 'names', return_value=[]), \
                patch.object(dev, 'sbx', side_effect=subprocess.TimeoutExpired('sbx', 900)):
            with self.assertRaises(subprocess.TimeoutExpired):
                host.main([str(self.path), original['name'], 'transport', *argv])
        state = project.read_state(config, original['name'])[1]
        self.assertEqual(state['phase'], 'creating')
        self.assertFalse(state.get('id'))
        with patch.object(dev, 'requirements') as requirements:
            with self.assertRaisesRegex(Refusal, 'manual recovery'):
                dev.create_guard(directory, state)
            requirements.assert_not_called()
        dev.save(directory, original)
        with patch.object(dev, 'CONTROL_CWD'), patch.object(dev, 'sbx') as sbx:
            with self.assertRaisesRegex(Refusal, 'unexpected create transition'):
                host.main([str(self.path), original['name'], 'record-created'])
            sbx.assert_not_called()
        self.assertEqual(project.read_state(config, original['name'])[1], original)

    def test_failed_create_is_released_only_when_sbx_left_nothing_behind(self):
        failed = dev.CommandFailed('sbx create failed (exit 1); output withheld')
        cases = {
            'clean failure': (failed, lambda name: [], 'prepared'),
            'vm left behind': (failed, lambda name: [name], 'creating'),
            'listing unavailable': (failed, Refusal('sbx ls failed'), 'creating'),
            'timeout': (Refusal('command timed out; no host fallback'), lambda name: [], 'creating'),
            'interrupted': (KeyboardInterrupt(), lambda name: [], 'creating'),
        }
        config = project.load(self.path)
        for index, (case, (error, after, phase)) in enumerate(cases.items()):
            with self.subTest(case=case):
                name = f'fixture-failed{index}'
                self.assertEqual(self.cli('prepare', name, '--agent', 'codex').returncode, 0)
                argv = host.expected_create(config, project.read_state(config, name)[1])
                listed = after if isinstance(after, Exception) else after(name)
                with patch.object(dev, 'CONTROL_CWD'), patch.object(dev, 'names', side_effect=[[], listed]), \
                        patch.object(dev, 'sbx', side_effect=error), redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(type(error)):
                        host.main([str(self.path), name, 'transport', *argv])
                state = project.read_state(config, name)[1]
                self.assertEqual(state['phase'], phase)
                self.assertFalse(state.get('id'))
                if phase == 'prepared':
                    self.assertIn(f'retry with localvm create {name[len("fixture-"):]}', err.getvalue())

    def test_a_clone_remote_left_by_a_failed_create_keeps_the_instance_creating(self):
        state = {'name': 'fixture-clone', 'mode': 'clone', 'repo': str(self.repo)}
        with patch.object(dev, 'names', return_value=[]):
            self.assertTrue(host.left_nothing(state))
            git(self.repo, 'remote', 'add', 'sandbox-fixture-clone-other', '/sandbox/fixture-clone-other')
            self.assertTrue(host.left_nothing(state))
            git(self.repo, 'remote', 'add', 'sandbox-fixture-clone', '/sandbox/fixture-clone')
            self.assertFalse(host.left_nothing(state))
            self.assertTrue(host.left_nothing({**state, 'mode': 'snapshot'}))

    def test_sbx_runs_in_private_state_not_in_the_source_repository(self):
        # A source-local sbx.yaml must never be discovered by a CLI's cwd search.
        (self.repo / 'sbx.yaml').write_text('fictive untrusted source configuration')
        tool = self.space.root / 'record_cwd.py'
        tool.write_text('import os; print(os.getcwd())')
        config = project.load(self.path)
        with patch.object(dev, 'CONTROL_CWD'), patch.object(host, 'emit'), cwd(self.repo):
            host.main(['', '-', 'context'])
            observed = dev.run(['python3', str(tool)]).decode().strip()
        self.assertEqual(observed, config['state_root'])

    def test_bash_syntax(self):
        subprocess.run(['/bin/bash', '-n', str(CLI)], check=True)


if __name__ == '__main__':
    unittest.main()
