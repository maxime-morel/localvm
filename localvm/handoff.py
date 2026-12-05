# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""Hand an instance's work over to another instance of the same project.

The source is only read. Its uncommitted changes travel as a patch. Its branch travels as a Git bundle
in snapshot mode, opaque bytes for the host that never touch the operator's repository; in clone mode,
the host fetches it from the source as review does, and the target fetches it from the read-only
source mount. The target's own review then covers both agents' work. An optional note, written by the
source's agent, becomes the target's first message.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

from localvm import agent_context, clone, project, prompt, review, vm as dev
from localvm.snapshot import Refusal, clean_env

BUNDLE_LIMIT = 256 * 1024**2
PATCH_LIMIT = 32 * 1024**2
NOTE_CAPTURE = 64 * 1024
NOTE_SEND = 16 * 1024
NOTE_TIMEOUT = 300
COMMIT = re.compile(r'[0-9a-f]{40,64}')
# A conservative subset of Git's branch names; the guest repeats the check through Git itself.
BRANCH = re.compile(r'(?!.*\.\.)(?!.*//)(?!.*@\{)[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}(?<![./])(?<!\.lock)')
# Codex forks a conversation only by id: the most recently written one in the VM, from its file name.
LAST_CODEX = 'ls -t -- "${CODEX_HOME:-$HOME/.codex}"/sessions/*/*/*/rollout-*.jsonl 2>/dev/null | head -n 1'
CODEX_SESSION = re.compile(r'rollout-.*-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl')
EFFORTS = {'claude': 'low, medium, high, xhigh, max', 'codex': 'minimal, low, medium, high, xhigh'}
PROMPT = """Write a handoff note for another coding agent. It will continue this task in a fresh session,
with a copy of this workspace (the same commits and uncommitted changes) but none of this
conversation. Use these Markdown sections:
1. Goal: the task as the operator gave it, and its constraints.
2. Current state: what works, what is committed, what is still uncommitted.
3. Done: the main changes and decisions, with file paths.
4. Remaining: the next steps, in order.
5. Tests: the last test or check commands you ran and their results; what still fails and why.
6. Pitfalls: dead ends, surprises, things not to redo.
Be factual and concise, under 600 words. Do not run tools or modify files; only print the note.
End with this exact line: Wait for the operator's instructions before continuing."""


def plural(count: int, word: str) -> str:
    return f'{count} {word}{"s" * (count != 1)}'


def files_of(diff: bytes) -> dict[str, bytes]:
    """Each file's part of a Git diff, by path."""
    parts: dict[str, bytes] = {}
    name = None
    for line in diff.split(b'\n'):
        if line.startswith(b'diff --git '):
            name = review.header_name(line)[0]
            parts[name] = b''
        if name is not None:
            parts[name] += line + b'\n'
    return parts


def private_file(path: Path):
    """A new file only this user can read, whatever the umask."""
    project.no_links(path)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')


def write_private(path: Path, data: bytes) -> str:
    with private_file(path) as out:
        out.write(data)
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    """The digest of a possibly large file, read in blocks."""
    project.no_links(path)
    with path.open('rb') as data:
        return hashlib.file_digest(data, 'sha256').hexdigest()


def verified(path: Path, digest: str) -> bytes:
    """A file this host wrote, refused if it changed since."""
    project.no_links(path)
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise Refusal(f'{path} changed on disk; run localvm handoff again')
    return data


def record_dir(directory: Path, record: dict) -> Path:
    if not re.fullmatch(r'handoffs/[1-9][0-9]{0,5}', record.get('dir', '')):
        raise Refusal('invalid handoff record')
    return directory / record['dir']


