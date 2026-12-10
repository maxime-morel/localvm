#!/usr/bin/env python3
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Private data and guard operations behind bin/localvm; the lifecycle order lives in Bash.

Called as: host.py CONFIG INSTANCE OPERATION [ARGS...], where an empty CONFIG
means the configuration of the current repository and INSTANCE is '-' for
project-wide operations.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import uuid

# bin/localvm runs this file with python3 -I: only this checkout is importable,
# never the current directory or the project repository.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localvm import agent_context, clone, copying, handoff, project, prompt, review, vm as dev  # noqa: E402
from localvm.snapshot import Refusal, archive, operator_identity  # noqa: E402

PREPARE_OPTIONS = '--commit, --port or --committed-only'


def emit(*values):
    for value in values:
        sys.stdout.buffer.write(str(value).encode() + b'\0')


def idle(directory, state):
    info = dev.owned(directory, state)
    if info.get('sessions') != 0:
        raise Refusal('an agent or exec session is open in this VM; close it first')
    return info


def quiet(config, directory, state):
    info = idle(directory, state)
    if state.get('phase') != 'ready':
        raise Refusal(f'the instance is {state.get("phase")}, not ready; '
                      f'run localvm create {project.short(config, state["name"])}')
    return info


def init_guard():
    dev.requirements()
    if dev.names():
        raise Refusal('init-policy requires NO existing sbx instances; settings left intact')


def expected_create(state):
    argv = ['create', '--name', state['name'], *(['--clone'] if state['mode'] == 'clone' else []),
            '--skills=off', '--static-mcp=none',
            *(arg for resource in sorted(dev.BLOCKED_KIT[state['agent']]) for arg in ('--deny-network', resource)),
            '--cpus', str(state['resources']['cpus']), '--memory', state['resources']['memory'],
            '--publish', f"127.0.0.1:{state['port']}:{state['guest_port']}", state['kit']]
    return argv + ([state['repo']] if state['mode'] == 'clone' else [])


def transport_arguments(state, args):
    """Bind even private transport calls to this exact instance and fixed options."""
    instance = state['name']
    if (args not in (['run', '-d', '--name', instance], ['stop', instance], ['rm', '--force', instance])
            and args != expected_create(state)):
        raise Refusal('transport arguments differ from this project instance/envelope')


def left_nothing(state):
    """After sbx create exited with an error: no VM of that name and, in clone mode, no remote."""
    try:
        if state['name'] in dev.names():
            return False
        return state['mode'] != 'clone' or not clone.has_remote(Path(state['repo']), state['name'])
    except (Refusal, OSError, ValueError):
        return False


def release_failed_create(config, directory, state):
    """Return to 'prepared' only when sbx itself failed and left nothing behind.

    A timeout, an interruption, or any trace of the VM keeps 'creating', which
    refuses every retry until the operator has checked sbx by hand.
    """
    if not left_nothing(state):
        print('sbx create failed and may have left a VM or a remote behind; the instance stays in '
              'creating (docs/troubleshooting.md: "Recovering an interrupted creation")', file=sys.stderr)
        return
    state['phase'] = 'prepared'
    dev.save(directory, state)
    short = project.short(config, state['name'])
    print(f'sbx create failed and left no VM; {short} is prepared again; retry with localvm create {short}',
          file=sys.stderr)


def reserved_ports(own_directory):
    """Ports of every live instance of every project: a stopped VM does not bind its port,
    so the loopback check alone would hand it to another project."""
    home = project.state_home()
    roots = sorted(p for p in home.iterdir() if p.is_dir()) if home.is_dir() else []
    return {saved.get('port') for root in roots for directory, saved in project.saved_states(root)
            if directory != own_directory and saved.get('phase') != 'removed'}


