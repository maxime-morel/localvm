#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Initialize a pristine VM snapshot, or resume it without overwriting edited files."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile


def initialize(work: Path, source: Path, expected_hash: str) -> str:
    if hashlib.sha256(source.read_bytes()).hexdigest() != expected_hash:
        raise RuntimeError('source archive hash mismatch')
    work.mkdir(exist_ok=True)
    with tarfile.open(source) as archive:
        expected = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}
        if not any(work.iterdir()):
            archive.extractall(work, filter='data')
        else:
            actual = set()
            for path in work.rglob('*'):
                rel = path.relative_to(work)
                if '.git' in rel.parts:
                    continue
                if path.is_symlink():
                    raise RuntimeError('workspace contains a symlink; no overwrite')
                if path.is_file():
                    actual.add(str(rel))
            if actual != set(expected):
                raise RuntimeError('workspace changed; no overwrite')
            if any((work / name).read_bytes() != content for name, content in expected.items()):
                raise RuntimeError('workspace changed; no overwrite')
    env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')

    def git(*args):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=work, env=env)

    if not (work / '.git').exists():
        git('-c', 'init.templateDir=', 'init', '-b', 'sandbox')
    git('config', 'user.name', 'Sandbox developer')
    git('config', 'user.email', 'sandbox@example.invalid')
    git('config', 'commit.gpgsign', 'false')
    git('config', 'core.hooksPath', '/dev/null')
    head = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], cwd=work, env=env, capture_output=True)
    if head.returncode:
        # --force: a file the host tracks stays in the base even if .gitignore matches it,
        # so the agent's edits to it appear in the export.
        git('add', '--all', '--force')
        git('commit', '-m', 'Prepared committed source; no personal history')
    return git('rev-parse', 'HEAD').decode().strip()


if __name__ == '__main__':
    print(initialize(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]))