@contextlib.contextmanager
def staging(state):
    """A private folder in the VM with the guest script, removed afterwards."""
    remote = dev.guest(state, 'mktemp', '-d', '/tmp/localvm-handoff-XXXXXXXXXX').decode().strip()
    if not re.fullmatch(r'/tmp/localvm-handoff-[a-zA-Z0-9]{10}', remote):
        raise Refusal('unrecognized guest handoff staging path')
    try:
        dev.sbx('cp', str(dev.GUEST / 'handoff.py'), f'{state["name"]}:{remote}/handoff.py')
        yield remote
    finally:
        try:
            dev.guest(state, 'rm', '-rf', '--', remote)
        except Refusal:
            print(f'note: handoff staging remains in {state["name"]}:{remote}')


def known_commits(state) -> list[str]:
    """Clone mode: the commits an instance started from; its work is what none of them has."""
    return sorted({state['base'], *state['initial'].values()}) if state['mode'] == 'clone' else []


def inspect(source, remote) -> dict:
    facts = json.loads(dev.guest(source, 'python3', remote + '/handoff.py', 'inspect', source['workdir'],
                                 *known_commits(source)))
    if (not isinstance(facts, dict) or not COMMIT.fullmatch(str(facts.get('head')))
            or not (facts.get('branch') is None or BRANCH.fullmatch(str(facts['branch'])))
            or type(facts.get('commits')) is not int or facts['commits'] < 0
            or not isinstance(facts.get('other_branches'), list)
            or not all(isinstance(b, str) for b in facts['other_branches'])
            or type(facts.get('stash')) is not bool
            or not isinstance(facts.get('ids'), list) or len(facts['ids']) > 10000
            or not all(COMMIT.fullmatch(str(i)) for i in facts['ids'])):
        raise Refusal('unrecognized handoff report from the source VM (or an unsupported branch name)')
    return facts


def unique(entries: list[dict]) -> list[dict]:
    """Each instance once, in order of first appearance."""
    return [e for i, e in enumerate(entries) if e['name'] not in {x['name'] for x in entries[:i]}]


def lineage_of(source: dict) -> list[dict]:
    """The source's lineage plus the source itself."""
    return unique([*source.get('lineage', []), {'name': source['name'], 'agent': source['agent']}])


def authors(source: dict, ids: list[str]) -> dict[str, str]:
    """The instance that made each commit of the source: what it received keeps its author, and the rest
    is the source's own. Reported by the source VM: it names authors, and grants nothing."""
    received = review.carried_authors(source)
    return {i: received.get(i, source['name']) for i in ids}


def changed_paths(before: bytes, after: bytes) -> list[str]:
    old, new = files_of(before), files_of(after)
    return sorted(path for path in old.keys() | new.keys() if old.get(path) != new.get(path))


def uncommitted_of(state, remote, head: str) -> bytes:
    """Clone mode: the VM's uncommitted changes against head, untracked files included."""
    return dev.guest(state, 'python3', remote + '/handoff.py', 'uncommitted', state['workdir'], head,
                     output_limit=PATCH_LIMIT, timeout=300)


def clone_source(source, remote, short: str) -> tuple[dict, bytes]:
    """Clone mode: the source's facts and uncommitted changes, once the host holds its branch, fetched
    through the checked sbx remote; the target fetches that branch from the read-only mount."""
    facts = inspect(source, remote)
    uncommitted = uncommitted_of(source, remote, facts['head'])
    repo = Path(source['repo'])
    clone.fetch(repo, source['name'])
    if not facts['branch']:
        raise Refusal(f'{short} has a detached HEAD; clone mode carries a branch: ask its agent to '
                      'switch to a branch (git switch -c NAME), then hand over again')
    if clone.branches(repo, source['name']).get(facts['branch']) != facts['head']:
        raise Refusal(f'the branch of {short} moved while it was read; hand over again')
    return facts, uncommitted


