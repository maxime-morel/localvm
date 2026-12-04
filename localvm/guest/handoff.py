#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Carry a VM's Git work into another VM of the same project: read it in one, import it in the other.

Snapshot mode carries the branch as a bundle. Clone mode fetches it from the read-only source mount,
where the host has just fetched it under refs/sandboxes/<source>/.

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
MAX_PATCH = 32 * 1024**2
MAX_IDS = 10000
MAX_SUBJECTS = 10
ENV = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/nonexistent', 'GIT_CONFIG_GLOBAL': '/dev/null',
       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1'}
DIFF = ('--binary', '--no-renames', '--no-ext-diff', '--no-textconv', '--no-color')


def run(work: Path, *args: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args],
                          cwd=work, env={**ENV, **(env or {})}, capture_output=True, timeout=300)


def git(work: Path, *args: str, env=None, check=True) -> str:
    result = run(work, *args, env=env)
    if check and result.returncode:
        raise RuntimeError(f'git {args[0]} failed (exit {result.returncode})')
    return result.stdout.decode('utf-8', 'backslashreplace').strip()


def commit(value: str) -> str:
    if not COMMIT.fullmatch(value):
        raise RuntimeError('unexpected commit id')
    return value


def inspect(work: Path, *known: str) -> dict:
    """The current branch and its work. Without known commits (snapshot), the work is everything after the
    import's root commit; in clone mode, it is what none of the known commits (base, cloned branches) has."""
    head = commit(git(work, 'rev-parse', '--verify', 'HEAD^{commit}'))
    branch = git(work, 'symbolic-ref', '--quiet', '--short', 'HEAD', check=False) or None
    others = [b for b in git(work, 'for-each-ref', '--format=%(refname:short)', 'refs/heads/').split('\n')
              if b and b != branch]
    stash = bool(git(work, 'rev-parse', '--verify', '--quiet', 'refs/stash', check=False))
    if known:
        exclude = ['^' + commit(k) for k in known]
        count = int(git(work, 'rev-list', '--count', head, *exclude))
        ids = git(work, 'rev-list', f'--max-count={MAX_IDS}', head, *exclude).split()
    else:
        roots = git(work, 'rev-list', '--max-parents=0', head).split()
        count = int(git(work, 'rev-list', '--count', head)) - len(roots)
        # The root is the imported snapshot, not work: list only what came after it.
        ids = git(work, 'rev-list', '--min-parents=1', f'--max-count={MAX_IDS}', head).split()
    return {'head': head, 'branch': branch, 'commits': count, 'other_branches': others, 'stash': stash, 'ids': ids}


def work_tree(work: Path, start: str, env=None) -> str:
    """The tree of the whole work tree, untracked files included and ignored ones left out, built in a
    private index from a commit: the workspace's own index is never touched."""
    with tempfile.TemporaryDirectory(prefix='localvm-handoff-') as raw:
        index = {**(env or {}), 'GIT_INDEX_FILE': str(Path(raw) / 'index')}
        git(work, 'read-tree', start, env=index)
        git(work, 'add', '--all', env=index)
        return git(work, 'write-tree', env=index)


def uncommitted(work: Path, head: str) -> bytes:
    """Clone mode: the uncommitted changes against head, untracked files included, as a binary patch.
    New objects go to a throwaway object directory, so nothing is written in this repository."""
    commit(head)
    objects = git(work, 'rev-parse', '--path-format=absolute', '--git-path', 'objects')
    with tempfile.TemporaryDirectory(prefix='localvm-objects-') as scratch:
        env = {'GIT_OBJECT_DIRECTORY': scratch, 'GIT_ALTERNATE_OBJECT_DIRECTORIES': objects}
        tree = work_tree(work, head, env)
        result = run(work, 'diff', *DIFF, head, tree, env=env)
    if result.returncode:
        raise RuntimeError(f'git diff failed (exit {result.returncode})')
    if len(result.stdout) > MAX_PATCH:
        raise RuntimeError('uncommitted changes exceed 32 MiB')
    return result.stdout


def since(work: Path, old: str) -> dict:
    """Clone mode, before a return: what this workspace did after it handed over commit old."""
    commit(old)
    if run(work, 'cat-file', '-e', old + '^{commit}').returncode:
        return {'known': False}
    count = int(git(work, 'rev-list', '--count', 'HEAD', '^' + old))
    subjects = git(work, 'log', '--no-decorate', '--no-color', '--format=%s', f'--max-count={MAX_SUBJECTS}',
                   'HEAD', '^' + old)
    dirty = bool(git(work, 'status', '--porcelain', '--untracked-files=normal'))
    return {'known': True, 'commits': count, 'subjects': subjects.split('\n') if subjects else [], 'dirty': dirty}


def bundle(work: Path, out: Path) -> None:
    git(work, 'bundle', 'create', '--quiet', str(out), 'HEAD')
    if out.stat().st_size > MAX_BUNDLE:
        raise RuntimeError('bundle exceeds 256 MiB')


def place(work: Path, patch: Path, head: str, branch: str, tag: str, save_ref: str) -> str:
    """Check out the carried commit, fetched as refs/localvm/incoming, then its uncommitted changes."""
    if save_ref:
        # The whole current work, uncommitted changes included, as one commit on top of HEAD.
        tree = work_tree(work, 'HEAD')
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
    return place(work, patch, head, branch, tag, save_ref)


def import_clone(work: Path, mount: Path, ref: str, patch: Path, head: str, branch: str, tag: str,
                 save_ref: str = '') -> str:
    """Clone mode: fetch the source's branch from the host repository, read-only, and check it is the
    commit the host read."""
    commit(head)
    if (not re.fullmatch(r'refs/sandboxes/[a-z0-9-]+/[A-Za-z0-9._/-]+', ref)
            or run(work, 'check-ref-format', ref).returncode):
        raise RuntimeError('unexpected source ref')
    git(work, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules', str(mount),
        f'+{ref}:refs/localvm/incoming')
    if git(work, 'rev-parse', '--verify', 'refs/localvm/incoming^{commit}') != head:
        git(work, 'update-ref', '-d', 'refs/localvm/incoming')
        raise RuntimeError('the source branch is no longer at the expected commit')
    return place(work, patch, head, branch, tag, save_ref)


if __name__ == '__main__':
    action, work, *rest = sys.argv[1:]
    if action == 'inspect':
        print(json.dumps(inspect(Path(work), *rest)))
    elif action == 'uncommitted':
        sys.stdout.buffer.write(uncommitted(Path(work), rest[0]))
    elif action == 'since':
        print(json.dumps(since(Path(work), rest[0])))
    elif action == 'bundle':
        bundle(Path(work), Path(rest[0]))
    elif action == 'import':
        print(import_work(Path(work), Path(rest[0]), Path(rest[1]), *rest[2:]))
    elif action == 'import-clone':
        print(import_clone(Path(work), Path(rest[0]), rest[1], Path(rest[2]), *rest[3:]))
    else:
        raise SystemExit('unknown action')
