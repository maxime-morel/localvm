"""Shared fixtures: real Git repositories and private XDG directories, never sbx."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import pty
import subprocess
import tempfile
from unittest.mock import patch

from localvm.snapshot import git

CHECKOUT = Path(__file__).resolve().parents[1]
CLI = CHECKOUT / 'bin' / 'localvm'


def in_terminal(argv: list[str], env: dict, cwd: Path) -> subprocess.CompletedProcess:
    """Run with stdin and stdout on a pseudo-terminal, as an operator would; stderr stays a pipe."""
    controller, terminal = pty.openpty()
    process = subprocess.Popen(argv, env=env, cwd=cwd, stdin=terminal, stdout=terminal,
                               stderr=subprocess.PIPE, text=True)
    os.close(terminal)
    output = b''
    while True:
        try:
            block = os.read(controller, 4096)
        except OSError:  # EIO: the child closed the terminal.
            break
        if not block:
            break
        output += block
    os.close(controller)
    process.wait(timeout=20)
    with process.stderr:
        errors = process.stderr.read()
    return subprocess.CompletedProcess(argv, process.returncode, output.decode().replace('\r\n', '\n'), errors)


def make_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True)
    git(path, '-c', 'init.templateDir=', 'init', '-b', 'main')
    for key, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid'),
                       ('commit.gpgsign', 'false')]:
        git(path, 'config', key, value)
    for name, content in (files or {'AGENTS.md': 'Fictitious project\n', 'code.txt': 'initial\n'}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content)
    commit(path)
    return path


def commit(repo: Path, message: str = 'fixture') -> str:
    git(repo, 'add', '--all')
    git(repo, 'commit', '-q', '-m', message)
    return git(repo, 'rev-parse', 'HEAD').decode().strip()


def config_data(repo: Path, namespace: str = 'fixture', mode: str = 'snapshot') -> dict:
    return {'version': 1, 'mode': mode, 'repo': str(repo), 'namespace': namespace,
            'ports': {'guest': 9010, 'min': 22010, 'max': 22099},
            'resources': {'cpus': 2, 'memory': '2g'},
            'agents': {'claude': 'docker.io/sbx/claude:latest', 'codex': 'docker.io/sbx/codex:latest'},
            'network': {'mode': 'restricted', 'allow': ['registry-1.docker.io:443']},
            'adapter': {'kind': 'commands', **{a: ['python3', 'fixture.py', a]
                                              for a in ('build', 'test', 'serve', 'health')}}}


class Workspace:
    """A temporary root with its own XDG config/state homes, active for the test's duration."""

    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory(prefix='localvm test ')
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {'XDG_CONFIG_HOME': str(self.root / 'config'), 'XDG_STATE_HOME': str(self.root / 'state')}
        environment = patch.dict(os.environ, self.env)
        environment.start()
        test.addCleanup(environment.stop)

    @property
    def projects(self) -> Path:
        return self.root / 'config' / 'localvm' / 'projects'

    def write_config(self, data: dict, name: str | None = None) -> Path:
        self.projects.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.projects / f'{name or data["namespace"]}.json'
        path.write_text(json.dumps(data))
        return path


@contextlib.contextmanager
def cwd(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)