def changed_since(state, head: str) -> str:
    """Clone mode, before a return: what the target did after handing over head, in one line."""
    with staging(state) as remote:
        facts = json.loads(dev.guest(state, 'python3', remote + '/handoff.py', 'since', state['workdir'], head))
    if not isinstance(facts, dict) or facts.get('known') is not True:
        return 'its history no longer holds what it handed over'
    count = facts.get('commits')
    subjects = facts.get('subjects')
    if (type(count) is not int or count < 0 or not isinstance(subjects, list)
            or not all(isinstance(s, str) for s in subjects)):
        raise Refusal('unrecognized handoff report from the target VM')
    parts = []
    if count:
        shown = ', '.join(json.dumps(s[:80], ensure_ascii=True) for s in subjects[:10])
        parts.append(f'{plural(count, "commit")} ({shown}{", ..." if count > len(subjects[:10]) else ""})')
    if facts.get('dirty'):
        parts.append('uncommitted changes')
    return ' and '.join(parts)


def read(config, directory, state, source_dir, source, new: bool) -> dict:
    """Read the source's work into private files and a pending record of the target. Nothing is written
    in the source; a running agent session there keeps working."""
    short, source_short = project.short(config, state['name']), project.short(config, source['name'])
    info = dev.envelope(source_dir, source)
    records = state.setdefault('handoffs', [])
    number = len(records) + 1
    if new:
        print(f'Hand over {source_short} ({source["agent"]}) to a new instance {short} ({state["agent"]}).')
    else:
        back = 'back ' if state['name'] in {e['name'] for e in source.get('lineage', [])} else ''
        print(f'Hand over {source_short} ({source["agent"]}) {back}to {short} ({state["agent"]}).')
    if info.get('sessions'):
        print(f"{source_short}'s session is open: its work is carried over as it is now.")
    if review.applied(source):
        print(f'note: the work of {source_short} already applied on {source["applied"]["branch"]} '
              f'shows again in the review of {short}')
    folder = directory / 'handoffs' / str(number)
    extra = {}
    with staging(source) as remote:
        if source['mode'] == 'clone':
            facts, uncommitted = clone_source(source, remote, source_short)
            project.no_links(folder)
            folder.mkdir(parents=True, mode=0o700)
        else:
            facts = inspect(source, remote)
            carried = dev.diff(source)
            uncommitted = dev.changes_since(source, facts['head'])
            dev.guest(source, 'python3', remote + '/handoff.py', 'bundle', dev.SNAPSHOT_WORK,
                      remote + '/source.bundle', timeout=600)
            project.no_links(folder)
            folder.mkdir(parents=True, mode=0o700)
            bundle = folder / 'source.bundle'
            # Streamed with a hard limit, as copy does, instead of letting sbx cp fill the host disk.
            with private_file(bundle) as out:
                dev.sbx('exec', source['name'], 'cat', remote + '/source.bundle', stdout_file=out,
                        output_limit=BUNDLE_LIMIT, timeout=1800)
            extra = {'diff_sha256': write_private(folder / 'carried.diff', carried),
                     'bundle_sha256': file_sha256(bundle), 'files': len(files_of(carried))}
    record = {'from': source['name'], 'from_agent': source['agent'],
              'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
              'direction': 'new' if new else 'return', 'dir': f'handoffs/{number}', **extra,
              'patch_sha256': write_private(folder / 'uncommitted.patch', uncommitted),
              'head': facts['head'], 'branch': facts['branch'], 'commits': facts['commits'],
              'uncommitted_files': len(files_of(uncommitted)),
              'other_branches': facts['other_branches'], 'lineage': lineage_of(source), 'carried': False,
              'authors': authors(source, facts['ids'])}
    where = f'on branch {facts["branch"]}' if facts['branch'] else 'on a detached HEAD'
    print(f'Carried over: {plural(facts["commits"], "commit")} {where}, '
          f'{plural(record["uncommitted_files"], "uncommitted file")}.')
    if source['mode'] == 'clone' and record['uncommitted_files']:
        print('Clone mode reviews commits only: the uncommitted files are not reviewed until an agent '
              'commits them.')
    left = []
    if facts['other_branches']:
        names = ', '.join(json.dumps(b, ensure_ascii=True)[1:-1] for b in facts['other_branches'][:10])
        left.append(f'other branches ({names}{", ..." if len(facts["other_branches"]) > 10 else ""})')
    if facts['stash']:
        left.append('the stash')
    left.append('ignored files (dependencies, builds, data)')
    print(f'Not carried: {", ".join(left)}; use localvm copy if needed.')
    if not new:
        returned = [r for r in source.get('handoffs', []) if r.get('from') == state['name'] and r.get('carried')]
        if returned and state['mode'] == 'clone':
            changes = changed_since(state, returned[-1]['head'])
            if changes:
                print(f'{short} changed after its handoff to {source_short}: {changes}.')
        elif returned:
            before = verified(record_dir(source_dir, returned[-1]) / 'carried.diff', returned[-1]['diff_sha256'])
            paths = changed_paths(before, dev.diff(state))
            if paths:
                print(f'{short} changed after its handoff to {source_short}: '
                      + ', '.join(json.dumps(p, ensure_ascii=True) for p in paths) + '.')
        record['saved_ref'] = f'refs/localvm/before-handoff-{number}'
        print(f"{short}'s current work will be saved in its VM as {record['saved_ref']}.")
    records.append(record)
    dev.save(directory, state)
    return record


