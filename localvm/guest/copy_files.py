#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Bounded data archives, also imported by the host. Never use tar.extract()."""
from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import tarfile
import tempfile

MAX_BYTES = 1024**3
MAX_ENTRIES = 50000
MAX_ARCHIVE = MAX_BYTES + 64 * 1024**2
FORBIDDEN = {'.git', '.ssh', '.aws', '.codex', '.claude', 'credentials', 'id_rsa', 'id_ed25519'}


class CopyError(RuntimeError):
    pass


def safe_name(raw):
    path = PurePosixPath(raw)
    if (not raw or path.is_absolute() or any(p in ('', '.', '..') for p in raw.split('/'))
            or any(ord(c) < 32 or ord(c) == 127 for c in raw)
            or any(p.lower() in FORBIDDEN or p.lower().startswith('.env') for p in path.parts)
            or path.suffix.lower() in ('.pem', '.key', '.p12', '.pfx')):
        raise CopyError('unsafe or credential-like copy path')
    return path


def no_links(path):
    for p in (path, *path.parents):
        if p.is_symlink():
            raise CopyError('symlinks are not copied or followed')


def pack(source, archive, check=None):
    source = Path(source).absolute()
    no_links(source)
    safe_name(source.name)
    count = total = 0
    with tarfile.open(archive, 'x', format=tarfile.PAX_FORMAT) as out:
        def add(path, name):
            nonlocal count, total
            safe_name(name)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            facts = os.fstat(fd)
            if stat.S_ISDIR(facts.st_mode):
                os.close(fd)
                count += 1
                if count > MAX_ENTRIES:
                    raise CopyError('copy exceeds 50000 entries')
                info = tarfile.TarInfo(name)
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                out.addfile(info)
                for child in sorted(path.iterdir()):
                    add(child, name + '/' + child.name)
                return
            with os.fdopen(fd, 'rb') as data:
                count += 1
                if count > MAX_ENTRIES:
                    raise CopyError('copy exceeds 50000 entries')
                info = tarfile.TarInfo(name)
                if stat.S_ISREG(facts.st_mode) and facts.st_nlink == 1:
                    total += facts.st_size
                    if total > MAX_BYTES:
                        raise CopyError('copy exceeds 1 GiB; copy less data at a time')
                    if check:
                        check(name, data)
                        data.seek(0)
                    info.size, info.mode = facts.st_size, 0o644
                    out.addfile(info, data)
                else:
                    raise CopyError('only independent regular files and directories may be copied')
        add(source, source.name)
    if Path(archive).stat().st_size > MAX_ARCHIVE:
        raise CopyError('copy archive exceeds its size limit')


def archive_root(archive):
    no_links(Path(archive))
    if not Path(archive).is_file() or Path(archive).stat().st_size > MAX_ARCHIVE:
        raise CopyError('copy archive is absent, special or too large')
    root = None
    seen = set()
    total = 0
    with tarfile.open(archive, 'r:') as source:
        for member in source:
            path = safe_name(member.name.rstrip('/') if member.isdir() else member.name)
            if (not (member.isfile() or member.isdir()) or member.issparse()
                    or member.name in seen or member.size < 0 or (member.isdir() and member.size)):
                raise CopyError('archive contains a link, special file or duplicate path')
            seen.add(member.name)
            total += member.size
            if len(seen) > MAX_ENTRIES or total > MAX_BYTES:
                raise CopyError('copy exceeds 1 GiB or 50000 entries')
            if root is None:
                root = path.parts[0]
                if len(path.parts) != 1:
                    raise CopyError('archive must start with its root entry')
            if path.parts[0] != root:
                raise CopyError('archive must contain one root')
    if root is None:
        raise CopyError('empty copy archive')
    return root


def destination(raw, root):
    path = Path(raw).absolute()
    no_links(path)
    # A trailing slash explicitly requests a directory, even when it is absent.
    return path / root if raw.endswith('/') or path.is_dir() else path


def rename_new(source, target):
    """Linux atomic no-replace installation: even an empty directory is never overwritten."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, 'renameat2', None)
    if rename is None:
        raise CopyError('atomic no-replace rename unavailable')
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise CopyError('destination already exists; copy never overwrites or merges')
        raise OSError(error, os.strerror(error))


def unpack(archive, raw, guard=None):
    root = archive_root(archive)  # Validate the entire archive before any output is created.
    target = destination(raw, root)
    no_links(target)
    safe_name(target.name)
    if target.exists():
        raise CopyError('destination already exists; copy never overwrites or merges')
    if guard:
        guard(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    no_links(target.parent)
    with tempfile.TemporaryDirectory(prefix='.localvm-copy-', dir=target.parent) as tmp:
        stage = Path(tmp)
        with tarfile.open(archive, 'r:') as source:
            for member in source:
                path = stage / member.name
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True, mode=0o755)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                    with path.open('xb') as out, source.extractfile(member) as data:
                        while block := data.read(1024 * 1024):
                            out.write(block)
                    path.chmod(0o644)
        rename_new(stage / root, target)
    return target


def guest_path(raw, work):
    path = Path(raw)
    if '..' in path.parts:
        raise CopyError('parent traversal is not a copy path')
    path = path if path.is_absolute() else Path(work) / path
    if not path.is_relative_to(work) or path == Path(work):
        raise CopyError('guest copy paths must be inside the project workspace')
    safe_name(str(path.relative_to(work)))
    no_links(path)
    return str(path) + ('/' if raw.endswith('/') else '')


if __name__ == '__main__':
    try:
        operation, work, archive, raw = sys.argv[1:]
        path = guest_path(raw, work)
        if operation == 'pack':
            pack(path, archive)
        elif operation == 'unpack':
            unpack(archive, path)
        else:
            raise CopyError('unknown copy operation')
        print(json.dumps({'ok': True}))
    except (CopyError, OSError, ValueError, tarfile.TarError) as exc:
        # Only a fixed error code crosses back: guest paths or exception text are untrusted.
        error = 'exists' if isinstance(exc, CopyError) and str(exc).startswith('destination already exists') else 'invalid'
        print(json.dumps({'ok': False, 'error': error}))
