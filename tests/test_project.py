"""Configuration discovery, init, editing and the real Bash parser against real Git repositories."""
from contextlib import redirect_stderr
import copy
import io
import json
import os
from pathlib import Path
import shlex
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

    def test_config_command_shows_path_and_mode_and_config_path_prints_the_path_alone(self):
        outcome = self.cli('config')
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        for value in (str(self.path), 'snapshot'):
            self.assertIn(value, outcome.stdout)
        self.assertEqual(self.cli('config', '--path').stdout, f'{self.path}\n')
        refused = self.cli('config', 'edit', '--path')
        self.assertIn('use config edit or config --path, not both', refused.stderr)
        self.assertIn('config edit needs a terminal', self.cli('config', 'edit').stderr)
        explicit = self.space.root / 'explicit.json'
        explicit.write_text(json.dumps({**self.data, 'mode': 'clone'}))
        outcome = self.cli('--config', str(explicit), 'config', where=self.space.root)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn('clone', outcome.stdout)

    def edit_config(self, content=None):
        """config edit in process, on a terminal, with an editor that writes CONTENT (None: no change)."""
        command = 'true'
        if content is not None:
            source, editor = self.space.root / 'edited.json', self.space.root / 'editor'
            source.write_text(content)
            editor.write_text('#!/bin/sh\ncp "$1" "$2"\n')
            editor.chmod(0o755)
            command = shlex.join([str(editor), str(source)])
        config = project.load(self.path)
        environment = {'LOCALVM_EDITOR': command, 'LOCALVM_USER_PATH': '/usr/bin:/bin'}
        with patch.dict(os.environ, environment), patch.object(host.prompt, 'interactive', return_value=True), \
                patch('sys.stdout', io.StringIO()) as out:
            host.edit_config(config, Path(config['state_root']))
        return out.getvalue()

    def test_config_edit_saves_only_a_valid_change_and_names_the_instances_that_keep_their_settings(self):
        self.assertEqual(self.cli('prepare', 't1', '--agent', 'codex').returncode, 0)
        copy = self.path.with_name('fixture.json.edit')
        original = self.path.read_text()
        self.assertEqual(self.edit_config(), f'no change: {self.path}\n')
        self.assertFalse(copy.exists())
        with self.assertRaisesRegex(Refusal, f'unsupported project configuration version; your edit is kept in {copy}'):
            self.edit_config(json.dumps({**self.data, 'version': 2}))
        self.assertEqual(self.path.read_text(), original)
        self.assertEqual(oct(copy.stat().st_mode & 0o777), '0o600')
        output = self.edit_config(json.dumps({**self.data, 'resources': {'cpus': 4, 'memory': '8g'}}))
        self.assertIn(f'editing the copy kept from the last edit: {copy}', output)
        self.assertIn(f'saved: {self.path}\nt1 keeps its creation settings; review, adapter, ports.url and new network '
                      'destinations apply now\n', output)
        self.assertFalse(copy.exists())
        self.assertEqual(project.load(self.path)['resources'], {'cpus': 4, 'memory': '8g'})
        self.assertEqual(project.read_state(project.load(self.path), 'fixture-t1')[1]['resources'],
                         self.data['resources'])

    def test_config_edit_refuses_a_namespace_or_repo_change_while_instances_exist(self):
        self.assertEqual(self.cli('prepare', 't1', '--agent', 'codex').returncode, 0)
        original = self.path.read_text()
        other = make_repo(self.space.root / 'other repo')
        for change in ({'namespace': 'renamed'}, {'repo': str(other)}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(Refusal, r'namespace and repo cannot change while instances exist \(t1\)'):
                    self.edit_config(json.dumps({**self.data, **change}))
                self.assertEqual(self.path.read_text(), original)
                self.path.with_name('fixture.json.edit').unlink()
        directory, state = project.read_state(project.load(self.path), 'fixture-t1')
        dev.save(directory, {**state, 'phase': 'removed'})
        renamed = self.path.with_name('renamed.json')
        self.assertEqual(self.edit_config(json.dumps({**self.data, 'namespace': 'renamed'})), f'saved: {renamed}\n')
        self.assertFalse(self.path.exists())
        self.assertEqual(project.discover(self.repo), renamed)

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
                 *[('network', {'mode': 'restricted', 'allow': allow})
                   for allow in (['*.docker.io:443'], ['10.0.0.0/8:443'], ['https://pypi.org:443'], ['pypi.org'],
                                 ['pypi.org:443', 'pypi.org:443'], 'pypi.org:443')],
                 ('network', ['pypi.org:443']),
                 ('adapter', {'kind': 'commands', 'build': 'sh -c id'})]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                changed = copy.deepcopy(self.data)
                changed[key] = value
                self.path.write_text(json.dumps(changed))
                with self.assertRaises(Refusal):
                    project.load(self.path)

    def test_review_control_paths_is_optional_and_validated_like_network(self):
        accepted = ['Deploy.sh', 'scripts/', 'tools/ci/', 'release notes.md', *[f'extra{i}' for i in range(60)]]
        self.path.write_text(json.dumps({**self.data, 'review': {'control_paths': accepted}}))
        outcome = self.cli('config')
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn('controls:  Deploy.sh, scripts/, tools/ci/', outcome.stdout)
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
        self.assertIn('review:    paged\n', self.cli('config').stdout)
        self.path.write_text(json.dumps({**self.data, 'review': {'output': 'file'}}))
        self.assertEqual(review.output_default(project.load(self.path)), 'file')
        self.assertIn('review:    written to a file', self.cli('config').stdout)
        for value in ({}, [], {'control_paths': [], 'allow': ['AGENTS.md']}, {'allowed_paths': []},
                      {'squash': 'yes'}, {'squash': 1}, {'output': 'less'}, {'output': ['file']}, {'output': None}):
            with self.subTest(review=value):
                self.path.write_text(json.dumps({**self.data, 'review': value}))
                with self.assertRaises(Refusal):
                    project.load(self.path)
        self.path.write_text(json.dumps(self.data))
        self.assertIn('built-in list only', self.cli('config').stdout)

    def test_a_linked_configuration_is_refused(self):
        linked = self.space.root / 'linked.json'
        linked.symlink_to(self.path)
        with self.assertRaisesRegex(Refusal, 'symlink'):
            project.load(linked)

    def test_an_instance_keeps_its_creation_settings_when_the_configuration_changes(self):
        outcome = self.cli('prepare', 'fixture-codex', '--agent', 'codex')
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn('port 22010', outcome.stdout)
        config = project.load(self.path)
        directory, state = project.read_state(config, 'fixture-codex')
        self.assertEqual(oct(Path(config['state_root']).stat().st_mode & 0o777), '0o700')
        self.assertEqual(state['source_commit'], git(self.repo, 'rev-parse', 'HEAD').decode().strip())
        self.assertEqual((state['mode'], state['workdir']), ('snapshot', dev.SNAPSHOT_WORK))
        self.assertIn('code.txt', state['files'])
        self.assertEqual(state['kit'], 'docker.io/sbx/codex:latest')
        # The adapter is read from the configuration at each command, never from the state.
        self.assertNotIn('adapter', state)
        create = host.expected_create(state)
        second = self.cli('prepare', 'fixture-second', '--agent', 'claude')
        self.assertIn('port 22011', second.stdout)
        self.assertEqual(host.expected_create(project.read_state(config, 'fixture-second')[1])[5:9],
                         ['--deny-network', 'bridge.claudeusercontent.com:443',
                          '--deny-network', 'mcp-proxy.anthropic.com:443'])
        self.assertNotIn('--deny-network', create)
        self.assertEqual(self.cli('list', '--names').stdout.split(), ['codex', 'second'])
        changes = {'mode': 'clone', 'agents': {'claude': 'docker.io/sbx/claude:latest'},
                   'resources': {'cpus': 4, 'memory': '8g'}, 'ports': {'guest': 8080, 'min': 23010, 'max': 23099},
                   'network': {'mode': 'open'}, 'review': {'squash': True},
                   'adapter': {**self.data['adapter'], 'build': ['make']}}
        self.path.write_text(json.dumps({**self.data, **changes}))
        status = self.cli('status', 'fixture-codex')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn('network  restricted', status.stdout)
        self.assertIn('-> guest 9010', status.stdout)
        self.assertEqual(host.expected_create(project.read_state(config, 'fixture-codex')[1]), create)
        self.assertEqual(create[-5:], ['--memory', '2g', '--publish', '127.0.0.1:22010:9010',
                                       'docker.io/sbx/codex:latest'])
        self.assertNotIn('older configuration', self.cli('list').stdout)
        self.assertTrue((directory / 'source.tar').is_file())

    def test_an_unknown_mode_is_refused_with_the_valid_ones(self):
        self.path.write_text(json.dumps({**self.data, 'mode': 'other'}))
        with self.assertRaises(Refusal) as error:
            project.load(self.path)
        self.assertEqual(str(error.exception), 'mode must be "snapshot" or "clone"')
        self.assertIn('mode must be "snapshot" or "clone"', self.cli('config').stderr)

    def test_the_adapter_is_optional(self):
        self.assertEqual(project.load(self.path)['adapter'], {**self.data['adapter'], 'serve_timeout': 600})
        bare = {k: v for k, v in self.data.items() if k != 'adapter'}
        self.path.write_text(json.dumps(bare))
        self.assertNotIn('adapter', project.load(self.path))
        self.assertIn('adapter:   none', self.cli('config').stdout)
        refused = self.cli('build', 't1')
        self.assertIn(f'no adapter in {self.path}; see docs/configuration.md', refused.stderr)
        self.path.write_text(json.dumps({**bare, 'adapter': {'kind': 'commands'}}))
        with self.assertRaises(Refusal):
            project.load(self.path)

    def test_adapter_commands_are_optional_one_by_one_and_serve_has_a_bounded_timeout(self):
        self.path.write_text(json.dumps({**self.data, 'adapter': {'kind': 'commands', 'test': ['make', 'test'],
                                                                  'serve_timeout': 7200}}))
        self.assertEqual(project.load(self.path)['adapter']['serve_timeout'], 7200)
        self.assertIn('adapter:   test\n', self.cli('config').stdout)
        self.assertIn(f'no adapter.health in {self.path}', self.cli('health', 't1').stderr)
        for timeout in (59, 7201, True, '600', 600.0):
            with self.subTest(timeout=timeout):
                self.path.write_text(json.dumps({**self.data, 'adapter': {**self.data['adapter'],
                                                                          'serve_timeout': timeout}}))
                with self.assertRaisesRegex(Refusal, 'serve_timeout'):
                    project.load(self.path)

    def test_ports_url_is_optional_text_that_starts_with_a_scheme_and_host(self):
        for url, address in (('http://{host}/docs', 'http://127.0.0.1:22010/docs'),
                             ('postgresql://{host}/app', 'postgresql://127.0.0.1:22010/app')):
            self.path.write_text(json.dumps({**self.data, 'ports': {**self.data['ports'], 'url': url}}))
            self.assertEqual(project.address(project.load(self.path), 22010), address)
        self.assertEqual(project.address({'ports': self.data['ports']}, 22010), '127.0.0.1:22010')
        for url in ('{host}/docs', 'http://example.com/{host}', 'http://{host}/' + 'x' * 190, 'http://{host}/\x1b[2J',
                    'HTTP://{host}/', '', 7, None):
            with self.subTest(url=url):
                self.path.write_text(json.dumps({**self.data, 'ports': {**self.data['ports'], 'url': url}}))
                with self.assertRaises(Refusal):
                    project.load(self.path)

    def test_init_writes_no_adapter_and_no_network(self):
        self.path.unlink()
        path = project.init(self.repo, '', 'snapshot')
        self.assertEqual(json.loads(path.read_text())['network'], {'mode': 'restricted', 'allow': []})
        config = project.load(path)
        self.assertEqual(config.get('adapter'), None)
        self.assertEqual(config['network'], {'mode': 'restricted', 'allow': [], 'udp': False})

    def test_network_profile_is_fixed_at_creation_allow_is_for_restricted_and_udp_for_open(self):
        self.assertEqual(self.cli('prepare', 't1', '--agent', 'codex').returncode, 0)
        self.path.write_text(json.dumps({**self.data, 'network': {'mode': 'open', 'udp': True}}))
        config = project.load(self.path)
        self.assertEqual(project.read_state(config, 'fixture-t1')[1]['network'],
                         {'mode': 'restricted', 'allow': ['registry-1.docker.io:443'], 'udp': False})
        self.assertEqual(self.cli('prepare', 't2', '--agent', 'codex').returncode, 0)
        self.assertEqual(project.read_state(config, 'fixture-t2')[1]['network'],
                         {'mode': 'open', 'allow': [], 'udp': True})
        self.assertIn('network:   open (TCP + UDP)', self.cli('config').stdout)
        for network, message in (({'mode': 'allow-all'}, 'network.mode must be'),
                                 ({'mode': []}, 'network.mode must be'),
                                 ({'allow': []}, 'missing or unknown'),
                                 ({'mode': 'open', 'proxy': 1}, 'missing or unknown'),
                                 ({'mode': 'restricted', 'udp': True}, 'only for mode "open"'),
                                 ({'mode': 'open', 'udp': 'true'}, 'must be a boolean'),
                                 ({'mode': 'open', 'allow': []}, 'only for mode "restricted"')):
            with self.subTest(network=network):
                self.path.write_text(json.dumps({**self.data, 'network': network}))
                with self.assertRaisesRegex(Refusal, message):
                    project.load(self.path)
        self.path.write_text(json.dumps({**self.data, 'network_mode': 'open'}))
        with self.assertRaisesRegex(Refusal, 'missing or unknown'):
            project.load(self.path)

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
        self.assertTrue((directory / 'source.tar').is_file())
        host.remove(directory, {**state, 'handoffs': [{'from': 'fixture-t0', 'carried': True}]})
        self.assertEqual([p.name for p in directory.iterdir()], ['state.json'])
        self.assertEqual(project.read_state(config, 'fixture-t1')[1],
                         {'schema': 1, 'name': 'fixture-t1', 'phase': 'removed', 'agent': 'codex',
                          'handoffs': [{'from': 'fixture-t0', 'carried': True}]})
        for args in (('agent', 't1'), ('review', 't1'), ('status', 't1'), ('prepare', 't1', '--agent', 'codex')):
            with self.subTest(args=args):
                self.assertIn('t1 was destroyed, and names are never reused', self.cli(*args).stderr)
        self.assertNotIn('t1', self.cli('list').stdout)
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

    def test_removed_states_are_not_listed_and_need_no_sbx(self):
        root = Path(project.load(self.path)['state_root'])
        project.private(root)
        (root / 'fixture-old').mkdir()
        (root / 'fixture-old/state.json').write_text(json.dumps(
            {'schema': 1, 'name': 'fixture-old', 'phase': 'removed', 'agent': 'claude'}))
        with patch.object(dev, 'listing') as listing, patch('sys.stdout', io.StringIO()) as out:
            host.list_instances(project.load(self.path), root)
        listing.assert_not_called()
        self.assertEqual(out.getvalue(), 'no instances; start one with: localvm agent codex (or claude)\n')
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
        state = {'name': 'fixture-owned', 'agent': 'codex', 'kit': 'docker.io/sbx/codex:latest', 'port': 22010,
                 'guest_port': 9010, 'resources': {'cpus': 2, 'memory': '2g'}, 'mode': 'snapshot',
                 'repo': str(self.repo)}
        for args in (['stop', 'fixture-foreign'], ['rm', '--force', 'demo-other'],
                     ['run', '-d', '--name', 'fixture-owned', '--mount', '/private:/private'],
                     ['create', '--name', 'fixture-owned', '--publish', '0.0.0.0:22010:9010'],
                     host.expected_create({**state, 'mode': 'clone'})):
            with self.assertRaisesRegex(Refusal, 'transport arguments'):
                host.transport_arguments(state, args)
        host.transport_arguments(state, ['stop', 'fixture-owned'])
        clone_state = {**state, 'mode': 'clone'}
        argv = host.expected_create(clone_state)
        self.assertEqual(argv[3], '--clone')
        self.assertEqual(argv[-1], str(self.repo))
        host.transport_arguments(clone_state, argv)

    def test_creation_intent_survives_timeout_and_prepared_state_cannot_adopt(self):
        result = self.cli('prepare', 'fixture-partial', '--agent', 'codex')
        self.assertEqual(result.returncode, 0, result.stderr)
        config = project.load(self.path)
        directory, original = project.read_state(config, 'fixture-partial')
        argv = host.expected_create(original)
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
                argv = host.expected_create(project.read_state(config, name)[1])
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