def prompt_text() -> str:
    """The default note request, or the operator's own in handoff-prompt.md beside the projects folder."""
    path = project.projects_dir().parent / 'handoff-prompt.md'
    project.no_links(path)
    if not path.exists():
        return PROMPT
    if path.stat().st_size > NOTE_SEND:
        raise Refusal(f'{path} exceeds 16 KiB')
    text = path.read_text()
    if not text.strip() or '\0' in text:
        raise Refusal(f'{path} must hold the request as text')
    return text


def generate(source) -> str:
    """The note from the source's own agent, or '' on any failure: its output is never shown then."""
    request = prompt_text()
    # Both agents answer in a copy of the conversation: the request and the note never enter the
    # source's own conversation, which may still be open.
    try:
        if source['agent'] == 'claude':
            command = ['claude', '--dangerously-skip-permissions', '--continue', '--fork-session', '--print',
                       '--max-turns', '1', request]
        else:
            newest = dev.guest(source, 'sh', '-c', LAST_CODEX).decode('utf-8', 'replace').strip()
            session = CODEX_SESSION.fullmatch(newest.rsplit('/', 1)[-1])
            if not session:
                return ''
            command = ['codex', 'exec', 'fork', '--ephemeral', '--dangerously-bypass-approvals-and-sandbox',
                       session[1], request]
        raw = dev.guest(source, *command, workdir=source['workdir'], timeout=NOTE_TIMEOUT,
                        output_limit=NOTE_CAPTURE)
    except (Refusal, OSError, KeyboardInterrupt):
        return ''
    return raw.decode('utf-8', 'replace').replace('\0', '').strip()


def editor_command(user_path: str, value: str) -> list[str] | None:
    """The editor's argv found on the operator's PATH, with modelines off for the vi family."""
    try:
        argv = shlex.split(value)
    except ValueError:
        return None
    program = shutil.which(argv[0], path=user_path) if argv else None
    if not program:
        return None
    names = {Path(argv[0]).name, Path(os.path.realpath(program)).name}
    # --cmd runs before the file is read; -c would run after its modelines.
    vi = any(n == 'vi' or n == 'view' or n.startswith(('vim', 'nvim', 'gvim')) for n in names)
    return [program, *(['--cmd', 'set nomodeline'] if vi else []), *argv[1:]]


