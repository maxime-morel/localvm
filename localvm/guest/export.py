#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""VM-only diff in a disposable Git database, ignoring the guest's control config.

The guest remains untrusted: this improves reproducibility, not attestation.
Only object files are copied; no refs, replacement refs, config, hooks, index,
info/attributes, info/exclude, alternates or external object directories are used.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def changes(work: Path, base: str) -> bytes:
    if not re.fullmatch(r'[0-9a-f]{40,64}', base):
        raise RuntimeError('invalid export base')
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
        git('read-tree', base)
        git('add', '--intent-to-add', '--all')
        return git('diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--binary', base, '--', '.')


if __name__ == '__main__':
    sys.stdout.buffer.write(changes(Path(sys.argv[1]), sys.argv[2]))
