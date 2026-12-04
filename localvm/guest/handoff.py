#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Carry a VM's Git work into another VM of the same import: read it in one, import it in the other.

Runs inside a VM, on a workspace that an agent controls: Git runs without global, system or
hook configuration, with a fixed PATH and timeouts, and every commit id is checked.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

COMMIT = re.compile(r'[0-9a-f]{40,64}')
MAX_BUNDLE = 256 * 1024**2
MAX_IDS = 10000
ENV = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/nonexistent', 'GIT_CONFIG_GLOBAL': '/dev/null',
       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1'}


def git(work: Path, *args: str, env=None, check=True) -> str:
    result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args],
                            cwd=work, env={**ENV, **(env or {})}, capture_output=True, timeout=300)
    if check and result.returncode:
        raise RuntimeError(f'git {args[0]} failed (exit {result.returncode})')
    return result.stdout.decode('utf-8', 'backslashreplace').strip()


def commit(value: str) -> str:
    if not COMMIT.fullmatch(value):
        raise RuntimeError('unexpected commit id')
    return value


def inspect(work: Path) -> dict:
    head = commit(git(work, 'rev-parse', '--verify', 'HEAD^{commit}'))
    branch = git(work, 'symbolic-ref', '--quiet', '--short', 'HEAD', check=False) or None
    roots = git(work, 'rev-list', '--max-parents=0', head).split()
    others = [b for b in git(work, 'for-each-ref', '--format=%(refname:short)', 'refs/heads/').split('\n')
              if b and b != branch]
    stash = bool(git(work, 'rev-parse', '--verify', '--quiet', 'refs/stash', check=False))
    # The root is the imported snapshot, not work: count only what came after it.
    ids = git(work, 'rev-list', '--min-parents=1', f'--max-count={MAX_IDS}', head).split()
    return {'head': head, 'branch': branch, 'commits': int(git(work, 'rev-list', '--count', head)) - len(roots),
            'other_branches': others, 'stash': stash, 'ids': ids}


def bundle(work: Path, out: Path) -> None:
    git(work, 'bundle', 'create', '--quiet', str(out), 'HEAD')
    if out.stat().st_size > MAX_BUNDLE:
        raise RuntimeError('bundle exceeds 256 MiB')


def import_work(work: Path, bundle_file: Path, patch: Path, base: str, head: str, branch: str, tag: str,
                save_ref: str = '') -> str:
    commit(base)
    commit(head)
    git(work, 'bundle', 'verify', '--quiet', str(bundle_file))
    git(work, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', str(bundle_file),
        '+HEAD:refs/localvm/incoming')
    if git(work, 'rev-parse', '--verify', 'refs/localvm/incoming^{commit}') != head:
        raise RuntimeError('the bundle does not hold the expected commit')
    roots = git(work, 'rev-list', '--max-parents=0', head).split()
    if len(roots) != 1 or git(work, 'rev-parse', roots[0] + '^{tree}') != git(work, 'rev-parse', base + '^{tree}'):
        raise RuntimeError('the carried work does not start from the same import')
    if save_ref:
        # The whole current work, uncommitted changes included, as one commit on top of HEAD.
        with tempfile.TemporaryDirectory(prefix='localvm-handoff-') as raw:
            index = {'GIT_INDEX_FILE': str(Path(raw) / 'index')}
            git(work, 'read-tree', 'HEAD', env=index)
            git(work, 'add', '--all', env=index)
            tree = git(work, 'write-tree', env=index)
        identity = {'GIT_AUTHOR_NAME': 'localvm', 'GIT_AUTHOR_EMAIL': 'localvm@localvm.invalid',
                    'GIT_COMMITTER_NAME': 'localvm', 'GIT_COMMITTER_EMAIL': 'localvm@localvm.invalid'}
        saved = git(work, 'commit-tree', '-p', 'HEAD', '-m', 'localvm: work saved before a handoff', tree,
                    env=identity)
        git(work, 'update-ref', save_ref, commit(saved))
    if branch:
        git(work, 'checkout', '--quiet', '-f', '-B', branch, head)
    else:
        git(work, 'checkout', '--quiet', '-f', '--detach', head)
    # Ignored files (dependencies, builds, data) stay: no -x.
    git(work, 'clean', '-f', '-d', '--quiet')
    if patch.stat().st_size:
        # No --index: files that were untracked in the source stay untracked here.
        git(work, 'apply', '--binary', str(patch))
    git(work, 'tag', '-f', tag, head)
    git(work, 'update-ref', '-d', 'refs/localvm/incoming')
    return commit(git(work, 'rev-parse', 'HEAD'))


if __name__ == '__main__':
    action, work, *rest = sys.argv[1:]
    if action == 'inspect':
        print(json.dumps(inspect(Path(work))))
    elif action == 'bundle':
        bundle(Path(work), Path(rest[0]))
    elif action == 'import':
        print(import_work(Path(work), Path(rest[0]), Path(rest[1]), *rest[2:]))
    else:
        raise SystemExit('unknown action')