def edit(path: Path) -> None:
    """Open the operator's editor, found with their own PATH: bin/localvm replaces PATH for everything else."""
    user_path = os.environ.get('LOCALVM_USER_PATH') or clean_env()['PATH']
    choices = [os.environ.get(k, '') for k in ('LOCALVM_EDITOR', 'VISUAL', 'EDITOR')] + ['editor', 'vi', 'nano']
    command = next((c for c in (editor_command(user_path, v) for v in choices if v.strip()) if c), None)
    if not command:
        print('no editor found (set LOCALVM_EDITOR, VISUAL or EDITOR)')
    while True:
        if command:
            try:
                code = subprocess.run([*command, str(path)], env={**clean_env(), 'PATH': user_path}).returncode
            except OSError:
                code = 127
            if code not in (126, 127):
                return
            print(f'{command[0]} could not run')
        answer = prompt.ask('Editor path (Enter: edit the file yourself): ')
        if not answer:
            prompt.ask(f'Edit {path} in another terminal, then press Enter: ')
            return
        command = editor_command(user_path, answer)
        if not command:
            print(f'not found: {dev.terminal_text(answer)}')


def word(question: str, pattern: re.Pattern) -> str:
    while True:
        answer = prompt.ask(question)
        if not answer or pattern.fullmatch(answer):
            return answer
        print('one word, as the agent names it; Enter for its default')


def note(config, directory, state, source, record, choice, send, model, effort) -> None:
    """The note flow: choose, generate, read or edit, then decide what the first session receives."""
    short, source_short = project.short(config, state['name']), project.short(config, source['name'])
    while not choice:
        print('\nHandoff note for the new agent:\n'
              '  1) none: start without a note; you give your own instructions (default)\n'
              f'  2) generate: {source["agent"]} in {source_short} summarizes its own session (needs quota left)')
        answer = prompt.ask('Choice [1]: ')
        if answer in ('', '1', 'none'):
            choice = 'none'
        elif answer in ('2', 'generate'):
            choice = 'generate'
    text = ''
    if choice == 'generate':
        print(f'Asking {source["agent"]} in {source_short} to write the note (up to 5 min)...')
        text = generate(source)
        if not text:
            print(f'{source_short} could not write the note (quota, sign-in or error); continuing without a note.')
    path = record_dir(directory, record) / 'handoff.md'
    sent = None
    if text:
        write_private(path, text.encode() + b'\n')
        print(f'\nNote: {path}')
        while (answer := prompt.ask('(e)dit, (v)iew, (c)ontinue [c]: ').lower()) not in ('', 'c'):
            if answer == 'v':
                review.show([('', path.read_bytes())], pager=True)
            elif answer == 'e':
                edit(path)
        if send == 'true' or prompt.ask(f"Send it as {short}'s first message? [y/N]: ").lower() in ('y', 'yes'):
            data = path.read_bytes()
            if len(data) > NOTE_SEND:
                print('the note exceeds 16 KiB; it was not sent; paste it yourself')
            else:
                sent = hashlib.sha256(data).hexdigest()
                if not model:
                    model = word(f'Model for {state["agent"]} (Enter: default): ', agent_context.MODEL)
                if not effort:
                    effort = word(f'Effort ({EFFORTS[state["agent"]]}; Enter: default): ', agent_context.EFFORT)
        if not sent:
            print(f'The note stays in {path}; paste it when ready.')
    state['session_once'] = {'note': record['dir'] if sent else None, 'note_sha256': sent, 'model': model,
                             'effort': effort, 'resume': record['direction'] == 'return'}
    dev.save(directory, state)
    if config.get('adapter'):
        print(f'The application does not run in {short} yet; after the session, localvm serve {short} starts it.')


def session_once(directory, state) -> dict:
    """What the next session uses once: the note as its first message, model, effort and resume.
    It is cleared before the session starts."""
    once = state.pop('session_once', None)
    if once is None:
        return {}
    dev.save(directory, state)
    message = None
    if once.get('note'):
        folder = record_dir(directory, {'dir': once['note']})
        message = verified(folder / 'handoff.md', once['note_sha256']).decode('utf-8', 'replace')
    return {'resume': bool(once.get('resume')), 'model': once.get('model') or '',
            'effort': once.get('effort') or '', 'message': message}


