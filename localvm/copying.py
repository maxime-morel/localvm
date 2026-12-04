# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Explicit data transfers between the host and a VM, with bounded untrusted downloads."""
from __future__ import annotations

import os
import json
from pathlib import Path
import re
import tarfile
import tempfile

from localvm import project, vm as dev
from localvm.guest import copy_files as files
from localvm.snapshot import Refusal, SECRET, secret_name, git


def endpoint(raw):
    project.text(raw)
    prefix, sep, path = raw.partition(':')
    if sep and '/' not in prefix:
        if not path:
            raise Refusal('copy needs a path after the instance prefix')
        return prefix, path
    return '', raw


def selector(source, target):
    left, right = endpoint(source), endpoint(target)
    if bool(left[0]) == bool(right[0]):
        raise Refusal('copy needs one host path and one vm:PATH or NAME:PATH; VM-to-VM copy is unsupported')
    name = left[0] or right[0]
    return '' if name == 'vm' else name


def check_upload(name, data):
    if secret_name(name):
        raise files.CopyError('credential-like file name refused')
    tail = b''
    while block := data.read(1024 * 1024):
        if SECRET.search(tail + block):
            raise files.CopyError(f'potential secret in {name}; value withheld')
        tail = block[-4096:]


def export_guard(config, target, directory=False):
    project.no_links(target)
    if secret_name(str(target)):
        raise Refusal('copy cannot write credential paths')
    # Data may return into an ignored directory, but never into tracked source or Git metadata.
    if any(p.name == '.git' for p in (target, *target.parents)):
        raise Refusal('copy cannot write Git metadata')
    parent = target.parent
    while not parent.exists():
        parent = parent.parent
    try:
        repo = project.repo_root(parent)
    except Refusal:
        return
    relative = str(target.relative_to(repo))
    literal = {'GIT_LITERAL_PATHSPECS': '1'}
    if git(repo, 'ls-files', '-z', '--', relative, env=literal):
        raise Refusal('copy cannot write tracked source; use review and apply')
    try:
        # check-ignore accepts literal pathnames, not pathspecs (and rejects pathspec env flags).
        # A directory not created yet only matches dir-only patterns (out/) with its trailing slash.
        git(repo, 'check-ignore', '--no-index', '-q', '--', relative + ('/' if directory else ''))
    except Refusal:
        raise Refusal('export into a Git repository requires an ignored destination; '
                      'use a new path outside the repository, or an ignored data directory') from None


def root_is_directory(archive):
    with tarfile.open(archive, 'r:') as source:
        first = source.next()
        return bool(first and first.isdir())


def guest_operation(state, script, action, archive, path):
    result = json.loads(dev.guest(state, 'python3', script, action, state['workdir'], archive, path, timeout=1800))
    if result == {'ok': True}:
        return
    if result == {'ok': False, 'error': 'exists'}:
        raise Refusal('destination already exists in the VM; copy never overwrites or merges; choose a new path')
    raise Refusal('copy refused inside the VM; check the paths, permissions, links and copy limits with localvm shell')


def transfer(config, directory, state, source, target):
    selector(source, target)
    left, right = endpoint(source), endpoint(target)
    remote = ''
    try:
        with tempfile.TemporaryDirectory(prefix='copy-', dir=directory) as tmp:
            archive = Path(tmp) / 'payload.tar'
            # Validate local input before creating temporary files in the VM.
            if right[0]:
                local = Path(os.path.abspath(left[1]))
                project.no_links(local)
                if secret_name(str(local)) or any(p.name == '.git' for p in (local, *local.parents)):
                    raise Refusal('copy refuses credential and Git metadata paths')
                files.pack(local, archive, check_upload)
            remote = dev.guest(state, 'mktemp', '-d', '/tmp/localvm-copy-XXXXXXXXXX').decode().strip()
            if not re.fullmatch(r'/tmp/localvm-copy-[a-zA-Z0-9]{10}', remote):
                remote = ''
                raise Refusal('unrecognized guest copy staging path')
            # Never call it copy.py: tarfile imports the standard-library copy module when packing.
            script, payload = remote + '/localvm_copy_files.py', remote + '/payload.tar'
            dev.sbx('cp', str(dev.GUEST / 'copy_files.py'), state['name'] + ':' + script)
            if right[0]:
                dev.sbx('cp', str(archive), state['name'] + ':' + payload, timeout=1800)
                guest_operation(state, script, 'unpack', payload, right[1])
            else:
                guest_operation(state, script, 'pack', payload, left[1])
                # Stream the untrusted bytes with a hard limit instead of letting sbx cp fill the host disk.
                with archive.open('xb') as out:
                    dev.sbx('exec', state['name'], 'cat', payload, stdout_file=out,
                            output_limit=files.MAX_ARCHIVE, timeout=1800)
                directory = root_is_directory(archive)
                files.unpack(archive, right[1], lambda path: export_guard(config, path, directory))
        print(dev.terminal_text(f'copied {source} -> {target}'))
    except (files.CopyError, OSError, tarfile.TarError, ValueError) as exc:
        raise Refusal(dev.terminal_text(str(exc))) from None
    finally:
        if remote:
            try:
                dev.guest(state, 'rm', '-rf', '--', remote)
            except Refusal:
                print(f'note: copy staging remains in {state["name"]}:{remote}')
