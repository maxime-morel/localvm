"""The optional installer and the demo script, in temporary homes."""
import json
import os
import shlex
import subprocess
import unittest

from localvm import project
from localvm.snapshot import clean_env, git
from tests.support import CHECKOUT, CLI, Workspace

INSTALL = CHECKOUT / 'install.sh'


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.bin = self.space.root / 'bin dir'
        self.data = self.space.root / 'data'
        self.env = {**clean_env(), **self.space.env, 'BIN_DIR': str(self.bin), 'XDG_DATA_HOME': str(self.data)}
        self.link = self.bin / 'localvm'
        self.stub = self.data / 'bash-completion/completions/localvm'

    def install(self, *args):
        return subprocess.run(['/bin/bash', str(INSTALL), *args], env=self.env, capture_output=True, text=True,
                              timeout=10)

    def test_install_is_idempotent_and_the_link_runs_this_checkout(self):
        for _ in range(2):
            result = self.install()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(self.link), str(CLI))
        self.assertTrue(self.stub.read_text().startswith('source <(') and 'completion bash' in self.stub.read_text())
        help_text = subprocess.run([str(self.link), '--help'], env=self.env, capture_output=True, text=True,
                                   cwd=self.space.root).stdout
        self.assertIn('localvm [--config FILE] COMMAND', help_text)
        completion = subprocess.run(['/bin/bash', '-c', f'source {shlex.quote(str(self.stub))}; complete -p localvm'],
                                    env=self.env, capture_output=True, text=True)
        self.assertIn('_localvm', completion.stdout, completion.stderr)

    def test_uninstall_removes_only_what_it_installed(self):
        self.install()
        result = self.install('--uninstall')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.link.exists() or self.link.is_symlink())
        self.assertFalse(self.stub.exists())
        self.bin.mkdir(exist_ok=True)
        self.link.symlink_to('/usr/bin/true')
        self.stub.write_text('# the operator own completion\n')
        result = self.install('--uninstall')
        self.assertIn('kept', result.stdout)
        self.assertTrue(self.link.is_symlink())
        self.assertTrue(self.stub.exists())

    def test_install_refuses_to_replace_a_foreign_file(self):
        self.bin.mkdir()
        self.link.write_text('#!/bin/sh\n')
        result = self.install()
        self.assertEqual(result.returncode, 2)
        self.assertIn('not a symlink', result.stderr)
        self.assertEqual(self.link.read_text(), '#!/bin/sh\n')
        self.assertNotEqual(self.install('--bogus').returncode, 0)


class DemoTests(unittest.TestCase):
    def test_init_demo_creates_a_repository_and_its_configuration(self):
        space = Workspace(self)
        dest = space.root / 'demo-clone'
        env = {**clean_env(), **space.env}
        result = subprocess.run(['/bin/bash', str(CHECKOUT / 'examples/init-demo.sh'), str(dest), '--mode', 'clone'],
                                env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(git(dest, 'status', '--porcelain'), b'')
        config = project.load(space.projects / 'demo-clone.json')
        self.assertEqual((config['mode'], config['repo']), ('clone', str(dest)))
        self.assertIn('It is minimal', result.stdout)
        # The demo's own needs come from examples/, not from the core template.
        demo = json.loads((CHECKOUT / 'examples/demo-config.json').read_text())
        self.assertEqual(config['ports']['url'], 'http://{host}/')
        self.assertEqual((config['ports']['guest'], config['network']['allow'], config['adapter']),
                         (9010, demo['network']['allow'], {**demo['adapter'], 'serve_timeout': 600}))
        template = json.loads(project.TEMPLATE.read_text())
        self.assertEqual((template['network'], 'adapter' in template), ({'mode': 'restricted', 'allow': []}, False))
        self.assertEqual(oct((space.projects / 'demo-clone.json').stat().st_mode & 0o777), '0o600')
        again = subprocess.run(['/bin/bash', str(CHECKOUT / 'examples/init-demo.sh'), str(dest)],
                               env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(again.returncode, 2)


if __name__ == '__main__':
    unittest.main()
