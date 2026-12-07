# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Per-session instructions and VM adapter helpers, outside the reviewed workspace."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import re
import tempfile

from localvm import project, vm
from localvm.snapshot import Refusal


def instructions(state, runner='', commands=(), address=''):
    lines = [
        'You are working inside a localvm Docker Sandboxes VM.',
        f'Project workspace: {state["workdir"]}. All edits and Docker operations stay inside this VM.',
        'Read the project AGENTS.md and relevant skills, preserving its scope, test and authorization rules.',
        'Adapt host-specific paths and Git workflow to the VM context below.',
        'The localvm CLI runs on the operator host, not inside this VM. Do not install or nest it here.',
        'The operator brings your work back with localvm review, localvm apply and a separate host merge.',
        'Do not attempt to merge into the host repository, access its Docker daemon or change its configuration.',
    ]
    if state['mode'] == 'snapshot':
        lines += [
            'Snapshot mode: only one source commit was imported, not the host branches or Git history.',
            'A main branch is not guaranteed to exist. Do not run main..HEAD or require merging into main here.',
            f'The VM base is {state["base"]}; compare your work against that commit.',
            'Work on the current sandbox branch or create a task branch from it, not from a missing main.',
            'Both committed and uncommitted workspace edits are included in snapshot review.',
            'A guest commit does not apply anything on the host, but the operator usually keeps your commits:',
            'each one becomes a host commit with your message, so commit coherent steps with clear messages.',
        ]
        paths = ', '.join(s['path'] for s in state.get('submodules', []))
        if paths:
            lines += [
                f'Git submodules imported as plain folders of this repository, without a .git of their own: {paths}.',
                'Edit and commit their files here like any other: apply on the host turns that part of each commit',
                'into a commit of the submodule\'s own repository. Do not run git submodule commands or create a',
                'repository there.',
            ]
    else:
        lines += [
            'Clone mode: commit completed work on a local VM branch; only commits are returned by review.',
            'Each commit is re-created on the host with your message, so write clear commit messages.',
            'The read-only source mount is an input; work in the private clone workspace.',
        ]
    received = [r for r in state.get('handoffs', []) if r.get('carried')]
    if received:
        last = received[-1]
        lines.append(f'This workspace continues work handed over from {last["from"]} ({last["from_agent"]}); '
                     f'see git log handoff/{last["from"]}.'
                     + (f' Your previous state is in {last["saved_ref"]}.' if last.get('saved_ref') else ''))
        if state['mode'] == 'clone' and last.get('uncommitted_files'):
            lines.append('Its uncommitted files were carried over uncommitted: commit them once checked, '
                         'or the operator never reviews them.')
    if runner:
        lines += [
            'Use these configured development commands inside the VM, from the project workspace:',
            *[f'  {action}: python3 {runner} {action}' for action in commands],
            'They use this VM\'s private Docker engine and the adapter environment, without loading a host .env.',
            'For project test scripts invoked directly, preserve the configured adapter environment.',
            'Compose-backed scripts may require the prefix env UID="$(id -u)" GID="$(id -g)".',
            'Source edits or Git commits alone do not update a running image.',
        ]
        if 'serve' in commands:
            lines += ['After a UI/runtime change, check for running jobs, then rebuild/restart with the serve command',
                      'and verify the changed response. If a job is active, defer restart and tell the operator.']
        if 'health' in commands:
            lines.append('Use the configured health command to check the app inside the VM.')
        lines += [f'Operator address: {address} (host loopback, not reachable from this VM).',
                  'Report the rebuild and checks performed.']
    else:
        lines.append('No project adapter is configured; inspect the project docs for development commands inside the VM.')
    return '\n'.join(lines)


def arguments(agent, text):
    if agent == 'codex':
        # JSON string escaping is valid TOML basic-string escaping, passed as a literal argv value.
        return ['-c', 'developer_instructions=' + json.dumps(text, ensure_ascii=False)]
    return ['--append-system-prompt', text]


# One word each: no CLI lists its models reliably, so the agent itself refuses an unknown value.
MODEL = re.compile(r'[A-Za-z0-9._:-]{1,64}')
EFFORT = re.compile(r'[a-z]{1,16}')


def launch(agent, context, extra, *, resume=False, model='', effort='', message=None):
    """The arguments after the kit's own command, which already holds the bypass flag.

    Codex resumes through its `resume --last` subcommand, which takes the other options after it.
    """
    if model and not MODEL.fullmatch(model):
        raise Refusal('the model must be one word of letters, digits, ".", "_", ":" or "-"')
    if effort and not EFFORT.fullmatch(effort):
        raise Refusal('the effort must be one lowercase word, such as high')
    if agent == 'codex':
        options = [*(['-m', model] if model else []),
                   *(['-c', f'model_reasoning_effort="{effort}"'] if effort else [])]
        start = ['resume', '--last'] if resume else []
    else:
        options = [*(['--model', model] if model else []), *(['--effort', effort] if effort else [])]
        start = ['--continue'] if resume else []
    return [*start, *context, *extra, *options, *([] if message is None else ['--', message])]


@contextlib.contextmanager
def session(directory, state, adapter, address):
    remote = ''
    try:
        runner = ''
        if adapter:
            with tempfile.TemporaryDirectory(prefix='agent-', dir=directory) as raw:
                data = Path(raw) / 'session.json'
                data.write_text(json.dumps({'workdir': state['workdir'], 'host_engine': state.get('host_engine', ''),
                                            'adapter': adapter}))
                # sbx cp retains numeric ownership; the VM's agent UID can differ from the host UID.
                # The containing host directory stays private, and the guest directory is private too.
                data.chmod(0o644)
                remote = vm.guest(state, 'mktemp', '-d', '/tmp/localvm-session-XXXXXXXXXX').decode().strip()
                if not re.fullmatch(r'/tmp/localvm-session-[a-zA-Z0-9]{10}', remote):
                    remote = ''
                    raise Refusal('unrecognized guest session staging path')
                for source, target in ((vm.GUEST / 'guest_common.py', 'sandbox_guest_common.py'),
                                       (vm.GUEST / 'commands.py', 'sandbox_commands.py'),
                                       (vm.GUEST / 'dev.py', 'dev.py'), (data, 'session.json')):
                    vm.sbx('cp', str(source), state['name'] + ':' + remote + '/' + target)
                runner = remote + '/dev.py'
        commands = [action for action in project.ACTIONS if action in (adapter or {})]
        yield arguments(state['agent'], instructions(state, runner, commands, address))
    finally:
        if remote:
            try:
                vm.guest(state, 'rm', '-rf', '--', remote)
            except Refusal:
                print(f'note: session helper remains in {state["name"]}:{remote}')