@contextlib.contextmanager
def port_lock():
    """One choice of port at a time, across projects; the per-instance lock does not cover that."""
    home = project.state_home()
    project.no_links(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home / '.ports.lock'
    project.no_links(path)
    with path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def choose_port(config, directory, requested):
    """The requested port, or the first free one of the range that no other state reserves."""
    reserved = reserved_ports(directory)
    if requested:
        port = int(requested)
        project.check_port(config, port)
        if port in reserved:
            raise Refusal(f'port {port} is reserved by another instance; omit --port to pick a free one')
        dev.port_check(port)
        return port
    for port in range(config['ports']['min'], config['ports']['max'] + 1):
        if port in reserved:
            continue
        try:
            dev.port_check(port)
        except Refusal:
            continue
        return port
    raise Refusal('no free port in ports.min..max; widen the range or destroy instances')


def active(root) -> list[str]:
    return [state.get('name') for _, state in project.saved_states(root) if state.get('phase') != 'removed']


def next_name(config, root) -> str:
    """The next t<N> after every t<N> ever used here, removed ones included: names are never reused."""
    pattern = re.compile(re.escape(config['namespace']) + r'-t([0-9]{1,6})')
    used = [int(m[1]) for d in (root.iterdir() if root.is_dir() else ()) if (m := pattern.fullmatch(d.name))]
    return f'{config["namespace"]}-t{max(used, default=0) + 1}'


def adapter_check(config, action):
    """engine needs an adapter; every other development action needs its own command."""
    if not config.get('adapter'):
        raise Refusal(f'no adapter in {config["config"]}; see docs/configuration.md')
    if action != 'engine' and action not in config['adapter']:
        raise Refusal(f'no adapter.{action} in {config["config"]}')


def resolve(config, root, action, value, agent, prepare_given):
    """The full instance name a command acts on, its short form, and whether it has no state yet."""
    if action in ('engine', *project.ACTIONS):
        adapter_check(config, action)
    names = active(root)
    if value:
        instance = project.expand(config, value)
    elif action == 'prepare' or (action == 'agent' and agent and not names):
        instance = next_name(config, root)
    elif len(names) == 1:
        instance = project.name(config, names[0])
    elif not names:
        raise Refusal('no active instance; start one with: localvm agent codex (or claude)')
    else:
        raise Refusal('several active instances: ' + ', '.join(project.short(config, n) for n in names)
                      + f'; name one, as in: localvm {action} {project.short(config, names[0])}')
    short = project.short(config, instance)
    directory = root / instance
    # Bash opens this lock file next; it must not be a planted link.
    project.no_links(root / ('.' + instance + '.lock'))
    project.no_links(directory)
    state_file = directory / 'state.json'
    project.no_links(state_file)
    exists = state_file.exists()
    if exists and json.loads(state_file.read_text()).get('phase') == 'removed':
        raise Refusal(f'{short} was destroyed, and names are never reused; '
                      'start a new one with: localvm agent codex (or claude)')
    if action == 'agent' and exists and prepare_given:
        raise Refusal(f'{short} already exists; run localvm agent {short} without {PREPARE_OPTIONS}, '
                      'or name a new instance')
    if action == 'agent' and exists and agent:
        _, state = project.read_state(config, instance)
        if agent != state['agent']:
            raise Refusal(f'{short} uses {state["agent"]}; its agent is fixed at creation; '
                          f'run localvm agent {short}, or create another instance with: '
                          f'localvm agent {project.short(config, next_name(config, root))} {agent}')
    if action == 'agent' and not exists and not agent:
        raise Refusal(f'{short} has no state yet; prepare it with: localvm agent {short} codex (or claude)')
    return instance, short, 'new' if not exists else 'existing'


def resolve_handoff(config, root, value, agent, source_value, port_given, committed_only=False):
    """The target and the source of a handoff, checked before any lock or side effect."""
    source = project.expand(config, source_value)
    source_short = project.short(config, source)
    if value:
        target = project.expand(config, value)
    elif agent:
        target = next_name(config, root)
    else:
        raise Refusal(f'name the new agent or the target: localvm handoff codex --from {source_short}, '
                      f'or localvm handoff t1 --from {source_short}')
    short = project.short(config, target)
    if committed_only and config['mode'] != 'clone':
        raise Refusal('--committed-only is for clone mode; a snapshot handoff reuses the import of '
                      f'{source_short}')
    if target == source:
        raise Refusal(f'{short} cannot hand over to itself; name another target')
    for name in (source, target):
        # Bash opens both lock files next; they must not be planted links.
        project.no_links(root / ('.' + name + '.lock'))
        project.no_links(root / name / 'state.json')
    _, state = project.read_state(config, source)
    if state['phase'] == 'removed':
        raise Refusal(f'{source_short} was destroyed; there is nothing to hand over')
    if state['phase'] != 'ready':
        raise Refusal(f'{source_short} is {state["phase"]}, not ready; run localvm create {source_short}')
    if not (root / target / 'state.json').exists():
        if not agent:
            raise Refusal(f'{short} has no state yet; name its agent: '
                          f'localvm handoff {short} codex --from {source_short} (or claude)')
        if state['mode'] != config['mode']:
            raise Refusal(f'{source_short} is in {state["mode"]} mode and new instances in {config["mode"]} '
                          'mode; a handoff stays within one mode')
        return target, short, 'new', source, source_short
    if json.loads((root / target / 'state.json').read_text()).get('phase') == 'removed':
        raise Refusal(f'{short} was destroyed, and names are never reused; '
                      f'hand over to a new instance with: localvm handoff {agent or "codex"} --from {source_short}')
    _, existing = project.read_state(config, target)
    if existing['mode'] != state['mode']:
        raise Refusal(f'{source_short} is in {state["mode"]} mode and {short} in {existing["mode"]} mode; '
                      'a handoff stays within one mode')
    if agent and agent != existing['agent']:
        raise Refusal(f'{short} uses {existing["agent"]}; its agent is fixed at creation; run localvm handoff '
                      f'{short} --from {source_short}, or hand over to a new instance with: localvm handoff '
                      f'{project.short(config, next_name(config, root))} {agent} --from {source_short}')
    if port_given:
        raise Refusal(f'--port is only for a new target; {short} keeps its port')
    if committed_only:
        raise Refusal(f'--committed-only is only for a new target; {short} keeps its clone')
    if existing['phase'] != 'ready':
        raise Refusal(f'{short} is {existing["phase"]}, not ready; run localvm create {short}')
    return target, short, 'existing', source, source_short


def prepare(config, directory, instance, agent, revision, port, committed_only):
    if agent not in config['agents']:
        raise Refusal(f'agent {agent} is not in "agents" of {config["config"]}')
    if directory.exists():
        raise Refusal('this name already has a state, even if removed; choose a new name')
    with port_lock():
        port = choose_port(config, directory, port)
        prepare_state(config, directory, instance, agent, revision, port, committed_only)


def initial_state(config, instance, agent, port) -> dict:
    state = {'schema': 1, 'name': instance, 'mode': config['mode'], 'agent': agent, 'kit': config['agents'][agent],
             'port': port, 'guest_port': config['ports']['guest'], 'repo': config['repo'],
             'resources': config['resources'], 'network': config['network'], 'phase': 'prepared',
             'owner': str(uuid.uuid4())}
    return state


def prepare_state(config, directory, instance, agent, revision, port, committed_only):
    repo = Path(config['repo'])
    directory.mkdir(mode=0o700)
    try:
        state = initial_state(config, instance, agent, port)
        if config['mode'] == 'snapshot':
            manifest = archive(repo, revision, directory / 'source.tar', allow_dirty=committed_only)
            state.update(workdir=dev.SNAPSHOT_WORK, **manifest)
            subs = ''.join(f", submodule {s['path']} at {s['commit'][:12]}" for s in manifest['submodules'])
            detail = (f"{manifest['source_commit'][:12]} ({len(manifest['files'])} files, "
                      f"{len(manifest['excluded'])} excluded{subs}); uncommitted files never imported")
        else:
            base, branch = clone.start_point(repo, revision, committed_only)
            state.update(workdir=config['repo'], base=base, source_commit=base, branch=branch,
                         committed_only=committed_only)
            detail = f'{branch} at {base[:12]}; the agent will also read untracked and ignored files'
        dev.save(directory, state)
    except BaseException:
        shutil.rmtree(directory)  # Only this newly-created private directory.
        raise
    print(f'prepared {project.short(config, instance)} ({config["mode"]}, port {port}): {detail}')


def new_target(config, directory, instance, agent, port, source_dir, source, committed_only):
    """The state of a new handoff target: the source's import (snapshot), or a clone of the checked-out
    branch, with the checks of prepare (clone)."""
    if config['mode'] == 'clone':
        with port_lock():
            prepare_state(config, directory, instance, agent, 'HEAD', choose_port(config, directory, port),
                          committed_only)
        return project.read_state(config, instance)[1]
    archive_file = source_dir / 'source.tar'
    project.no_links(archive_file)
    data = archive_file.read_bytes()
    if hashlib.sha256(data).hexdigest() != source['sha256']:
        raise Refusal(f'{archive_file} changed on disk; no handoff')
    with port_lock():
        port = choose_port(config, directory, port)
        directory.mkdir(mode=0o700)
        try:
            handoff.write_private(directory / 'source.tar', data)
            state = initial_state(config, instance, agent, port)
            state.update(workdir=dev.SNAPSHOT_WORK, **{k: source[k] for k in (
                'source_commit', 'files', 'excluded', 'submodules', 'uncommitted_omitted', 'sha256')})
            dev.save(directory, state)
        except BaseException:
            shutil.rmtree(directory)
            raise
    return state


def handoff_read(config, root, instance, source_name, agent, port, committed_only, choice, send, model, effort):
    """Prepare a new target, or check an existing one; then read the source's work and run the note flow.
    A new target is removed again if anything fails before its VM exists."""
    directory = root / instance
    source_dir, source = project.read_state(config, source_name)
    if source['phase'] != 'ready':
        raise Refusal(f'{project.short(config, source_name)} is {source["phase"]}, not ready')
    new = not (directory / 'state.json').exists()
    if new:
        if agent not in config['agents']:
            raise Refusal(f'agent {agent} is not in "agents" of {config["config"]}')
        if directory.exists():
            raise Refusal('this name already has a state, even if removed; choose a new name')
        state = new_target(config, directory, instance, agent, port, source_dir, source, committed_only)
    else:
        directory, state = project.read_state(config, instance)
        if dev.owned(directory, state).get('sessions'):
            raise Refusal(f'{project.short(config, instance)} has an open session; quit it first '
                          '(its conversation is resumed afterwards)')
        quiet(config, directory, state)
        # Clone mode: both clones come from this project's repository, so they share its history.
        if state['mode'] == 'snapshot' and state.get('sha256') != source['sha256']:
            raise Refusal(f'{project.short(config, instance)} and {project.short(config, source_name)} do not come '
                          'from the same import; handoff needs a common origin')
        dev.envelope(directory, state)
    try:
        record = handoff.read(config, directory, state, source_dir, source, new)
        handoff.note(config, directory, state, source, record, choice, send, model, effort)
    except BaseException:
        if new:
            shutil.rmtree(directory)  # Only this new private folder: its VM does not exist yet.
        raise


def seed(directory, state):
    """Give the new VM its starting point: the archive (snapshot) or a verified clone (clone)."""
    if state['phase'] != 'created':
        raise Refusal('only an incomplete initial bootstrap may be seeded')
    if state['mode'] == 'clone':
        state['initial'] = clone.verify_start(Path(state['repo']), state)
        dev.save(directory, state)
        return
    source = directory / 'source.tar'
    project.no_links(source)
    if hashlib.sha256(source.read_bytes()).hexdigest() != state['sha256']:
        raise Refusal('prepared archive changed; no transfer')
    instance = state['name']
    dev.sbx('cp', str(source), instance + ':/tmp/sandbox-source.tar')
    dev.sbx('cp', str(dev.GUEST / 'bootstrap.py'), instance + ':/tmp/sandbox-bootstrap.py')
    state['base'] = dev.guest(state, 'python3', '/tmp/sandbox-bootstrap.py', dev.SNAPSHOT_WORK,
                              '/tmp/sandbox-source.tar', state['sha256']).decode().splitlines()[-1]
    dev.save(directory, state)


def engine_line(raw: bytes) -> str:
    """One human line from the guest's engine check; its fields come from the VM and are escaped."""
    facts = json.loads(raw)
    if not isinstance(facts, dict) or not facts.get('internal_engine'):
        raise Refusal('unrecognized guest engine report')
    engine = dev.terminal_text(f'{facts.get("name")} ({str(facts["internal_engine"])[:12]})')
    if facts.get('host_engine_different') is True:
        return f'VM Docker engine {engine}: its own, not the host engine'
    return f'VM Docker engine {engine}: its own; host Docker not readable here, so not compared'


def vm_exists(state) -> bool:
    """False when there is no VM to delete: never created, or gone from sbx. 'creating' is unknown,
    so it counts as existing and keeps its manual recovery."""
    if state['phase'] == 'prepared' and not state.get('id'):
        return False
    return state['phase'] == 'creating' or state['name'] in dev.names()


def confirm_delete(full, short, confirmation):
    """--confirm with the short or full name, or the short name typed on a terminal."""
    if confirmation in (full, short):
        return
    if confirmation or prompt.ask(f'type {short} to delete it: ') != short:
        raise Refusal('not deleted')


def delete_guard(config, directory, state, confirmation):
    """Check the current work; only nonempty work needs a matching saved review."""
    short = project.short(config, state['name'])
    if not vm_exists(state):
        # Nothing in sbx to lose; the state only stops counting as active.
        print(f'{short} has no VM ({state["phase"]}); only its state is marked removed')
        confirm_delete(state['name'], short, confirmation)
        return
    quiet(config, directory, state)
    reviewed = state.get('review')
    successor = ''
    if state['mode'] == 'snapshot':
        current = dev.diff(state)
        if current and not (reviewed and current == review.reviewed_patch(directory, state)):
            successor = handoff.successor(directory.parent, state['name'], current)
            if not successor and not reviewed:
                raise Refusal(f'the VM has unreviewed file changes; run localvm review {short}, '
                              f'or localvm destroy {short} --force to lose them')
            if not successor:
                raise Refusal(f'the VM changed since the last review; run localvm review {short} again, '
                              f'or localvm destroy {short} --force to lose the changes')
            target = project.short(config, successor)
            print(f'{short}: its work was handed over to {target}; review {target} instead.')
    else:
        repo = Path(state['repo'])
        clone.fetch(repo, state['name'])
        current = clone.new_work(repo, state)
        head = clone.vm_head(state)
        if head not in clone.branches(repo, state['name']).values():
            raise Refusal('the VM HEAD is not a fetched branch tip (detached?); check out a branch in '
                          f'localvm shell {short}, or localvm destroy {short} --force to lose its commits')
        clean = clone.vm_clean(state)
        unreviewed = current and (not reviewed or current != reviewed['branches'])
        if not clean or unreviewed:
            successor = handoff.clone_successor(directory.parent, state, current, head, clean)
        if not successor and not clean:
            raise Refusal('the VM has uncommitted changes; ask the agent to commit them and run localvm '
                          f'review {short} again, discard them in localvm shell {short}, '
                          f'or localvm destroy {short} --force to lose them')
        if not successor and unreviewed:
            raise Refusal(f'the VM has commits you have not reviewed; run localvm review {short} again, '
                          f'or localvm destroy {short} --force to lose them')
        if successor:
            target = project.short(config, successor)
            print(f'{short}: its work was handed over to {target}; review {target} instead.')
    if not current and not successor:
        print(f'{short}: no code changes; review not required.')
    elif not successor and not review.applied(state):
        raise Refusal(f'the last review of {short} was not applied; run localvm apply {short}, '
                      f'or localvm destroy {short} --force to lose its work')
    confirm_delete(state['name'], short, confirmation)


def force_guard(config, directory, state, confirmation):
    """destroy --force: no start and no check of the work, but still only this VM, never during a session."""
    short = project.short(config, state['name'])
    idle(directory, state)
    print(f'the commits not fetched and the uncommitted files of {short} are lost' if state['mode'] == 'clone'
          else f'the unreviewed or unapplied work of {short} is lost')
    confirm_delete(state['name'], short, confirmation)


def remove(directory, state):
    """Keep only what names and handoff exemptions need: the folder name and a minimal state."""
    minimal = {'schema': 1, 'name': state['name'], 'phase': 'removed', 'agent': state['agent']}
    if 'handoffs' in state:
        minimal['handoffs'] = state['handoffs']
    dev.save(directory, minimal)
    for entry in directory.iterdir():
        if entry.name == 'state.json':
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def handoff_line(config, state, targets) -> str:
    """Where this instance's work came from, and where it went."""
    links = [f'from {project.short(config, r["from"])} ({r["from_agent"]})' for r in handoff.received_from(state)[-1:]]
    links += [f'handed over to {project.short(config, t["name"])} ({t["agent"]})' for t in targets]
    return '; '.join(links)


def network_line(network) -> str:
    return f'{network["mode"]} ({"TCP + UDP" if network["udp"] else "TCP"})'


def status_lines(config, state, info, targets=()) -> list[str]:
    short = project.short(config, state['name'])
    phase = state['phase']
    start = (f'{state["mode"]}, imported commit {state["source_commit"][:12]}' if state['mode'] == 'snapshot'
             else f'clone, branch {state["branch"]} at {state["base"][:12]}')
    sessions = info.get('sessions')
    vm_line = info.get('state') or '-'
    if isinstance(sessions, int):
        vm_line += f', {sessions} open session{"s" * (sessions != 1)}'
    reviewed = state.get('review')
    if not reviewed:
        review_line = 'none'
    elif not review.has_work(state):
        review_line = 'nothing to apply'
    elif review.applied(state):
        review_line = f'applied as branch {state["applied"]["branch"]}'
    else:
        review_line = 'not applied'
    if vm_line.startswith('absent'):
        steps = [f'localvm destroy {short}    # the VM is gone; this marks it removed']
    elif phase == 'prepared':
        steps = [f'localvm agent {short}']
    elif phase == 'created':
        steps = [f'localvm create {short}']
    elif phase == 'creating':
        steps = ['# see "Recovering an interrupted creation" in docs/troubleshooting.md']
    elif review_line == 'not applied':
        steps = [f'localvm apply {short}']
    elif review_line.startswith('applied'):
        steps = [f'git merge {state["applied"]["branch"]}', f'localvm destroy {short}']
    else:
        steps = [f'localvm agent {short}', f'localvm review {short}']
    links = handoff_line(config, state, targets)
    return [f'{short} ({state["name"]}): {phase}',
            f'  mode     {start}',
            f'  agent    {state["agent"]}',
            *([f'  handoff  {links}'] if links else []),
            f'  network  {network_line(state["network"])}',
            f'  port     {project.address(config, state["port"])} -> guest {state["guest_port"]}',
            f'  VM       {vm_line}',
            f'  review   {review_line}',
            *prompt.next_lines(*steps)]


def status(config, directory, state, as_json):
    if state.get('id'):
        try:
            info = dev.owned(directory, state)
        except Refusal:
            info = {'state': 'absent or foreign; see localvm list'}
    else:
        info = {'state': 'ownership not recorded' if state['phase'] == 'creating' else 'not created'}
    # One entry per instance, even when the work went to it more than once.
    targets = handoff.unique([{'name': t['name'], 'agent': t['agent']}
                              for t, _ in handoff.handed_to(directory.parent, state['name'])])
    if as_json:
        print(json.dumps({'name': state['name'], 'mode': state['mode'], 'agent': state['agent'],
                          'lineage': state.get('lineage', []),
                          'handed_over_to': [t['name'] for t in targets],
                          'network': state['network'],
                          'phase': state['phase'], 'port': state['port'], 'source_commit': state['source_commit'],
                          'id': state.get('id'),
                          'state': info.get('state'), 'sessions': info.get('sessions')}, indent=2))
        return
    print('\n'.join(status_lines(config, state, info, targets)))


def list_instances(config, root):
    states = [state for _, state in project.saved_states(root) if state.get('phase') != 'removed']
    if not states:
        print('no instances; start one with: localvm agent codex (or claude)')
        return
    vms = dev.listing()
    rows = [('NAME', 'PHASE', 'MODE', 'AGENT', 'PORT', 'VM')]
    for state in states:
        entry = vms.get(state.get('name'))
        if not entry:
            status_text = 'absent'
        elif entry.get('id') != state.get('id'):
            status_text = 'foreign'
        else:
            status_text = str(entry.get('status'))
        name = project.short(config, str(state.get('name', '?')))
        agent = str(state.get('agent', '?'))
        if received := handoff.received_from(state)[-1:]:
            agent += f' (from {project.short(config, received[0]["from"])})'
        rows.append((name, *(str(state.get(k, '?')) for k in ('phase', 'mode')), agent, str(state.get('port', '?')),
                     status_text))
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    for row in rows:
        print('  '.join(cell.ljust(width) for cell, width in zip(row, widths)) + '  ' + row[5])


def print_names(config_arg):
    """Short names of the active instances, for completion: state files only, and silent on any error."""
    try:
        config = project.load(Path(config_arg) if config_arg else project.discover(Path.cwd()))
        names = active(Path(config['state_root']))
    except (Refusal, OSError, ValueError, KeyError):
        return
    for name in names:
        if isinstance(name, str):
            print(project.short(config, name))


def check_platform():
    system = platform.system()
    return system == 'Linux', system if system == 'Linux' else f'{system}; localvm supports Linux only'


def check_kvm():
    kvm = os.access('/dev/kvm', os.R_OK | os.W_OK)
    return kvm, '/dev/kvm read-write' if kvm else dev.KVM_FIX


def check_disk():
    free = dev.disk_free()
    return free >= dev.DISK_MIN, (f'{free / 1024**3:.0f} GiB free in {Path.home()}'
                                  + ('' if free >= dev.DISK_MIN else '; free at least 12 GiB'))


def check_environment():
    bad = sorted(k for k in os.environ if k.startswith(('DOCKER_', 'COMPOSE_', 'SANDBOXES_')) and os.environ[k])
    return not bad, 'no Docker or sbx selector' if not bad else f'unset {" ".join(bad)}; it could select another engine'


def check_settings():
    fixes = dev.settings_fixes()
    return not fixes, ('run ' + '; '.join(fixes) if fixes
                       else 'host integrations, telemetry and sensitive-state mounts off')


def check_policy():
    dev.policy_check({})
    return True, 'global deny-all, no global allow rule'


def check_providers(found: set):
    found.update(dev.global_oauth())
    return True, ', '.join(sorted(found)) + ' OAuth' if found else 'none yet'


def doctor(config_arg) -> bool:
    """One read-only line per first-run requirement, with the command that fixes it.

    Only localvm's own messages are printed: never sbx output, secret values or URLs.
    """
    failures = 0

    def check(label, probe):
        nonlocal failures
        try:
            ok, text = probe()
        except (Refusal, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            ok, text = False, str(exc)
        failures += not ok
        print(('ok    ' if ok else 'FAIL  ') + dev.terminal_text(f'{label}: {text}'))
        return ok

    check('Linux', check_platform)
    check('KVM', check_kvm)
    check('disk', check_disk)
    check('environment', check_environment)
    oauth = set()
    sbx_ok = check('sbx', lambda: (True, dev.sbx_version()))
    if sbx_ok:
        check('sbx sign-in', lambda: (True, 'signed in') if dev.signed_in() else (False, 'run sbx login'))
        check('sbx settings', check_settings)
        check('network policy', check_policy)
        sbx_ok = check('provider secrets', lambda: check_providers(oauth))
    config = None

    def load():
        nonlocal config
        config = project.load(Path(config_arg) if config_arg else project.discover(Path.cwd()))
        return True, f'{config["config"]} ({config["mode"]} mode{"" if config.get("adapter") else ", no adapter"})'

    if not check('configuration', load):
        return False
    # Snapshot apply commits as the operator; clone apply only moves a branch.
    if config['mode'] == 'snapshot':
        check('Git identity', lambda: (True, operator_identity(Path(config['repo']))['GIT_COMMITTER_NAME']))
    if sbx_ok:
        if config['network']['udp']:
            check('UDP feature', lambda: (dev.udp_check(config) is None, 'experimental UDP enabled'))
        for agent in sorted(config['agents']):
            service = dev.SERVICE[agent]
            if service in oauth:
                check(f'{agent} sign-in', lambda: (True, f'{service} OAuth stored in sbx'))
            elif agent == 'claude':
                check('claude sign-in', lambda: (True, 'not yet; sign in with /login in the first localvm agent '
                                                       'claude session'))
            else:
                check(f'{agent} sign-in', lambda: (False, f'run sbx secret set {service} --oauth, or remove '
                                                          f'{agent} from "agents"'))
    return failures == 0


def print_init(path):
    config = project.load(path)
    print(f'wrote {path}\n'
          f'  repo {config["repo"]}, namespace {config["namespace"]}, mode {config["mode"]}\n'
          'It is minimal. Edit it for your project with localvm config edit when you need to:\n'
          '  ports.guest     the port your service listens on inside the VM (8080)\n'
          f'  ports.min/max   host loopback ports, {config["ports"]["min"]}–{config["ports"]["max"]}: '
          'a range no other project uses\n'
          '  network.allow   exact host:port destinations your build and tests need (none yet)\n'
          '  adapter         optional build, test, serve and health argv, run inside the VM')
    print('\n'.join(prompt.next_lines('localvm doctor', 'localvm agent codex    # or claude')))


def edit_config(config, root):
    """Edit a copy of the configuration and replace the file only with a valid result."""
    path = Path(config['config'])
    copy = path.with_name(path.name + '.edit')
    if not prompt.interactive():
        raise Refusal(f'config edit needs a terminal; edit {path} yourself, then run localvm config')
    project.no_links(copy)
    if copy.exists():
        print(f'editing the copy kept from the last edit: {copy} (remove it to start over)')
    else:
        handoff.write_private(copy, path.read_bytes())
    handoff.edit(copy)
    if copy.read_bytes() == path.read_bytes():
        copy.unlink()
        print(f'no change: {path}')
        return
    try:
        edited = project.load(copy)
    except Refusal as exc:
        raise Refusal(f'{exc}; your edit is kept in {copy}') from None
    live = [project.short(config, name) for name in active(root)]
    if live and (edited['namespace'], edited['repo']) != (config['namespace'], config['repo']):
        raise Refusal(f'namespace and repo cannot change while instances exist ({", ".join(live)}); destroy them '
                      f'first; your edit is kept in {copy}')
    # The file name is the namespace; a file given with --config keeps its own name.
    target = path.with_name(edited['namespace'] + '.json') if path.stem == config['namespace'] else path
    if target != path and target.exists():
        raise Refusal(f'{target} already exists; choose another namespace; your edit is kept in {copy}')
    copy.replace(target)
    if target != path:
        path.unlink()
    print(f'saved: {target}')
    if live:
        print(f'{", ".join(live)} {"keeps its" if len(live) == 1 else "keep their"} creation settings; review, '
              'adapter, ports.url and new network destinations apply now')


def run_adapter(state, adapter, action):
    """An adapter command, its output streamed; a failure names the command, not the sbx transport."""
    try:
        dev.development(state, adapter, action)
    except dev.CommandFailed:
        raise Refusal(f'{action} failed inside the VM; its output is above') from None


def serve(config, state):
    """serve must return; health, when configured, decides whether the address is announced as ready."""
    adapter, address = config['adapter'], project.address(config, state['port'])
    print(f'serve: starts the app and must return (timeout {adapter["serve_timeout"]} s, adapter.serve_timeout)')
    run_adapter(state, adapter, 'serve')
    if 'health' not in adapter:
        print(f'started; not checked (no adapter.health): {address}')
        return
    try:
        dev.development(state, adapter, 'health')
    except dev.CommandFailed:
        raise Refusal('serve ran, but health failed') from None
    print(f'ready: {address}')


PROJECT_OPERATIONS = {'context', 'config', 'init-guard', 'init-settings', 'transport-global', 'list', 'resolve',
                      'resolve-handoff', 'copy-name'}


def project_operation(config, root, operation, args):
    if operation == 'context':
        emit(config['config'], root)
    elif operation == 'resolve':
        action, value, agent, prepare_given = args
        emit(*resolve(config, root, action, value, agent, prepare_given == 'true'))
    elif operation == 'resolve-handoff':
        value, agent, source, port_given, committed_only = args
        emit(*resolve_handoff(config, root, value, agent, source, port_given == 'true', committed_only == 'true'))
    elif operation == 'copy-name':
        emit(copying.selector(*args))
    elif operation == 'config' and args == ['edit']:
        edit_config(config, root)
    elif operation == 'config' and args == ['--path']:
        print(config['config'])
    elif operation == 'config':
        adapter = (', '.join(a for a in project.ACTIONS if a in config['adapter']) if config.get('adapter')
                   else 'none (build|test|serve|health refused)')
        print(f'config:    {config["config"]}\nrepo:      {config["repo"]}\nmode:      {config["mode"]}\n'
              f'namespace: {config["namespace"]}\nstate:     {root}\n'
              f'adapter:   {adapter}\n'
              f'network:   {network_line(config["network"])}\n'
              f'controls:  {", ".join(review.extra_controls(config)) or "built-in list only"}\n'
              f'review:    {"written to a file" if review.output_default(config) == "file" else "paged"}\n'
              f'apply:     {"one commit per review" if review.squash_default(config) else "one commit per VM commit"}')
    elif operation == 'init-guard':
        init_guard()
    elif operation == 'init-settings':
        for key, value in dev.SETTINGS.items():
            dev.sbx('settings', 'set', key, value, capture=False)
    elif operation == 'transport-global':
        if args not in (['policy', 'init', 'deny-all'], ['daemon', 'restart']):
            raise Refusal('unsupported global lifecycle operation')
        if dev.names():
            raise Refusal('global setup refused while VM instances exist')
        dev.sbx(*args, capture=False, timeout=180)
    else:
        list_instances(config, root)


def review_operation(config, directory, state, output, squash):
    """output: pager, print (--no-pager), file (--export), or empty for the project's review.output."""
    quiet(config, directory, state)
    extra = review.extra_controls(config)
    squash = squash or review.squash_default(config)
    output = output or review.output_default(config)
    document = (review.review_snapshot(directory, state, extra, squash) if state['mode'] == 'snapshot'
                else review.review_clone(directory, state, extra, squash))
    dev.save(directory, state)
    if output == 'file':
        print(f'review: {review.export(directory, document)}')
    else:
        review.show(document, pager=output == 'pager')
    short = project.short(config, state['name'])
    if not review.has_work(state):
        if state['review'].get('uncommitted'):
            steps = [f'localvm agent {short}    # commit or discard the pending changes', f'localvm review {short}']
        else:
            steps = [f'localvm destroy {short}']
    elif output != 'file' and prompt.interactive() and prompt.ask('\napply now? [y/N] ').lower() in ('y', 'yes'):
        apply_operation(config, directory, state, False, '', False, False)
        return
    else:
        steps = [f'localvm apply {short}']
    print('\n'.join(prompt.next_lines(*steps)))


def apply_operation(config, directory, state, allow_controls, ref, replace, squash):
    if not state.get('review'):
        raise Refusal(f'nothing reviewed; run localvm review {project.short(config, state["name"])} first')
    # Clone mode names the VM branch, which the agent chose.
    print(dev.terminal_text(review.apply(directory, state, allow_controls, ref, replace,
                                         review.extra_controls(config), squash)))
    dev.save(directory, state)
    # The merge moves the submodule pointers to commits that apply wrote in their repositories,
    # which reach others only through a branch of the submodule.
    branch, children = state['applied']['branch'], state['applied'].get('submodules', [])
    publish = [f'# {path}: merge {branch} into the branch you publish, and push it before the project'
               for path in children]
    update = ['git submodule update'] if children else []
    print('\n'.join(prompt.next_lines(*publish, f'git merge {branch}', *update,
                                      f'localvm destroy {project.short(config, state["name"])}')))


def instance_operation(config, directory, state, operation, args):
    instance = state['name']
    if operation == 'fields':
        emit(state['agent'], state['phase'], state['port'], state.get('id', ''))
    elif operation == 'create-args':
        emit(*expected_create(state))
    elif operation == 'create-guard':
        facts = dev.create_guard(directory, state)
        if not state.get('id'):
            if state['mode'] == 'clone':
                clone.check_start(Path(state['repo']), state)
            state['host_engine'] = facts['host_engine']
            dev.save(directory, state)
    elif operation == 'transport':
        transport_arguments(state, args)
        if args[0] == 'create':
            if state.get('id') or instance in dev.names() or state['phase'] != 'prepared':
                raise Refusal('name already owned or foreign; no creation/adoption')
            state['phase'] = 'creating'
            dev.save(directory, state)  # Persist intent before the external side effect.
        else:
            info = dev.owned(directory, state)
            if args[0] in ('stop', 'rm') and info.get('sessions') != 0:
                raise Refusal('close active sessions before stopping/deleting')
        try:
            if args[0] == 'rm':
                # sbx rm warns about unfetched clone commits; localvm checked them before this step.
                dev.sbx(*args, timeout=900)
                print(f'removed the VM {instance}')
            else:
                dev.sbx(*args, capture=False, timeout=900)
        except dev.CommandFailed as exc:
            if args[0] == 'create':
                release_failed_create(config, directory, state)
            if args[0] == 'rm':
                short = project.short(config, instance)
                raise dev.CommandFailed(f'{exc}; to see why, run sbx rm {instance} in your terminal; if it is '
                                        f'gone then, localvm destroy {short} marks it removed') from None
            raise
    elif operation == 'record-created':
        if state.get('id') or state['phase'] != 'creating':
            raise Refusal('unexpected create transition')
        info = json.loads(dev.sbx('inspect', instance, '--json'))
        state.update(id=dev.identifier(info), phase='created', image_digest=info.get('image_digest'),
                     kits=info.get('kits'))
        dev.save(directory, state)
    elif operation == 'network':
        dev.owned(directory, state)
        dev.policy_check(state)
        # Destinations added to the configuration reach existing restricted instances; removed ones stay granted.
        if state['network']['mode'] == 'restricted':
            allowed = state['network']['allow']
            allowed += [entry for entry in config['network']['allow'] if entry not in allowed]
        dev.save(directory, state)
        dev.sync_network(state)
    elif operation == 'envelope':
        if state['phase'] == 'prepared':
            raise Refusal(f'{project.short(config, instance)} has no VM yet; run localvm create '
                          f'{project.short(config, instance)}')
        dev.settings_check()
        dev.envelope(directory, state)
    elif operation == 'seed':
        seed(directory, state)
    elif operation == 'carry':
        handoff.carry(config, directory, state)
    elif operation == 'ready':
        if state['phase'] != 'created' or not state.get('base'):
            raise Refusal('incomplete bootstrap')
        if any(not r.get('carried') for r in state.get('handoffs', [])):
            raise Refusal(f'carry failed; VM preserved; destroy {project.short(config, instance)} '
                          'and run handoff again')
        state['phase'] = 'ready'
        dev.save(directory, state)
    elif operation == 'auth':
        if args not in ([], ['session']):
            raise Refusal('unknown auth check')
        dev.require_agent_auth(state, session=args == ['session'])
    elif operation == 'engine-check':
        # Internal: at create (one line) and before an agent session (silent). Without an
        # adapter localvm runs no Docker command in the VM, so there is nothing to check.
        if state['phase'] not in ('created', 'ready') or args not in (['report'], ['quiet']):
            raise Refusal('engine check needs a created VM')
        if config.get('adapter'):
            dev.credentials_check(state)
            line = engine_line(dev.development(state, config['adapter'], 'engine', capture=True))
            if args == ['report']:
                print(line)
    elif operation == 'development':
        if state['phase'] != 'ready':
            raise Refusal(f'development needs a completed bootstrap; run localvm create '
                          f'{project.short(config, instance)}')
        if len(args) != 1 or args[0] not in ('engine', *project.ACTIONS):
            raise Refusal('unknown development action')
        adapter_check(config, args[0])
        dev.credentials_check(state)
        if args[0] == 'engine':
            print(engine_line(dev.development(state, config['adapter'], 'engine', capture=True)))
        elif args[0] == 'serve':
            serve(config, state)
        else:
            run_adapter(state, config['adapter'], args[0])
            if args[0] == 'health':
                print(f'ready: {project.address(config, state["port"])}')
    elif operation == 'copy':
        if state['phase'] != 'ready':
            raise Refusal('copy needs a ready instance; run localvm create first')
        copying.transfer(config, directory, state, *args)
    elif operation == 'interactive':
        if state['phase'] != 'ready':
            raise Refusal('incomplete bootstrap')
        resume, model, effort, *extra = args
        message = None
        if '--' in extra:
            extra, message = extra[:extra.index('--')], extra[extra.index('--') + 1]
        dev.require_agent_auth(state, session=True)
        dev.envelope(directory, state)
        # After a handoff, its first session's choices win; they are used once.
        once = handoff.session_once(directory, state)
        # bin/localvm refused already, before preparing anything, without a terminal.
        address = project.address(config, state['port'])
        if 'url' in config['ports']:
            print(f'app: {address} (after localvm serve)')
        with agent_context.session(directory, state, config.get('adapter'), address) as context:
            launch = agent_context.launch(state['agent'], context, extra,
                                          resume=once.get('resume') or resume == 'true',
                                          model=once.get('model') or model, effort=once.get('effort') or effort,
                                          message=once.get('message') or message)
            dev.sbx('run', '--name', instance, '--', *launch, capture=False, timeout=None, interactive=True)
    elif operation == 'shell':
        if state['phase'] != 'ready':
            raise Refusal(f'shell needs a completed bootstrap; run localvm create {project.short(config, instance)}')
        dev.shell(state)
    elif operation == 'quiet':
        quiet(config, directory, state)
    elif operation == 'idle':
        idle(directory, state)
    elif operation == 'status':
        status(config, directory, state, args == ['--json'])
    elif operation == 'smoke':
        prompt_text = 'Respond exactly SANDBOX_AGENT_OK. Do not use any tool or modify files.'
        command = (['claude', '--dangerously-skip-permissions', '--print', '--max-turns', '1', prompt_text]
                   if state['agent'] == 'claude' else
                   ['codex', 'exec', '--dangerously-bypass-approvals-and-sandbox', '--ephemeral', prompt_text])
        if dev.guest(state, *command, timeout=180).strip() != b'SANDBOX_AGENT_OK':
            raise Refusal('agent smoke marker absent; no host fallback')
        print(state['agent'] + ': SANDBOX_AGENT_OK')
    elif operation == 'review':
        output, squash = args
        review_operation(config, directory, state, output, squash == 'true')
    elif operation == 'apply':
        allow_controls, ref, replace, squash = args
        apply_operation(config, directory, state, allow_controls == 'true', ref, replace == 'true', squash == 'true')
    elif operation == 'delete-guard':
        delete_guard(config, directory, state, *args)
    elif operation == 'force-guard':
        force_guard(config, directory, state, *args)
    elif operation == 'vm-exists':
        emit('yes' if vm_exists(state) else 'no')
    elif operation == 'removed':
        remove(directory, state)
        try:
            for line in review.tidy(state, list(dict.fromkeys(r['from'] for r in handoff.received_from(state)))):
                print(dev.terminal_text(line))
        except Refusal as exc:  # The instance is gone either way; the refs only wait for a manual cleanup.
            print(f'note: refs of this instance not tidied ({exc}); see git for-each-ref refs/sandboxes/')
    else:
        raise Refusal('unknown internal guard operation')


def main(argv=None):
    config_arg, instance, operation, *args = sys.argv[1:] if argv is None else argv
    # Both read only and report problems themselves, so they run before any other check.
    if operation == 'names':
        print_names(config_arg)
        return
    if operation == 'doctor':
        if not doctor(config_arg):
            raise SystemExit(1)
        return
    dev.selectors()
    if operation == 'init':
        print_init(project.init(Path.cwd(), *args))
        return
    config = project.load(Path(config_arg) if config_arg else project.discover(Path.cwd()))
    root = Path(config['state_root'])
    project.private(root)
    # Never let the source repository select sbx/Docker local configuration.
    dev.CONTROL_CWD = root
    if instance != '-':
        project.name(config, instance)
        # Bash opens this lock file; it must not be a planted link.
        project.no_links(root / ('.' + instance + '.lock'))
    if operation in PROJECT_OPERATIONS:
        project_operation(config, root, operation, args)
        return
    if instance == '-':
        raise Refusal('instance name required')
    directory = root / instance
    project.no_links(directory)
    if operation == 'prepare':
        agent, revision, port, committed_only = args
        prepare(config, directory, instance, agent, revision, port, committed_only == 'true')
        return
    if operation == 'handoff-read':
        source, agent, port, committed_only, *note = args
        handoff_read(config, root, instance, source, agent, port, committed_only == 'true', *note)
        return
    directory, state = project.read_state(config, instance)
    instance_operation(config, directory, state, operation, args)


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except (Refusal, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print('refused: ' + dev.terminal_text(str(exc)), file=sys.stderr)
        raise SystemExit(2)