def carry(config, directory, state) -> None:
    """Import the pending hand-over into this VM. Without one, nothing happens."""
    pending = [r for r in state.get('handoffs', []) if not r.get('carried')]
    if not pending:
        return
    record = pending[-1]
    short = project.short(config, state['name'])
    folder = record_dir(directory, record)
    verified(folder / 'uncommitted.patch', record['patch_sha256'])
    clone_mode = state['mode'] == 'clone'
    if clone_mode:
        source_ref = f'refs/sandboxes/{record["from"]}/{record["branch"]}'
        if clone.branches(Path(state['repo']), record['from']).get(record['branch']) != record['head']:
            again = 'hand over again' if record['direction'] == 'return' else f'destroy {short} and hand over again'
            raise Refusal(f'{source_ref} moved since the handoff read (a review fetched it again?); {again}')
    elif file_sha256(folder / 'source.bundle') != record['bundle_sha256']:
        raise Refusal(f'{folder / "source.bundle"} changed on disk; run localvm handoff again')
    tag = f'handoff/{record["from"]}'
    try:
        with staging(state) as remote:
            names = ('uncommitted.patch',) if clone_mode else ('source.bundle', 'uncommitted.patch')
            for name in names:
                dev.sbx('cp', str(folder / name), f'{state["name"]}:{remote}/{name}', timeout=1800)
            if clone_mode:
                command = ('import-clone', state['workdir'], dev.CLONE_SOURCE, source_ref,
                           remote + '/uncommitted.patch', record['head'])
            else:
                command = ('import', dev.SNAPSHOT_WORK, remote + '/source.bundle', remote + '/uncommitted.patch',
                           state['base'], record['head'])
            head = dev.guest(state, 'python3', remote + '/handoff.py', *command, record['branch'] or '', tag,
                             record.get('saved_ref', ''), timeout=900)
        if head.decode().strip() != record['head']:
            raise Refusal('the target VM reports another commit after the import')
    except Refusal:
        if record['direction'] == 'return':
            raise Refusal(f'carry failed; VM preserved; its previous work may be in {record["saved_ref"]}; '
                          f'inspect it with localvm shell {short}') from None
        raise Refusal(f'carry failed; VM preserved; destroy {short} and run handoff again') from None
    record['carried'] = True
    state['lineage'] = unique([*state.get('lineage', []), *record['lineage']])
    dev.save(directory, state)
    print(f"Carried {project.short(config, record['from'])}'s work into {short} (tag {tag}).")


def received_from(state) -> list[dict]:
    return [r for r in state.get('handoffs', []) if r.get('carried')]


def handed_to(root: Path, name: str) -> list[tuple[dict, dict]]:
    """The instances this one handed its work over to, with the matching records."""
    return [(target, r) for _, target in project.saved_states(root)
            for r in received_from(target) if r.get('from') == name]


def clone_successor(root: Path, state: dict, work: dict[str, str], head: str, clean: bool) -> str:
    """Clone mode: an instance that received exactly this work and reached ready (or was removed): the
    VM is at the carried commit, no other branch has new commits, and its uncommitted changes are none
    or the carried ones. The work is then reviewed there."""
    repo = Path(state['repo'])
    for target, record in handed_to(root, state['name']):
        branch = record.get('branch')
        if (target.get('phase') not in ('ready', 'removed') or head != record.get('head')
                or clone.branches(repo, state['name']).get(branch) != head
                or any(b != branch for b in work) or work.get(branch, head) != head):
            continue
        if clean:
            return target['name']
        with staging(state) as remote:
            current = uncommitted_of(state, remote, head)
        if hashlib.sha256(current).hexdigest() == record.get('patch_sha256'):
            return target['name']
    return ''


def successor(root: Path, name: str, current: bytes) -> str:
    """An instance that received exactly this work and reached ready (or was removed after its own
    checks); the work is then reviewed there, so this one may go without its own review."""
    digest = hashlib.sha256(current).hexdigest()
    for target, record in handed_to(root, name):
        if record.get('diff_sha256') == digest and target.get('phase') in ('ready', 'removed'):
            return target['name']
    return ''
