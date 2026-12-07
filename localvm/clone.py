# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Host side of sbx clone mode: the sandbox-<name> remote, fetches and the agent's commits.

Observed with sbx 0.55.0: `sbx create --clone` mounts the repository read-only
at /run/sandbox/source and clones it inside the VM at the same absolute path,
on the host's checked-out branch. It adds a `sandbox-<name>` remote to the host
repository whose upload-pack runs `sbx upload-pack` through the sandboxd socket,
and fetches into refs/remotes/sandbox-<name>/* and refs/sandboxes/<name>/*.
`sbx stop` removes the remote and the refs/remotes copies; the next start restores
the remote. `sbx rm` removes them too but keeps refs/sandboxes/<name>/*.

Everything fetched is untrusted: host Git runs with hooks, fsmonitor, automatic
maintenance, signature display, external diff and textconv off, and checks every
object it receives.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil

from localvm import vm
from localvm.snapshot import Refusal, clean_env, dirty, git, untracked_secrets

COMMIT = re.compile(r'[0-9a-f]{40,64}')
SAFE = ('-c', 'transfer.fsckObjects=true', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false',
        '-c', 'fetch.writeCommitGraph=false', '-c', 'log.showSignature=false')
# No rename detection: a rename header cannot be parsed back into one path without ambiguity.
DIFF = ('--no-ext-diff', '--no-textconv', '--no-color', '--no-renames')


def remote(name: str) -> str:
    return 'sandbox-' + name


def has_remote(repo: Path, name: str) -> bool:
    return remote(name) in git(repo, 'remote').decode().split('\n')


def start_point(repo: Path, revision: str, allow_dirty: bool) -> tuple[str, str]:
    """The commit and branch sbx will clone, after the checks that clone mode needs.

    sbx clones the checked-out branch, so the requested commit must be HEAD.
    The read-only mount exposes untracked and ignored files, so credential-like
    names are refused before any VM exists.
    """
    secrets = untracked_secrets(repo)
    if secrets:
        shown = '\n'.join('  ' + json.dumps(s, ensure_ascii=True) for s in secrets[:20])
        more = f'\n  … and {len(secrets) - 20} more' if len(secrets) > 20 else ''
        raise Refusal(f'clone mode would let the agent read {len(secrets)} untracked or ignored file(s) '
                      f'that look like credentials:\n{shown}{more}\n'
                      'move them out of the repository, or set "mode": "snapshot" in the configuration')
    if dirty(repo) and not allow_dirty:
        raise Refusal('the working tree is dirty; commit first, or pass --committed-only '
                      '(the agent can still read your local changes through the read-only mount)')
    commit = git(repo, 'rev-parse', '--verify', f'{revision}^{{commit}}').decode().strip()
    if commit != git(repo, 'rev-parse', '--verify', 'HEAD').decode().strip():
        raise Refusal('clone mode starts from the checked-out commit; check out the commit you want '
                      'on a branch, or use snapshot mode for another commit')
    # A submodule's commits would stay in the VM: only the parent repository is fetched back.
    for entry in filter(None, git(repo, 'ls-tree', '-r', '-z', commit).split(b'\0')):
        if entry.startswith(b'160000 '):
            path = json.dumps(entry.split(b'\t', 1)[1].decode('utf-8', 'backslashreplace'), ensure_ascii=True)
            raise Refusal(f'clone mode does not support submodules ({path}); '
                          'set "mode": "snapshot" in the configuration')
    try:
        branch = git(repo, 'symbolic-ref', '--quiet', '--short', 'HEAD').decode().strip()
    except Refusal:
        raise Refusal('HEAD is detached; clone mode needs a checked-out branch (git switch -c NAME)') from None
    return commit, branch


def check_start(repo: Path, state: dict) -> None:
    """Before create: the repository must still be at the prepared commit and branch."""
    commit, branch = start_point(repo, 'HEAD', state['committed_only'])
    if (commit, branch) != (state['base'], state['branch']):
        raise Refusal(f'the repository moved since prepare (prepared {state["branch"]} at '
                      f'{state["base"][:12]}); check it out again, or prepare a new name')


def check_remote(repo: Path, name: str) -> None:
    """Fetch only through the exact remote sbx writes: its upload-pack command runs on the host."""
    prefix = f'remote.{remote(name)}.'
    try:
        raw = git(repo, 'config', '--null', '--get-regexp', '^' + re.escape(prefix))
    except Refusal:
        raise Refusal(f'the {remote(name)} remote is missing; sbx restores it when the VM starts') from None
    entries = [item.split('\n', 1) for item in raw.decode().split('\0') if item]
    values: dict[str, list[str]] = {}
    for key, value in entries:
        values.setdefault(key[len(prefix):], []).append(value)
    sbx_path = shutil.which('sbx', path=clean_env()['PATH'])
    command = re.fullmatch(r"env -u DOCKER_SANDBOXES_APP_NAME DOCKER_SANDBOXES_API='(/[^']+)' '(/[^']+)' "
                           r"upload-pack '" + re.escape(name) + "'", ''.join(values.get('uploadpack', [])))
    if (set(values) != {'url', 'fetch', 'uploadpack'} or len(values['uploadpack']) != 1
            or values['url'] != [f'/sandbox/{name}']
            or sorted(values['fetch']) != sorted([f'+refs/heads/*:refs/remotes/{remote(name)}/*',
                                                  f'+refs/heads/*:refs/sandboxes/{name}/*'])
            or not command or not sbx_path or Path(command[2]).resolve() != Path(sbx_path).resolve()
            or not Path(command[1]).is_socket() or Path(command[1]).stat().st_uid != os.getuid()):
        raise Refusal(f'the {remote(name)} remote differs from what sbx writes; '
                      'inspect it with git config --get-regexp remote.sandbox and do not fetch it')
    if git(repo, 'ls-remote', '--get-url', remote(name)).decode().strip() != f'/sandbox/{name}':
        raise Refusal(f'a url.*.insteadOf rule rewrites the {remote(name)} remote; remove it')


def fetch(repo: Path, name: str) -> None:
    check_remote(repo, name)
    try:
        git(repo, *SAFE, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules',
            remote(name), timeout=300)
    except Refusal:
        raise Refusal(f'git fetch {remote(name)} failed; if sbx lost its Docker sign-in (401) a retry may '
                      'work, otherwise check sbx ls') from None


def branches(repo: Path, name: str) -> dict[str, str]:
    """Fetched sandbox branches; they survive sbx rm."""
    prefix = f'refs/sandboxes/{name}/'
    raw = git(repo, 'for-each-ref', '--format=%(refname)%00%(objectname)', prefix).decode()
    result = {}
    # Not splitlines(): ref names may contain U+2028 or U+0085, never a newline.
    for line in filter(None, raw.split('\n')):
        ref, commit = line.split('\0')
        result[ref[len(prefix):]] = commit
    return result


def exclusions(state: dict) -> list[str]:
    return ['^' + c for c in sorted({state['base'], *state['initial'].values()})]


def new_work(repo: Path, state: dict) -> dict[str, str]:
    """Branches with commits that were neither the base nor any branch the VM was cloned with."""
    return {branch: commit for branch, commit in branches(repo, state['name']).items()
            if int(git(repo, 'rev-list', '--count', commit, *exclusions(state)))}


def log(repo: Path, state: dict, commit: str) -> bytes:
    return git(repo, *SAFE, 'log', '--no-decorate', '--no-color', '--format=  %h %an <%ae>%n      %s',
               commit, *exclusions(state))


def verify_start(repo: Path, state: dict) -> dict[str, str]:
    """After create: the VM's clone starts at the prepared commit. Returns the cloned branches."""
    fetch(repo, state['name'])
    cloned = branches(repo, state['name'])
    if cloned.get(state['branch']) != state['base']:
        raise Refusal('the VM clone does not start at the prepared commit; VM preserved, '
                      'destroy it by hand (docs/troubleshooting.md: "Recovering an interrupted creation")')
    return cloned


def vm_head(state: dict) -> str:
    head = vm.guest(state, 'git', '-C', state['workdir'], 'rev-parse', 'HEAD').decode().strip()
    if not COMMIT.fullmatch(head):
        raise Refusal('unreadable VM HEAD')
    return head


def vm_clean(state: dict) -> bool:
    return vm.guest(state, 'git', '-C', state['workdir'], 'status', '--porcelain') == b''
