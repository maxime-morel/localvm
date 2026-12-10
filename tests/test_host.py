"""Failure boundaries of the host launcher, without pretending to test a microVM."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from localvm import host, project, snapshot, vm as dev
from localvm.guest.bootstrap import initialize
from tests.support import Workspace, config_data, cwd, make_repo

INFO = {'host_mounts': [], 'runtime_mounts': [], 'mcp_mode': 'static', 'mcp_servers': [],
        'ports': ['127.0.0.1:18400->9010/tcp4'], 'effective_working_dir': dev.SNAPSHOT_WORK}
CONFIG = {'namespace': 'demo', 'ports': {'guest': 9010, 'min': 18400, 'max': 18499}}
STATE = {'name': 'demo-a', 'port': 18400, 'guest_port': 9010, 'agent': 'codex',
         'network': {'mode': 'restricted', 'allow': [], 'udp': False},
         'mode': 'snapshot', 'workdir': dev.SNAPSHOT_WORK, 'repo': '/home/op/project'}


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'original'
        self.repo.mkdir()
        snapshot.git(self.repo, '-c', 'init.templateDir=', 'init', '-b', 'main')
        snapshot.git(self.repo, 'config', 'user.name', 'Fixture')
        snapshot.git(self.repo, 'config', 'user.email', 'fixture@example.invalid')
        snapshot.git(self.repo, 'config', 'commit.gpgsign', 'false')
        (self.repo / 'AGENTS.md').write_text('Project instructions\n')
        (self.repo / 'code.py').write_text('print("committed")\n')
        self.commit()

    def commit(self):
        snapshot.git(self.repo, 'add', '--all')
        snapshot.git(self.repo, 'commit', '-m', 'fixture')

    def export(self, **kwargs):
        target = self.root / 'source.tar'
        manifest = snapshot.archive(self.repo, 'HEAD', target, **kwargs)
        with tarfile.open(target) as archive:
            contents = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
        return manifest, contents

    def test_dirty_refused_and_explicit_commit_export_does_not_copy_local_edits(self):
        (self.repo / 'code.py').write_text('local change\n')
        (self.repo / '.env').write_text('FICTIVE_SECRET=do-not-copy\n')
        with self.assertRaisesRegex(snapshot.Refusal, 'working tree is dirty'):
            self.export()
        manifest, files = self.export(allow_dirty=True)
        self.assertTrue(manifest['uncommitted_omitted'])
        self.assertEqual(files['code.py'], b'print("committed")\n')
        self.assertNotIn('.env', files)
        self.assertEqual((self.repo / '.env').read_text(), 'FICTIVE_SECRET=do-not-copy\n')

    def test_tracked_local_configs_data_and_logs_are_excluded(self):
        for name in ('.env', '.codex', '.claude/settings.json', '.ssh/id_rsa',
                     '.mcp.json', '.cursor/rules.md', 'logs/raw.log'):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fictive local state\n')
        self.commit()
        _, files = self.export()
        self.assertEqual(set(files), {'AGENTS.md', 'code.py'})

    def test_outgoing_link_refused_even_in_omitted_directory(self):
        (self.repo / '.claude').mkdir()
        (self.repo / '.claude/escape').symlink_to('../../outside')
        self.commit()
        with self.assertRaisesRegex(snapshot.Refusal, 'outgoing symlink'):
            self.export()

    def test_internal_link_requires_review_and_is_never_materialized(self):
        (self.repo / 'link').symlink_to('code.py')
        self.commit()
        with self.assertRaisesRegex(snapshot.Refusal, 'symlink requires review'):
            self.export()

    def test_hardlink_source_exports_independent_bytes_and_no_history(self):
        external = self.root / 'external'
        external.write_text('fictive external witness\n')
        os.link(external, self.repo / 'hardlinked.txt')
        self.commit()
        _, files = self.export()
        self.assertEqual(files['hardlinked.txt'], external.read_bytes())
        self.assertFalse(any(name.startswith('.git/') for name in files))
        with tarfile.open(self.root / 'source.tar') as archive:
            self.assertTrue(all(m.isfile() and not m.islnk() for m in archive))

    def test_every_private_key_header_is_detected(self):
        for kind in ('', 'RSA ', 'EC ', 'OPENSSH ', 'DSA ', 'ENCRYPTED '):
            self.assertTrue(snapshot.SECRET.search(f'-----BEGIN {kind}PRIVATE KEY-----'.encode()), kind)
        self.assertTrue(snapshot.SECRET.search(b'-----BEGIN PGP PRIVATE KEY BLOCK-----'))
        self.assertFalse(snapshot.SECRET.search(b'-----BEGIN PUBLIC KEY-----'))

    def test_secret_detected_without_value_in_error(self):
        secret = b'ghp_' + b'Z' * 36
        (self.repo / 'unexpected.txt').write_bytes(secret)
        self.commit()
        with self.assertRaises(snapshot.Refusal) as error:
            self.export()
        self.assertNotIn(secret.decode(), str(error.exception))
        self.assertIn('unexpected.txt', str(error.exception))

    def test_bad_revision_refused_and_empty_snapshot_refused(self):
        with self.assertRaises(snapshot.Refusal):
            snapshot.archive(self.repo, '--output=/tmp/no', self.root / 'x')
        (self.repo / '.env.local').write_text('FICTIVE=1\n')
        for name in ('AGENTS.md', 'code.py'):
            (self.repo / name).unlink()
        self.commit()
        with self.assertRaisesRegex(snapshot.Refusal, 'empty'):
            self.export()

    def test_bootstrap_creates_independent_git_and_restarts_without_overwriting_work(self):
        manifest, _ = self.export()
        work = self.root / 'vm-workspace'
        base = initialize(work, self.root / 'source.tar', manifest['sha256'])
        self.assertEqual(initialize(work, self.root / 'source.tar', manifest['sha256']), base)
        self.assertNotEqual((work / '.git').stat().st_ino, (self.repo / '.git').stat().st_ino)
        self.assertEqual(snapshot.git(work, 'rev-list', '--count', 'HEAD').strip(), b'1')
        self.assertEqual(snapshot.git(work, 'remote'), b'')
        edited = work / 'code.py'
        edited.write_text('keep this agent work\n')
        with self.assertRaisesRegex(RuntimeError, 'workspace changed'):
            initialize(work, self.root / 'source.tar', manifest['sha256'])
        self.assertEqual(edited.read_text(), 'keep this agent work\n')

    def test_bootstrap_hash_mismatch_does_not_extract(self):
        self.export()
        work = self.root / 'vm-workspace'
        with self.assertRaisesRegex(RuntimeError, 'hash mismatch'):
            initialize(work, self.root / 'source.tar', 'wrong')
        self.assertFalse(work.exists())


class LauncherTests(unittest.TestCase):
    def test_no_host_credentials_or_docker_selectors_in_child_environment(self):
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'fictive', 'OPENAI_API_KEY': 'fictive',
                                     'DOCKER_HOST': 'tcp://outside:2375', 'SSH_AUTH_SOCK': '/private/socket',
                                     'DOCKER_SANDBOXES_API': 'http://outside', 'GIT_CONFIG_COUNT': '1'}):
            env = snapshot.clean_env()
        for key in ('ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'DOCKER_HOST', 'SSH_AUTH_SOCK',
                    'DOCKER_SANDBOXES_API', 'GIT_CONFIG_COUNT'):
            self.assertNotIn(key, env)

    def test_external_engine_selection_refused_before_any_command(self):
        for key in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_SANDBOXES_API', 'COMPOSE_FILE'):
            with self.subTest(key=key), patch.dict(os.environ, {key: 'outside'}), patch.object(dev, 'run') as run:
                with self.assertRaisesRegex(snapshot.Refusal, 'external control'):
                    dev.selectors()
                run.assert_not_called()

    def test_port_occupied_or_privileged_refused(self):
        import socket
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            with self.assertRaisesRegex(snapshot.Refusal, 'unavailable'):
                dev.port_check(sock.getsockname()[1])
        for port in (80, 1023, 65536):
            with self.assertRaises(snapshot.Refusal):
                dev.port_check(port)

    def test_missing_kvm_and_cli_fail_before_docker(self):
        with patch.object(dev, 'selectors'), patch.object(dev.shutil, 'which', return_value=None), \
                patch.object(dev.os, 'access', return_value=False), patch.object(dev, 'run') as run:
            with self.assertRaises(snapshot.Refusal) as error:
                dev.requirements()
            self.assertIn('CLI missing', str(error.exception))
            self.assertIn('/dev/kvm', str(error.exception))
            run.assert_not_called()

    def test_foreign_name_never_adopted(self):
        with patch.object(dev, 'requirements', return_value={}), patch.object(dev, 'settings_check'), \
                patch.object(dev, 'credentials_check'), \
                patch.object(dev, 'names', return_value=['demo-foreign']), patch.object(dev, 'sbx') as sbx:
            with self.assertRaisesRegex(snapshot.Refusal, 'outside localvm'):
                dev.create_guard(Path('/unused'), {'name': 'demo-foreign', 'network': STATE['network']})
            sbx.assert_not_called()

    def test_reused_name_with_different_id_refuses_stop_or_delete(self):
        state = {'name': 'demo-owned', 'id': 'original-id'}
        with patch.object(dev, 'names', return_value=[state['name']]), \
                patch.object(dev, 'sbx', return_value=json.dumps({'id': 'foreign-id'}).encode()):
            with self.assertRaisesRegex(snapshot.Refusal, 'foreign instance'):
                dev.owned(Path('/unused'), state)

    def test_snapshot_destroy_requires_a_review_that_still_matches_the_vm(self):
        with tempfile.TemporaryDirectory() as d:
            instance = Path(d) / 'demo-a'
            instance.mkdir()
            state = {**STATE, 'phase': 'ready',
                     'review': {'patch': 'changes.patch', 'sha256': hashlib.sha256(b'old').hexdigest()}}
            (instance / 'changes.patch').write_bytes(b'old')
            with patch.object(dev, 'owned', return_value={'sessions': 0}), patch.object(dev, 'sbx') as sbx, \
                    patch.object(dev, 'names', return_value=['demo-a']):
                with patch.object(dev, 'diff', return_value=b'new'):
                    with self.assertRaisesRegex(snapshot.Refusal, 'changed since the last review; run localvm review a'):
                        host.delete_guard(CONFIG, instance, state, 'demo-a')
                # Reviewed but not applied is pending work, like unreviewed work.
                with patch.object(dev, 'diff', return_value=b'old'):
                    with self.assertRaisesRegex(snapshot.Refusal, 'not applied; run localvm apply a, '
                                                'or localvm destroy a --force to lose its work'):
                        host.delete_guard(CONFIG, instance, state, 'a')
                state['applied'] = {'branch': 'localvm/demo-a', 'commit': state['review']['sha256']}
                with patch.object(dev, 'diff', return_value=b'old'), patch('sys.stdout', io.StringIO()) as out:
                    host.delete_guard(CONFIG, instance, state, 'demo-a')
                self.assertEqual(out.getvalue(), '')
                (instance / 'changes.patch').write_bytes(b'tampered')
                with patch.object(dev, 'diff', return_value=b'old'):
                    with self.assertRaisesRegex(snapshot.Refusal, 'changed on disk'):
                        host.delete_guard(CONFIG, instance, state, 'demo-a')
                sbx.assert_not_called()

    def test_active_agent_session_blocks_review_before_reading_work(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            root.chmod(0o700)
            instance = root / 'demo-a'
            instance.mkdir()
            (instance / 'state.json').write_text(json.dumps({'name': 'demo-a'}))
            with patch.object(dev, 'selectors'), patch.object(dev, 'owned', return_value={'sessions': 1}), \
                    patch.object(dev, 'diff') as diff:
                with self.assertRaisesRegex(snapshot.Refusal, 'session is open'):
                    host.quiet(CONFIG, instance, {'name': 'demo-a', 'phase': 'ready'})
                diff.assert_not_called()

    def test_init_policy_does_not_change_other_instances(self):
        with patch.object(dev, 'selectors'), patch.object(dev, 'requirements'), \
                patch.object(dev, 'names', return_value=['foreign']), patch.object(dev, 'sbx') as sbx:
            with self.assertRaisesRegex(snapshot.Refusal, 'NO existing'):
                host.init_guard()
            sbx.assert_not_called()

    def test_global_network_grants_refused_but_mount_governance_and_other_vms_do_not_widen_this_vm(self):
        fallback = {'id': 'default-deny-all', 'decision': 'deny', 'resource_type': 'network', 'scope': 'global'}
        mount = {'decision': 'allow', 'resource_type': 'filesystem:write', 'scope': 'global'}
        foreign = {'decision': 'allow', 'resource_type': 'network', 'scope': 'sandbox:foreign'}
        with patch.object(dev, 'sbx', return_value=json.dumps({'rules': [fallback, mount, foreign]}).encode()):
            dev.policy_check({})
        for kind in ('network', 'http'):
            grant = {'decision': 'allow', 'resource_type': kind, 'scope': 'global'}
            with patch.object(dev, 'sbx', return_value=json.dumps({'rules': [fallback, grant]}).encode()):
                with self.assertRaisesRegex(snapshot.Refusal, 'allow rules'):
                    dev.policy_check({})

    def test_unknown_policy_schema_or_missing_deny_fallback_refused(self):
        for data in ([], {}, {'rules': []}):
            with patch.object(dev, 'sbx', return_value=json.dumps(data).encode()):
                with self.assertRaises(snapshot.Refusal):
                    dev.policy_check({})

    def test_credentials_are_scoped_and_host_command_sources_refused(self):
        empty = {'secrets': [], 'custom_secrets': [], 'env_only_count': 0}
        state = {'name': 'demo-a', 'agent': 'codex'}
        for scoped in ({**empty, 'secrets': [{'service': 'openai', 'source': {'command': 'host-command'}}]},
                       {**empty, 'secrets': [{'name': 'openai', 'type': 'service', 'secret': '(command fixture)'}]},
                       {**empty, 'secrets': [{'name': 'openai', 'type': 'service', 'secret': '(unknown-source)'}]},
                       {**empty, 'secrets': [{'service': 'github'}]},
                       {**empty, 'custom_secrets': [{'name': 'custom'}]}):
            with patch.object(dev, 'sbx', side_effect=[json.dumps(empty).encode(), json.dumps(scoped).encode()]):
                with self.assertRaises(snapshot.Refusal):
                    dev.credentials_check(state)
        with patch.object(dev, 'sbx', side_effect=[json.dumps({**empty, 'secrets': [{'service': 'openai'}]}).encode(),
                                                 json.dumps(empty).encode()]):
            with self.assertRaisesRegex(snapshot.Refusal, 'global API'):
                dev.credentials_check(state)

    def test_global_oauth_subscription_is_distinct_from_global_api_keys(self):
        empty = {'secrets': [], 'custom_secrets': [], 'env_only_count': 0}
        oauth = {**empty, 'secrets': [{'name': 'openai', 'scope': 'global', 'type': 'service',
                                     'secret': '(oauth fixture)'}]}
        with patch.object(dev, 'sbx', side_effect=[json.dumps(oauth).encode(), json.dumps(empty).encode()]):
            self.assertTrue(dev.credentials_check({'name': 'demo-a', 'agent': 'codex'}))
        with patch.object(dev, 'sbx', side_effect=[json.dumps(oauth).encode(), json.dumps(empty).encode()]):
            self.assertFalse(dev.credentials_check({'name': 'demo-a', 'agent': 'claude'}))

    def test_codex_requires_login_before_creation_and_never_silently_recreates(self):
        state = {'name': 'demo-new', 'agent': 'codex', 'network': STATE['network']}
        with patch.object(dev, 'requirements'), patch.object(dev, 'settings_check'), \
                patch.object(dev, 'credentials_check', return_value=False), patch.object(dev, 'names', return_value=[]), \
                patch.object(dev, 'sbx') as sbx:
            with self.assertRaisesRegex(snapshot.Refusal, 'before creating'):
                dev.create_guard(Path('/unused'), state)
            sbx.assert_not_called()

    def test_only_a_claude_session_may_start_without_credential(self):
        with patch.object(dev, 'credentials_check', return_value=False), \
                patch.object(dev, 'sbx', return_value=b'{}'):
            dev.require_agent_auth({'name': 'demo-a', 'agent': 'claude'}, session=True)
            for state, session, message in (({'name': 'demo-a', 'agent': 'claude'}, False, '/login'),
                                            ({'name': 'demo-a', 'agent': 'codex'}, True, 'openai --oauth')):
                with self.subTest(state=state, session=session), self.assertRaisesRegex(snapshot.Refusal, message):
                    dev.require_agent_auth(state, session=session)

    def test_codex_oauth_rejects_stale_api_provider_without_modifying_it(self):
        state = {'name': 'demo-a', 'agent': 'codex'}
        with patch.object(dev, 'credentials_check', return_value=True), \
                patch.object(dev, 'sbx', return_value=json.dumps({'auth_mode': 'oauth · openai'}).encode()), \
                patch.object(dev, 'guest', return_value=b'null') as guest:
            with self.assertRaisesRegex(snapshot.Refusal, 'initialized before OAuth'):
                dev.require_agent_auth(state)
            self.assertEqual(guest.call_count, 1)

    def test_repeated_network_setup_adds_no_duplicate_rules(self):
        network = ['registry-1.docker.io:443', 'pypi.org:443']
        state = {'name': 'demo-a', 'agent': 'codex', 'network': {'mode': 'restricted', 'allow': network, 'udp': False}}
        policy = {'rules': [{'decision': 'allow', 'resource_type': 'network', 'resources': list(network)}]}
        with patch.object(dev, 'sbx', return_value=json.dumps(policy).encode()) as sbx:
            dev.sync_network(state)
            self.assertEqual(sbx.call_count, 1)
        policy['rules'][0]['resources'] = network[1:]
        with patch.object(dev, 'sbx', return_value=json.dumps(policy).encode()) as sbx:
            dev.sync_network(state)
            self.assertEqual(sbx.call_count, 2)
            self.assertEqual(sbx.call_args.args, ('policy', 'allow', 'network', '--sandbox', 'demo-a', network[0]))

    def test_sbx_failure_does_not_print_sensitive_output_or_use_host_docker(self):
        with self.assertRaises(snapshot.Refusal) as error:
            dev.run([sys.executable, '-c', 'import sys; print("FICTIVE"); sys.exit(1)'])
        self.assertNotIn('FICTIVE', str(error.exception))
        with patch.object(dev, 'run', side_effect=snapshot.Refusal('failed')) as run:
            with self.assertRaises(snapshot.Refusal):
                dev.sbx('exec', 'demo-a', 'docker', 'build', '.')
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], 'sbx')

    def test_vm_output_is_bounded_and_timeouts_do_not_fall_back(self):
        with patch.object(dev, 'OUTPUT_LIMIT', 100):
            with self.assertRaisesRegex(snapshot.Refusal, 'output exceeds'):
                dev.run([sys.executable, '-c', 'print("x"*1000)'])
        with self.assertRaisesRegex(snapshot.Refusal, 'timed out'):
            dev.run([sys.executable, '-c', 'import time; time.sleep(10)'], timeout=0.05)

    def test_noninteractive_commands_do_not_inherit_stdin(self):
        # An open pipe that never ends, like a terminal: codex exec would wait on it.
        read, write = os.pipe()
        saved = os.dup(0)
        os.dup2(read, 0)
        try:
            for capture in (True, False):
                output = io.StringIO()
                with patch('sys.stdout', output):
                    result = dev.run([sys.executable, '-c', 'import os; print(os.readlink("/proc/self/fd/0"))'],
                                     capture=capture)
                self.assertEqual((result if capture else output.getvalue().encode()).strip(), b'/dev/null')
        finally:
            os.dup2(saved, 0)
            for fd in (saved, read, write):
                os.close(fd)

    def test_noninteractive_output_is_bounded_and_terminal_controls_escaped(self):
        output = io.StringIO()
        with patch('sys.stdout', output):
            dev.run([sys.executable, '-c', 'print("\\x1b]52;c;FICTIVE\\x07\\u202e")'], capture=False)
        self.assertNotIn('\x1b', output.getvalue())
        self.assertNotIn('\u202e', output.getvalue())
        self.assertIn('\\u001b', output.getvalue())
        with patch.object(dev, 'OUTPUT_LIMIT', 100):
            with self.assertRaisesRegex(snapshot.Refusal, 'output exceeds'):
                dev.run([sys.executable, '-c', 'print("x"*1000)'], capture=False)

    def envelope(self, state, info):
        with patch.object(dev, 'owned', return_value=info), patch.object(dev, 'policy_check'), \
                patch.object(dev, 'sbx', return_value=b'{"rules": []}'):
            return dev.envelope(Path('/unused'), state)

    def test_mount_mcp_workdir_and_port_envelopes_fail_closed(self):
        state = {**STATE, 'image_digest': 'sha256:original'}
        info = {**INFO, 'image_digest': 'sha256:original'}
        self.envelope(state, info)
        for field, unsafe in (('host_mounts', ['/private']), ('runtime_mounts', ['/control']),
                              ('mcp_mode', 'dynamic'), ('mcp_servers', ['host-tool']),
                              ('ports', ['0.0.0.0:18400->9010/tcp4']), ('image_digest', 'sha256:other'),
                              ('effective_working_dir', '/home/op/project')):
            with self.subTest(field=field), self.assertRaises(snapshot.Refusal):
                self.envelope(state, {**info, field: unsafe})

    def test_clone_envelope_accepts_exactly_one_read_only_repository_mount(self):
        state = {**STATE, 'mode': 'clone', 'workdir': STATE['repo']}
        mount = {'container_target': dev.CLONE_SOURCE, 'host_path': STATE['repo'], 'read_only': True}
        info = {**INFO, 'host_mounts': [mount], 'effective_working_dir': STATE['repo']}
        self.envelope(state, info)
        for unsafe in ([], [{**mount, 'read_only': False}], [{**mount, 'host_path': '/home/op'}],
                       [{**mount, 'container_target': '/home/agent/workspace'}], [mount, mount],
                       [{**mount, 'propagation': 'shared'}]):
            with self.subTest(mounts=unsafe), self.assertRaisesRegex(snapshot.Refusal, 'mounts'):
                self.envelope(state, {**info, 'host_mounts': unsafe})
        with self.assertRaisesRegex(snapshot.Refusal, 'working directory'):
            self.envelope(state, {**info, 'effective_working_dir': dev.SNAPSHOT_WORK})
        with self.assertRaisesRegex(snapshot.Refusal, 'mounts'):
            self.envelope({**STATE}, info)

    def test_stopped_vm_ports_are_checked_after_restart_without_an_agent(self):
        # A stopped VM reports no ports.
        for stopped in ({**INFO, 'ports': None, 'state': 'stopped'},
                        {k: v for k, v in INFO.items() if k != 'ports'} | {'state': 'stopped'}):
            running = {**INFO, 'state': 'running'}
            with patch.object(dev, 'owned', side_effect=[stopped, running]), patch.object(dev, 'policy_check'), \
                    patch.object(dev, 'sbx', return_value=b'{"rules": []}') as sbx, patch('sys.stdout', io.StringIO()) as out:
                self.assertEqual(dev.envelope(Path('/unused'), STATE), running)
                self.assertEqual(sbx.call_args.args, ('run', '-d', '--name', 'demo-a'))
                self.assertEqual(out.getvalue(), 'started the stopped VM demo-a\n')

    def test_unknown_egress_or_udp_grant_refused_even_with_safe_vm_mounts(self):
        state = {**STATE, 'network': {**STATE['network'], 'allow': ['registry-1.docker.io:443']}}
        info = INFO
        allowed = {'decision': 'allow', 'resource_type': 'network', 'resources': ['registry-1.docker.io:443'],
                   'actions': ['net:connect:tcp']}
        with patch.object(dev, 'owned', return_value=info), patch.object(dev, 'policy_check'), \
                patch.object(dev, 'sbx', return_value=json.dumps({'rules': [allowed]}).encode()):
            dev.envelope(Path('/unused'), state)
        for resource, actions in (('**', ['net:connect:tcp']), ('192.168.0.0/16', ['net:connect:tcp']),
                                   ('pypi.org:443', ['net:connect:tcp']),
                                   ('registry-1.docker.io:443', ['net:connect:udp'])):
            rule = {'decision': 'allow', 'resource_type': 'network', 'resources': [resource], 'actions': actions}
            with patch.object(dev, 'owned', return_value=info), patch.object(dev, 'policy_check'), \
                    patch.object(dev, 'sbx', return_value=json.dumps({'rules': [rule]}).encode()):
                with self.assertRaisesRegex(snapshot.Refusal, 'network grant'):
                    dev.envelope(Path('/unused'), state)


class VersionTests(unittest.TestCase):
    def test_sbx_older_than_the_minimum_or_unreadable_is_refused(self):
        for line, accepted in ((b'sbx version v0.56.0 4e3a1998 (build 1)', True), (b'sbx version v0.56.12 x', True),
                               (b'sbx version v1.0.0 x', True), (b'sbx version v0.55.2 x', False),
                               (b'sbx version v0.9.0 x', False), (b'sbx version 0.56.0 x', False), (b'sbx', False)):
            with self.subTest(line=line), patch.object(dev.shutil, 'which', return_value='/usr/bin/sbx'), \
                    patch.object(dev, 'sbx', return_value=line):
                if accepted:
                    self.assertEqual(dev.sbx_version(), line.decode())
                else:
                    with self.assertRaisesRegex(snapshot.Refusal, 'needs sbx v0.56.0 or later'):
                        dev.sbx_version()


class HostEngineTests(unittest.TestCase):
    def test_missing_or_unreadable_host_docker_is_reported_not_compared(self):
        with patch.object(dev.shutil, 'which', return_value=None):
            self.assertEqual(dev.host_engine(), '')
        with patch.object(dev.shutil, 'which', return_value='/usr/bin/docker'), \
                patch.object(dev.Path, 'exists', return_value=True), \
                patch.object(dev, 'run', side_effect=snapshot.Refusal('denied')):
            self.assertEqual(dev.host_engine(), '')


class KitRuleTests(unittest.TestCase):
    def test_rules_added_by_the_codex_kit_do_not_need_project_entries(self):
        # Observed on a real VM: the Codex kit grants these itself, even when the project lists none.
        kit_rule = {'decision': 'allow', 'resource_type': 'network', 'actions': ['net:connect:tcp'],
                    'resources': sorted(dev.PROVIDERS['codex'] | {'api.github.com:443', 'deb.debian.org:80', 'dhi.io:80'})}
        with patch.object(dev, 'owned', return_value=INFO), patch.object(dev, 'policy_check'), \
                patch.object(dev, 'sbx', return_value=json.dumps({'rules': [kit_rule]}).encode()):
            dev.envelope(Path('/unused'), STATE)


class DestroyMessageTests(unittest.TestCase):
    def test_forced_destroy_names_what_is_lost_and_still_refuses_an_open_session(self):
        for mode, lost in (('snapshot', 'the unreviewed or unapplied work of a is lost'),
                           ('clone', 'the commits not fetched and the uncommitted files of a are lost')):
            with self.subTest(mode=mode), patch.object(dev, 'owned', return_value={'sessions': 0}), \
                    patch.object(host, 'confirm_delete') as confirm, patch('sys.stdout', io.StringIO()) as out:
                host.force_guard(CONFIG, Path('/unused'), {**STATE, 'mode': mode}, 'a')
            self.assertEqual(out.getvalue(), lost + '\n')
            confirm.assert_called_once_with('demo-a', 'a', 'a')
        with patch.object(dev, 'owned', return_value={'sessions': 1}), patch.object(host, 'confirm_delete') as confirm:
            with self.assertRaisesRegex(snapshot.Refusal, 'session is open'):
                host.force_guard(CONFIG, Path('/unused'), STATE, 'a')
            confirm.assert_not_called()
        # rm needs only the name, never the creation settings.
        host.transport_arguments({'name': 'demo-a'}, ['rm', '--force', 'demo-a'])

    def test_destroy_without_any_review_says_what_to_do(self):
        with patch.object(dev, 'owned', return_value={'sessions': 0}), patch.object(dev, 'sbx') as sbx, \
                patch.object(dev, 'names', return_value=['demo-a']), patch.object(dev, 'diff', return_value=b'changed'):
            with self.assertRaisesRegex(snapshot.Refusal, 'run localvm review a, or localvm destroy a --force'):
                host.delete_guard(CONFIG, Path('/unused'), {**STATE, 'phase': 'ready'}, 'demo-a')
            sbx.assert_not_called()

    def test_empty_snapshot_needs_no_review_and_still_requires_confirmation(self):
        for previous in (None, {'patch': 'missing.patch', 'sha256': 'stale'}):
            state = {**STATE, 'phase': 'ready'}
            if previous: state['review'] = previous
            with self.subTest(previous=previous), patch.object(dev, 'owned', return_value={'sessions': 0}), \
                    patch.object(dev, 'names', return_value=['demo-a']), patch.object(dev, 'diff', return_value=b''), \
                    patch.object(host, 'confirm_delete') as confirm, patch('sys.stdout', io.StringIO()) as out:
                host.delete_guard(CONFIG, Path('/unused'), state, 'demo-a')
                confirm.assert_called_once_with('demo-a', 'a', 'demo-a')
                self.assertIn('no code changes; review not required', out.getvalue())

    def test_destroy_cannot_skip_an_unreadable_diff_or_active_session(self):
        state = {**STATE, 'phase': 'ready'}
        with patch.object(dev, 'names', return_value=['demo-a']), patch.object(dev, 'diff') as diff, \
                patch.object(host, 'confirm_delete') as confirm:
            with patch.object(dev, 'owned', return_value={'sessions': 1}), self.assertRaisesRegex(snapshot.Refusal, 'session'):
                host.delete_guard(CONFIG, Path('/unused'), state, 'demo-a')
            diff.assert_not_called()
            diff.side_effect = snapshot.Refusal('diff unavailable')
            with patch.object(dev, 'owned', return_value={'sessions': 0}), self.assertRaisesRegex(snapshot.Refusal, 'diff unavailable'):
                host.delete_guard(CONFIG, Path('/unused'), state, 'demo-a')
            confirm.assert_not_called()

    def test_sbx_failure_says_a_retry_may_fix_a_sign_in_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / 'sbx'
            fake.write_text('#!/bin/sh\necho "token=FICTIVE"; echo "not signed in to Docker" >&2; exit 1\n')
            fake.chmod(0o700)
            with self.assertRaises(snapshot.Refusal) as error:
                dev.run([str(fake), '--no-input', 'ls'])
        self.assertIn('sbx ls failed', str(error.exception))
        self.assertIn('retry may work', str(error.exception))
        self.assertNotIn('FICTIVE', str(error.exception))


class PortTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.repo = make_repo(self.space.root / 'repo')
        self.config = project.load(self.space.write_config(config_data(self.repo)))
        self.root = Path(self.config['state_root'])
        project.private(self.root)

    def save(self, name, port, phase='prepared'):
        (self.root / name).mkdir()
        (self.root / name / 'state.json').write_text(json.dumps({'name': name, 'port': port, 'phase': phase}))

    def test_first_free_port_skips_reserved_and_busy_ones_but_not_removed_states(self):
        self.save('fixture-a', 22010)
        self.save('fixture-b', 22012, phase='removed')
        def busy(port):
            if port == 22011:
                raise snapshot.Refusal('busy')

        with patch.object(dev, 'port_check', side_effect=busy):
            self.assertEqual(host.choose_port(self.config, self.root / 'fixture-c', ''), 22012)
        with self.assertRaisesRegex(snapshot.Refusal, 'reserved by another instance'):
            host.choose_port(self.config, self.root / 'fixture-c', '22010')
        with self.assertRaises(snapshot.Refusal):
            host.choose_port(self.config, self.root / 'fixture-c', '8080')

    def test_a_full_range_says_what_to_do(self):
        with patch.object(dev, 'port_check', side_effect=snapshot.Refusal('busy')):
            with self.assertRaisesRegex(snapshot.Refusal, 'widen the range'):
                host.choose_port(self.config, self.root / 'fixture-c', '')

    def test_list_shows_phase_mode_port_and_vm_state(self):
        for name, phase, vm_id in (('fixture-a', 'ready', 'id-a'), ('fixture-b', 'removed', 'id-b'),
                                   ('fixture-c', 'ready', 'id-c')):
            (self.root / name).mkdir()
            (self.root / name / 'state.json').write_text(json.dumps(
                {'name': name, 'phase': phase, 'mode': 'snapshot', 'agent': 'claude', 'port': 22010,
                 'id': vm_id}))
        listing = {'fixture-a': {'id': 'id-a', 'status': 'running'}, 'fixture-c': {'id': 'other', 'status': 'running'}}
        output = io.StringIO()
        with patch.object(dev, 'listing', return_value=listing), patch('sys.stdout', output):
            host.list_instances(self.config, self.root)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[0].split(), ['NAME', 'PHASE', 'MODE', 'AGENT', 'PORT', 'VM'])
        self.assertEqual(lines[1].split(), ['a', 'ready', 'snapshot', 'claude', '22010', 'running'])
        self.assertEqual(lines[2].split()[-1], 'foreign')
        self.assertEqual(len(lines), 3)


class NamingTests(unittest.TestCase):
    def test_next_name_follows_every_name_ever_used_including_removed_ones(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config = {'namespace': 'demo'}
            self.assertEqual(host.next_name(config, root), 'demo-t1')
            for name in ('demo-t1', 'demo-t3', 'demo-feature', 'other-t9', '.demo-t7.lock'):
                (root / name).mkdir()
            self.assertEqual(host.next_name(config, root), 'demo-t4')
            self.assertEqual(host.next_name(config, root / 'absent'), 'demo-t1')


class ConfirmationTests(unittest.TestCase):
    """Typed confirmations: only a terminal is asked, and only the exact answer goes on."""

    def guard(self, confirmation, answer=None, terminal=True):
        with tempfile.TemporaryDirectory() as d:
            instance = Path(d)
            (instance / 'changes.patch').write_bytes(b'')
            state = {**STATE, 'phase': 'ready', 'review': {'patch': 'changes.patch',
                                                           'sha256': hashlib.sha256(b'').hexdigest()}}
            asked = []

            def typed(question):
                asked.append(question)
                return answer

            with patch.object(dev, 'owned', return_value={'sessions': 0}), patch.object(dev, 'diff', return_value=b''), \
                    patch.object(dev, 'names', return_value=['demo-a']), \
                    patch.object(host.prompt, 'interactive', return_value=terminal), \
                    patch.object(host.prompt, 'ask', side_effect=typed if terminal else host.prompt.ask), \
                    patch('sys.stdout', io.StringIO()):
                host.delete_guard(CONFIG, instance, state, confirmation)
            return asked

    def test_destroy_asks_for_the_short_name_and_accepts_nothing_else(self):
        self.assertEqual(self.guard('', 'a'), ['type a to delete it: '])
        for answer in ('', 'y', 'yes', 'demo-a', 'A'):
            with self.subTest(answer=answer), self.assertRaisesRegex(snapshot.Refusal, 'not deleted'):
                self.guard('', answer)
        self.assertEqual(self.guard('demo-a'), [])
        with self.assertRaisesRegex(snapshot.Refusal, 'not deleted'):
            self.guard('demo-b')

    def test_without_a_terminal_nothing_is_asked_and_destroy_is_refused(self):
        with self.assertRaisesRegex(snapshot.Refusal, 'needs a terminal'):
            self.guard('', 'a', terminal=False)

    def test_a_real_pseudo_terminal_answer_reaches_the_prompt(self):
        import pty
        code = ('import sys; sys.path.insert(0, sys.argv[1]); from localvm import prompt; '
                'print("ANSWER=" + repr(prompt.ask("type t1 to delete it: ")))')
        for typed, expected in ((b't1\n', "ANSWER='t1'"), (b'\x04', "ANSWER=''")):
            controller, terminal = pty.openpty()
            process = subprocess.Popen([sys.executable, '-I', '-c', code, str(Path(host.__file__).parents[1])],
                                       stdin=terminal, stdout=terminal, stderr=subprocess.PIPE)
            os.close(terminal)
            output = b''
            os.write(controller, typed)
            while True:
                try:
                    block = os.read(controller, 1024)
                except OSError:
                    break
                if not block:
                    break
                output += block
            os.close(controller)
            process.wait(timeout=10)
            process.stderr.close()
            with self.subTest(typed=typed):
                self.assertIn(b'type t1 to delete it: ', output)
                self.assertIn(expected.encode(), output)
        result = subprocess.run([sys.executable, '-I', '-c', code, str(Path(host.__file__).parents[1])],
                                input=b't1\n', capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'needs a terminal', result.stderr)


class ShellAndRemovalTests(unittest.TestCase):
    def test_the_shell_opens_bash_in_the_working_directory_and_its_exit_status_is_not_a_failure(self):
        state = {**STATE, 'workdir': dev.SNAPSHOT_WORK}
        for code in (0, 1, 126, 127, 130):  # The operator's last command, even one not found.
            with self.subTest(code=code), patch.object(dev.subprocess, 'run') as run:
                run.return_value.returncode = code
                dev.shell(state)
        self.assertEqual(run.call_args.args[0], ['sbx', '--no-input', 'exec', '-it', '-e', 'PAGER=less',
                                                 '-w', dev.SNAPSHOT_WORK, 'demo-a', 'bash'])
        self.assertNotIn('ANTHROPIC_API_KEY', run.call_args.kwargs['env'])
        with patch.object(dev.subprocess, 'run') as run:
            run.return_value.returncode = 125
            with self.assertRaisesRegex(dev.CommandFailed, 'sbx exec failed \\(exit 125\\)'):
                dev.shell(state)

    def test_the_shell_needs_a_completed_bootstrap(self):
        with patch.object(dev, 'shell') as shell, self.assertRaisesRegex(snapshot.Refusal, 'run localvm create a'):
            host.instance_operation(CONFIG, Path('/unused'), {**STATE, 'phase': 'created'}, 'shell', [])
        shell.assert_not_called()

    def test_rm_output_is_replaced_by_one_line(self):
        with patch.object(host, 'transport_arguments'), patch.object(dev, 'owned', return_value={'sessions': 0}), \
                patch.object(dev, 'sbx', return_value=b'warning: commits lost\nRemoved sandbox demo-a\n') as sbx, \
                patch('sys.stdout', io.StringIO()) as out:
            host.instance_operation(CONFIG, Path('/unused'), {**STATE, 'phase': 'ready', 'id': 'x'}, 'transport',
                                    ['rm', '--force', 'demo-a'])
        sbx.assert_called_once_with('rm', '--force', 'demo-a', timeout=900)
        self.assertEqual(out.getvalue(), 'removed the VM demo-a\n')

    def test_a_failed_rm_says_how_to_see_why(self):
        with patch.object(host, 'transport_arguments'), patch.object(dev, 'owned', return_value={'sessions': 0}), \
                patch.object(dev, 'sbx', side_effect=dev.CommandFailed('sbx rm failed (exit 1); output withheld')):
            with self.assertRaisesRegex(dev.CommandFailed, 'to see why, run sbx rm demo-a in your terminal; if it '
                                                           'is gone then, localvm destroy a marks it removed'):
                host.instance_operation(CONFIG, Path('/unused'), {**STATE, 'phase': 'ready', 'id': 'x'},
                                        'transport', ['rm', '--force', 'demo-a'])

    def test_an_instance_without_a_vm_points_to_create_not_to_a_new_name(self):
        with patch.object(dev, 'envelope') as envelope, \
                self.assertRaisesRegex(snapshot.Refusal, '^a has no VM yet; run localvm create a$'):
            host.instance_operation(CONFIG, Path('/unused'), {**STATE, 'phase': 'prepared'}, 'envelope', [])
        envelope.assert_not_called()

    def test_removed_marks_the_state_then_reports_the_tidy_without_failing_on_it(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            for tidy, expected in ((['deleted branch localvm/demo-a (abc), merged into HEAD'], 'deleted branch'),
                                   ([], ''),
                                   (snapshot.Refusal('git for-each-ref failed'), 'not tidied')):
                state = {**STATE, 'phase': 'ready'}
                with self.subTest(expected=expected), patch('sys.stdout', io.StringIO()) as out, \
                        patch.object(host.review, 'tidy', **({'side_effect': tidy} if isinstance(tidy, Exception)
                                                            else {'return_value': tidy})):
                    host.instance_operation(CONFIG, directory, state, 'removed', [])
                self.assertIn(expected, out.getvalue())
                if not tidy:
                    self.assertEqual(out.getvalue(), '')
                self.assertEqual(json.loads((directory / 'state.json').read_text())['phase'], 'removed')


class ConfigurationChangeTests(unittest.TestCase):
    def test_added_network_destinations_join_the_instance_and_removed_ones_stay(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            network = {'mode': 'restricted', 'allow': ['old.example:443', 'kept.example:443'], 'udp': False}
            state = {**STATE, 'phase': 'ready', 'id': 'x', 'network': network}
            config = {**CONFIG, 'network': {**network, 'allow': ['kept.example:443', 'new.example:443']}}
            with patch.object(dev, 'owned'), patch.object(dev, 'policy_check'), \
                    patch.object(dev, 'sync_network') as sync_network:
                host.instance_operation(config, directory, state, 'network', [])
            expected = {**network, 'allow': ['old.example:443', 'kept.example:443', 'new.example:443']}
            self.assertEqual(sync_network.call_args.args[0]['network'], expected)
            self.assertEqual(json.loads((directory / 'state.json').read_text())['network'], expected)

    def test_an_open_instance_gets_no_allow_list_from_a_restricted_configuration(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            network = {'mode': 'open', 'allow': [], 'udp': False}
            state = {**STATE, 'phase': 'ready', 'id': 'x', 'network': network}
            config = {**CONFIG, 'network': {'mode': 'restricted', 'allow': ['new.example:443'], 'udp': False}}
            with patch.object(dev, 'owned'), patch.object(dev, 'policy_check'), patch.object(dev, 'sync_network'):
                host.instance_operation(config, directory, state, 'network', [])
            self.assertEqual(json.loads((directory / 'state.json').read_text())['network'], network)

    def serve(self, adapter, health_fails=False):
        config = {**CONFIG, 'config': '/config.json', 'adapter': {'kind': 'commands', 'serve_timeout': 900, **adapter}}

        def development(state, adapter, action):
            if action == 'health' and health_fails:
                raise dev.CommandFailed('sbx exec failed (exit 1)')
        with patch.object(dev, 'credentials_check'), patch.object(dev, 'development', side_effect=development) as run, \
                patch('sys.stdout', io.StringIO()) as out:
            host.instance_operation(config, Path('/unused'), {**STATE, 'phase': 'ready'}, 'development', ['serve'])
        return [c.args[2] for c in run.call_args_list], out.getvalue().splitlines()

    def test_serve_runs_health_when_configured_and_says_ready_only_after_it(self):
        announce = 'serve: starts the app and must return (timeout 900 s, adapter.serve_timeout)'
        self.assertEqual(self.serve({'serve': ['up'], 'health': ['check']}),
                         (['serve', 'health'], [announce, 'ready: 127.0.0.1:18400']))
        self.assertEqual(self.serve({'serve': ['up']}),
                         (['serve'], [announce, 'started; not checked (no adapter.health): 127.0.0.1:18400']))
        with self.assertRaisesRegex(snapshot.Refusal, '^serve ran, but health failed$'):
            self.serve({'serve': ['up'], 'health': ['check']}, health_fails=True)

    def test_a_failed_adapter_command_is_named_instead_of_the_sbx_transport(self):
        config = {**CONFIG, 'config': '/config.json', 'adapter': {'kind': 'commands', 'test': ['make'], 'serve': ['up'],
                                                                  'serve_timeout': 600}}
        for action in ('test', 'serve'):
            with patch.object(dev, 'credentials_check'), patch('sys.stdout', io.StringIO()), \
                    patch.object(dev, 'development', side_effect=dev.CommandFailed('sbx exec failed (exit 1)')):
                with self.assertRaisesRegex(snapshot.Refusal, f'^{action} failed inside the VM; its output is above$'):
                    host.instance_operation(config, Path('/unused'), {**STATE, 'phase': 'ready'}, 'development',
                                            [action])

    def test_a_missing_command_is_refused_before_anything_runs(self):
        config = {**CONFIG, 'config': '/config.json', 'adapter': {'kind': 'commands', 'build': ['make']}}
        with patch.object(dev, 'credentials_check') as credentials, patch.object(dev, 'development') as development:
            with self.assertRaisesRegex(snapshot.Refusal, '^no adapter.health in /config.json$'):
                host.instance_operation(config, Path('/unused'), {**STATE, 'phase': 'ready'}, 'development',
                                        ['health'])
        credentials.assert_not_called()
        development.assert_not_called()
        with self.assertRaisesRegex(snapshot.Refusal, '^no adapter in /config.json'):
            host.resolve({**CONFIG, 'config': '/config.json'}, Path('/unused'), 'engine', 't1', '', False)

    def test_serve_has_its_own_timeout_and_build_keeps_1800_seconds(self):
        adapter = {'kind': 'commands', 'serve_timeout': 120, 'serve': ['up'], 'build': ['make']}
        for action, timeout in (('serve', 220), ('build', 1900)):
            with patch.object(dev, 'sbx'), patch.object(dev, 'guest') as guest:
                dev.development(STATE, adapter, action)
            self.assertEqual(guest.call_args.kwargs['timeout'], timeout)

    def test_development_commands_run_the_adapter_of_the_configuration(self):
        adapter = {'kind': 'commands', **{a: ['make', a] for a in ('build', 'test', 'serve', 'health')}}
        config = {**CONFIG, 'config': '/config.json', 'adapter': adapter}
        with patch.object(dev, 'credentials_check'), patch.object(dev, 'development') as development:
            host.instance_operation(config, Path('/unused'), {**STATE, 'phase': 'ready'}, 'development', ['build'])
        development.assert_called_once_with({**STATE, 'phase': 'ready'}, adapter, 'build')


class VmlessDestroyTests(unittest.TestCase):
    def test_an_instance_without_a_vm_is_retired_after_confirmation_without_a_review(self):
        for state, names in (({**STATE, 'phase': 'prepared'}, ['other']), ({**STATE, 'phase': 'ready', 'id': 'x'}, [])):
            with self.subTest(phase=state['phase']), patch.object(dev, 'names', return_value=names), \
                    patch.object(dev, 'owned') as owned, patch('sys.stdout', io.StringIO()) as out:
                host.delete_guard(CONFIG, Path('/unused'), state, 'a')
                with self.assertRaisesRegex(snapshot.Refusal, 'not deleted'):
                    host.delete_guard(CONFIG, Path('/unused'), state, 'b')
            owned.assert_not_called()
            self.assertIn('a has no VM', out.getvalue())

    def test_a_vm_that_still_exists_or_an_interrupted_creation_takes_the_normal_path(self):
        with patch.object(dev, 'names', return_value=['demo-a']):
            self.assertTrue(host.vm_exists({**STATE, 'phase': 'ready', 'id': 'x'}))
        with patch.object(dev, 'names') as names:
            self.assertTrue(host.vm_exists({**STATE, 'phase': 'creating'}))
            self.assertFalse(host.vm_exists({**STATE, 'phase': 'prepared'}))
            names.assert_not_called()

    def test_status_reports_a_vanished_vm_instead_of_refusing(self):
        state = {**STATE, 'phase': 'ready', 'id': 'x', 'source_commit': 'a' * 40}
        with patch.object(dev, 'owned', side_effect=snapshot.Refusal('managed VM absent')), \
                patch('sys.stdout', io.StringIO()) as out:
            host.status(CONFIG, Path('/unused'), state, False)
        self.assertIn('VM       absent or foreign', out.getvalue())
        self.assertIn('next: localvm destroy a    # the VM is gone', out.getvalue())


class ApplyNextStepsTests(unittest.TestCase):
    def test_apply_names_each_submodule_branch_to_merge_before_the_project(self):
        applied = {'branch': 'localvm/demo-a', 'commit': 'f' * 40, 'submodules': ['vendor/child']}
        state = {**STATE, 'review': {'patch': 'p'}}

        def apply(*_args):
            state['applied'] = applied
            return 'applied'

        with patch.object(host.review, 'apply', side_effect=apply), patch.object(dev, 'save'), \
                patch.object(host.review, 'extra_controls', return_value=()), \
                patch('sys.stdout', io.StringIO()) as out:
            host.apply_operation(CONFIG, Path('/unused'), state, False, '', False, False)
        self.assertEqual(out.getvalue().split('\n')[-6:], [
            'next:',
            '  # vendor/child: merge localvm/demo-a into the branch you publish, and push it before the project',
            '  git merge localvm/demo-a', '  git submodule update', '  localvm destroy a', ''])

class StatusTests(unittest.TestCase):
    def lines(self, **changes):
        state = {**STATE, 'phase': 'ready', 'source_commit': 'a' * 40, **changes}
        return host.status_lines(CONFIG, state, {'state': 'running', 'sessions': 0})

    def test_status_is_human_and_ends_with_the_next_step(self):
        lines = self.lines()
        self.assertEqual(lines[0], 'a (demo-a): ready')
        self.assertIn('  mode     snapshot, imported commit aaaaaaaaaaaa', lines)
        self.assertIn('  VM       running, 0 open sessions', lines)
        self.assertIn('  port     127.0.0.1:18400 -> guest 9010', lines)
        url = {**CONFIG, 'ports': {**CONFIG['ports'], 'url': 'postgresql://{host}/app'}}
        self.assertIn('  port     postgresql://127.0.0.1:18400/app -> guest 9010',
                      host.status_lines(url, {**STATE, 'phase': 'ready', 'source_commit': 'a' * 40}, {}))
        self.assertEqual(lines[-4:], ['', 'next:', '  localvm agent a', '  localvm review a'])
        review = {'patch': 'p', 'sha256': 'f' * 64}
        self.assertEqual(self.lines(review=review)[-1], 'next: localvm apply a')
        applied = self.lines(review=review, applied={'branch': 'localvm/demo-a', 'commit': 'f' * 64})
        self.assertIn('  review   applied as branch localvm/demo-a', applied)
        self.assertEqual(applied[-3:], ['next:', '  git merge localvm/demo-a', '  localvm destroy a'])
        self.assertEqual(self.lines(phase='prepared')[-1], 'next: localvm agent a')
        self.assertEqual(self.lines(phase='creating')[-1],
                         'next: # see "Recovering an interrupted creation" in docs/troubleshooting.md')
        empty = self.lines(review={'patch': 'p', 'sha256': hashlib.sha256(b'').hexdigest()})
        self.assertIn('  review   nothing to apply', empty)

    def test_next_lines_hold_one_command_each_and_bold_the_label_only_on_a_terminal(self):
        self.assertEqual(host.prompt.next_lines('localvm apply a'), ['', 'next: localvm apply a'])
        self.assertEqual(host.prompt.next_lines('git merge b', 'localvm destroy a'),
                         ['', 'next:', '  git merge b', '  localvm destroy a'])
        with patch('sys.stdout') as out:
            out.isatty.return_value = True
            self.assertEqual(host.prompt.next_lines('localvm apply a'), ['', '\x1b[1mnext:\x1b[0m localvm apply a'])

    def test_status_json_keeps_its_fields(self):
        state = {**STATE, 'phase': 'prepared', 'source_commit': 'a' * 40}
        with patch.object(dev, 'sbx') as sbx, patch('sys.stdout', io.StringIO()) as out:
            host.status(CONFIG, Path('/unused'), state, True)
        sbx.assert_not_called()
        self.assertEqual(set(json.loads(out.getvalue())), {'name', 'mode', 'agent', 'phase', 'port', 'source_commit',
                                                           'id', 'state', 'sessions',
                                                           'network', 'lineage', 'handed_over_to'})
        self.assertEqual(json.loads(out.getvalue())['network'], STATE['network'])


class EngineLineTests(unittest.TestCase):
    def test_the_guest_report_becomes_one_escaped_human_line(self):
        line = host.engine_line(json.dumps({'internal_engine': 'abcdef0123456789', 'name': 'vm\x1b[2J',
                                            'host_engine_different': True}).encode())
        self.assertEqual(line, 'VM Docker engine vm\\u001b[2J (abcdef012345): its own, not the host engine')
        line = host.engine_line(b'{"internal_engine": "x", "name": "n", "host_engine_different": "not compared"}')
        self.assertIn('not compared', line)
        with self.assertRaises(snapshot.Refusal):
            host.engine_line(b'[]')


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.repo = make_repo(self.space.root / 'repo')
        self.path = self.space.write_config(config_data(self.repo))

    def run_doctor(self, config_arg=None, **overrides):
        settings = overrides.pop('settings', [])
        oauth = overrides.pop('oauth', {'anthropic', 'openai'})
        signed = overrides.pop('signed_in', True)
        policy = overrides.pop('policy', None)
        with patch.object(host.platform, 'system', return_value='Linux'), \
                patch.object(host.os, 'access', return_value=True), \
                patch.object(dev, 'disk_free', return_value=50 * 1024**3), \
                patch.object(dev, 'sbx_version', return_value='sbx version v0.56.0 abc'), \
                patch.object(dev, 'signed_in', return_value=signed), \
                patch.object(dev, 'settings_fixes', return_value=settings), \
                patch.object(dev, 'policy_check', side_effect=policy), \
                patch.object(dev, 'global_oauth', return_value=oauth), \
                patch.object(dev, 'sbx') as sbx, patch('sys.stdout', io.StringIO()) as out:
            ok = host.doctor(str(self.path) if config_arg is None else config_arg)
        sbx.assert_not_called()
        return ok, out.getvalue().splitlines()

    def test_every_check_passes_on_a_ready_workstation(self):
        ok, lines = self.run_doctor()
        self.assertTrue(ok)
        self.assertTrue(all(line.startswith('ok    ') for line in lines), lines)
        self.assertEqual([line.split(':')[0][6:] for line in lines],
                         ['Linux', 'KVM', 'disk', 'environment', 'sbx', 'sbx sign-in', 'sbx settings',
                          'network policy', 'provider secrets', 'configuration', 'Git identity', 'claude sign-in',
                          'codex sign-in'])

    def test_each_failure_says_what_to_run_and_fails_the_command(self):
        cases = [({'signed_in': False}, 'FAIL  sbx sign-in: run sbx login'),
                 ({'settings': ["sbx settings set telemetry.disabled 'true'"]},
                  "FAIL  sbx settings: run sbx settings set telemetry.disabled 'true'"),
                 ({'policy': snapshot.Refusal('deny-all fallback missing; run localvm init-policy')},
                  'FAIL  network policy: deny-all fallback missing; run localvm init-policy'),
                 ({'oauth': {'anthropic'}}, 'FAIL  codex sign-in: run sbx secret set openai --oauth, or remove codex')]
        for overrides, expected in cases:
            with self.subTest(expected=expected):
                ok, lines = self.run_doctor(**overrides)
                self.assertFalse(ok)
                self.assertTrue(any(line.startswith(expected) for line in lines), lines)
        with patch.dict(os.environ, {'DOCKER_HOST': 'tcp://elsewhere'}):
            ok, lines = self.run_doctor()
        self.assertFalse(ok)
        self.assertIn('FAIL  environment: unset DOCKER_HOST; it could select another engine', lines)

    def test_claude_without_sign_in_passes_because_its_session_asks_for_login(self):
        ok, lines = self.run_doctor(oauth={'openai'})
        self.assertTrue(ok)
        self.assertIn('ok    claude sign-in: not yet; sign in with /login in the first localvm agent claude session',
                      lines)

    def test_a_missing_configuration_is_one_failed_line_not_a_crash(self):
        self.path.unlink()
        with cwd(self.repo):
            ok, lines = self.run_doctor('')
        self.assertFalse(ok)
        self.assertTrue(lines[-1].startswith('FAIL  configuration: no configuration for'))
