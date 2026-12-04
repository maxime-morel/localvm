#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""VM-only diff in a disposable Git database, ignoring the guest's control config.

The guest remains untrusted: this improves reproducibility, not attestation.
Only object files are copied; no refs, replacement refs, config, hooks, index,
info/attributes, info/exclude, alternates or external object directories are used.
"""
from __future__ import annotations

import base64
import contextlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


COMMIT = re.compile(r'[0-9a-f]{40,64}')
MAX_COMMITS = 100
MAX_SERIES = 32 * 1024**2


@contextlib.contextmanager
def database(work: Path):
    """A Git function on a fresh database holding a copy of the work tree's object files only."""
    objects = work / '.git/objects'
    if (work / '.git').is_symlink() or not objects.is_dir() or objects.is_symlink():
        raise RuntimeError('export needs a regular local object database')
    with tempfile.TemporaryDirectory(prefix='sandbox-export-') as raw:
        clean = Path(raw) / 'git'
        env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': raw,
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_ATTR_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}

        def git(*args):
            return subprocess.check_output(['git', '--no-pager', '--git-dir=' + str(clean),
                                            '--work-tree=' + str(work),
                                            '-c', 'core.hooksPath=/dev/null', *args],
                                           env=env, cwd=raw, timeout=60)

        git('-c', 'init.templateDir=', '-c', 'init.defaultBranch=export', 'init')
        total = 0
        # No symlink, hardlink, alternate or guest-configured object backend.
        for source in objects.rglob('*'):
            rel = source.relative_to(objects)
            if source.is_symlink():
                raise RuntimeError('linked object path refused')
            if source.is_dir():
                continue
            if not source.is_file() or source.stat().st_nlink != 1:
                raise RuntimeError('non-independent object file refused')
            # Derived indexes are neither needed nor trusted in the fresh database.
            # Check links/type first, even for metadata that will be ignored.
            if (str(rel) in {'info/packs', 'info/commit-graph', 'pack/multi-pack-index', 'multi-pack-index'}
                    or re.fullmatch(r'info/commit-graphs/(?:commit-graph-chain|graph-[0-9a-f]{40,64}\.graph)', str(rel))
                    or re.fullmatch(r'pack/(?:pack|multi-pack-index)-[0-9a-f]{40,64}\.bitmap', str(rel))
                    # Cruft-pack timestamps (gc of unreachable objects); the pack stays readable.
                    or re.fullmatch(r'pack/pack-[0-9a-f]{40,64}\.mtimes', str(rel))):
                continue
            if not (re.fullmatch(r'[0-9a-f]{2}/[0-9a-f]{38,62}', str(rel))
                    or re.fullmatch(r'pack/pack-[0-9a-f]{40,64}\.(?:pack|idx|rev)', str(rel))):
                raise RuntimeError('unsupported object metadata; no export')
            total += source.stat().st_size
            if total > 256 * 1024**2:
                raise RuntimeError('object database exceeds 256 MiB')
            target = clean / 'objects' / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        yield git


DIFF = ('diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--binary')


def work_tree_diff(git, commit: str) -> bytes:
    """The work tree, untracked files included, against a commit."""
    git('read-tree', commit)
    git('add', '--intent-to-add', '--all')
    return git(*DIFF, commit, '--', '.')


def changes(work: Path, base: str) -> bytes:
    if not COMMIT.fullmatch(base):
        raise RuntimeError('invalid export base')
    with database(work) as git:
        return work_tree_diff(git, base)


def head(work: Path) -> str:
    """HEAD as the guest repository names it; everything else is read from the copied objects."""
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/nonexistent', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_NO_REPLACE_OBJECTS': '1'}
    value = subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
                                     'rev-parse', '--verify', 'HEAD^{commit}'],
                                    cwd=work, env=env, timeout=60).decode().strip()
    if not COMMIT.fullmatch(value):
        raise RuntimeError('unreadable HEAD')
    return value


def chain(git, tip: str, base: str) -> tuple[list[tuple[str, str]], str]:
    """(commit, first parent) pairs from the import to tip, oldest first, or a reason why there are none.

    Only first parents are followed: a merge counts as one commit against its first parent, so the
    commits of a merged branch are shown inside the merge's diff. The walk ends at a root whose tree is
    the import's; after a handoff that root is another instance's import commit, with the same tree.
    """
    base_tree = git('rev-parse', base + '^{tree}').decode().strip()
    lines = git('rev-list', '--first-parent', '--parents', f'--max-count={MAX_COMMITS + 2}', tip).decode().split('\n')
    pairs = []
    for line in filter(None, lines):
        commit, *parents = line.split()
        if not parents:
            if git('rev-parse', commit + '^{tree}').decode().strip() != base_tree:
                return [], 'the history does not start from the imported commit'
            return pairs[::-1], ''
        if len(pairs) == MAX_COMMITS:
            break
        pairs.append((commit, parents[0]))
    return [], f'more than {MAX_COMMITS} commits'


def message(git, commit: str) -> bytes:
    raw = git('cat-file', 'commit', commit)
    return raw.split(b'\n\n', 1)[1] if b'\n\n' in raw else b''


def series(work: Path, base: str) -> dict:
    """The work as the import, then each commit of HEAD's first-parent chain, then uncommitted changes."""
    if not COMMIT.fullmatch(base):
        raise RuntimeError('invalid export base')
    tip = head(work)
    with database(work) as git:
        total = work_tree_diff(git, base)
        uncommitted = work_tree_diff(git, tip)
        pairs, reason = chain(git, tip, base)
        commits, size = [], len(uncommitted)
        for commit, parent in pairs:
            patch = git(*DIFF, parent, commit)
            size += len(patch)
            if size > MAX_SERIES:
                commits, reason = [], 'the commits exceed 32 MiB of changes'
                break
            commits.append({'id': commit, 'message': encode(message(git, commit)), 'patch': encode(patch)})
    return {'head': tip, 'total': encode(total), 'uncommitted': encode(uncommitted), 'commits': commits,
            'squashed': reason}


def encode(data: bytes) -> str:
    return base64.b64encode(data).decode()


if __name__ == '__main__':
    if sys.argv[1] == 'series':
        print(json.dumps(series(Path(sys.argv[2]), sys.argv[3])))
    else:
        sys.stdout.buffer.write(changes(Path(sys.argv[1]), sys.argv[2]))
