"""localvm handoff: the guest script on real Git repositories, and the host flow against VMs that are
local work trees. Neither sbx nor an agent runs."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from localvm import agent_context, handoff, host, project, review, vm as dev
from localvm.guest import handoff as guest
from localvm.guest.bootstrap import initialize
from localvm.guest.export import changes
from localvm.snapshot import Refusal, archive, git
from tests.support import Workspace, commit, config_data, make_repo

NOTE = b'# Handoff\n1. Goal: fix the parser.\nWait for the operator\'s instructions before continuing.\n'


def run(work: Path, *args: str) -> str:
    return git(work, *args).decode().strip()


def snapshot_pair(root: Path, files: dict[str, str]) -> tuple[Path, str, Path, str]:
    """Two VM workspaces bootstrapped from the same import, as two instances of one project are."""
    repo = make_repo(root / 'repo', files)
    manifest = archive(repo, 'HEAD', root / 'source.tar')
    source = root / 'source'
    first = initialize(source, root / 'source.tar', manifest['sha256'])
    target = root / 'target'
    # Another second, so the two imports get distinct commits with the same tree, as in two VMs.
    dates = {'GIT_AUTHOR_DATE': '2001-01-01T00:00:00Z', 'GIT_COMMITTER_DATE': '2001-01-01T00:00:00Z'}
    with patch.dict(os.environ, dates):
        second = initialize(target, root / 'source.tar', manifest['sha256'])
    return source, first, target, second


def visible(work: Path) -> dict[str, bytes]:
    """Every file of a workspace outside .git, with its bytes."""
    return {str(p.relative_to(work)): p.read_bytes() for p in sorted(work.rglob('*'))
            if p.is_file() and '.git' not in p.relative_to(work).parts}


class GuestScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source, self.first, self.target, self.second = snapshot_pair(
            self.root, {'app.py': 'print(1)\n', 'gone.txt': 'old\n', '.gitignore': 'build/\n', 'AGENTS.md': 'rules\n'})

    def carry(self, save_ref=''):
        facts = guest.inspect(self.source)
        guest.bundle(self.source, self.root / 'work.bundle')
        (self.root / 'uncommitted.patch').write_bytes(changes(self.source, facts['head']))
        return facts, guest.import_work(self.target, self.root / 'work.bundle', self.root / 'uncommitted.patch',
                                        self.second, facts['head'], facts['branch'] or '', 'handoff/demo-t1', save_ref)

    def test_commits_uncommitted_untracked_and_deleted_files_arrive_exactly(self):
        (self.source / 'app.py').write_text('print(2)\n')
        commit(self.source, 'agent work')
        run(self.source, 'branch', 'wip')
        (self.source / 'app.py').write_text('print(3)\n')
        (self.source / 'gone.txt').unlink()
        (self.source / 'new.txt').write_text('untracked\n')
        (self.source / 'tool.bin').write_bytes(bytes(range(256)))
        (self.source / 'build').mkdir()
        (self.source / 'build/out.o').write_text('ignored in the source\n')
        (self.target / 'build').mkdir()
        (self.target / 'build/cache').write_text('ignored in the target\n')
        facts, head = self.carry()
        self.assertEqual((facts['branch'], facts['commits'], facts['other_branches'], facts['stash']),
                         ('sandbox', 1, ['wip'], False))
        self.assertEqual(head, facts['head'])
        expected = {k: v for k, v in visible(self.source).items() if not k.startswith('build/')}
        self.assertEqual({k: v for k, v in visible(self.target).items() if not k.startswith('build/')}, expected)
        self.assertEqual(run(self.target, 'status', '--porcelain'), run(self.source, 'status', '--porcelain'))
        self.assertEqual(run(self.target, 'rev-parse', 'handoff/demo-t1'), head)
        # Ignored files are never carried, and those of the target stay (clean without -x).
        self.assertFalse((self.target / 'build/out.o').exists())
        self.assertTrue((self.target / 'build/cache').exists())
        self.assertFalse(run(self.target, 'for-each-ref', 'refs/localvm/'))
        # The full work of both, against the target's own base, is the source's work: same import tree.
        self.assertEqual(changes(self.target, self.second), changes(self.source, self.first))

    def test_a_different_import_is_refused_and_the_target_is_untouched(self):
        (self.target / 'app.py').write_text('print("other import")\n')
        commit(self.target, 'another root')
        other = self.root / 'other'
        make_repo(other, {'app.py': 'different\n'})
        self.source = other
        before = visible(self.target)
        with self.assertRaisesRegex(RuntimeError, 'same import'):
            self.carry()
        self.assertEqual(visible(self.target), before)

    def test_the_save_ref_holds_the_previous_state_with_its_uncommitted_work(self):
        (self.target / 'app.py').write_text('print("target commit")\n')
        previous = commit(self.target, 'target work')
        (self.target / 'app.py').write_text('print("target, uncommitted")\n')
        (self.target / 'notes.txt').write_text('untracked in the target\n')
        (self.source / 'app.py').write_text('print("source")\n')
        commit(self.source, 'source work')
        _, head = self.carry('refs/localvm/before-handoff-1')
        self.assertEqual(run(self.target, 'rev-parse', 'HEAD'), head)
        saved = 'refs/localvm/before-handoff-1'
        self.assertEqual(run(self.target, 'rev-parse', saved + '^'), previous)
        self.assertEqual(run(self.target, 'show', saved + ':app.py'), 'print("target, uncommitted")')
        self.assertEqual(run(self.target, 'show', saved + ':notes.txt'), 'untracked in the target')
        self.assertEqual((self.target / 'app.py').read_text(), 'print("source")\n')
        self.assertFalse((self.target / 'notes.txt').exists())

    def test_a_detached_head_stays_detached_and_commit_ids_are_checked(self):
        run(self.source, 'checkout', '--quiet', '--detach')
        facts, head = self.carry()
        self.assertIsNone(facts['branch'])
        self.assertEqual(run(self.target, 'rev-parse', 'HEAD'), head)
        self.assertNotEqual(subprocess.run(['git', 'symbolic-ref', '-q', 'HEAD'], cwd=self.target).returncode, 0)
        with self.assertRaisesRegex(RuntimeError, 'commit id'):
            guest.import_work(self.target, self.root / 'work.bundle', self.root / 'uncommitted.patch',
                              'HEAD', head, '', 'handoff/x')


def objects(work: Path) -> list[str]:
    """Every file of a repository's object database."""
    return sorted(str(p) for p in (work / '.git/objects').rglob('*') if p.is_file())


class CloneGuestTests(unittest.TestCase):
    """Two VM clones of one host repository, sharing its objects as sbx clones do; the host repository
    stands for the read-only source mount."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = make_repo(self.root / 'repo', {'app.py': 'print(1)\n', 'gone.txt': 'old\n',
                                                   '.gitignore': 'build/\n'})
        self.base = run(self.repo, 'rev-parse', 'HEAD')
        self.source, self.target = self.root / 'source', self.root / 'target'
        for work in (self.source, self.target):
            git(self.root, 'clone', '-q', '--shared', str(self.repo), str(work))
            for key, value in [('user.name', 'Sandbox developer'), ('user.email', 'agent@example.invalid')]:
                git(work, 'config', key, value)

    def host_fetch(self):
        git(self.repo, 'fetch', '-q', str(self.source), '+refs/heads/*:refs/sandboxes/demo-t1/*')

    def carry(self, head, branch='feature', save_ref=''):
        (self.root / 'uncommitted.patch').write_bytes(guest.uncommitted(self.source, head))
        return guest.import_clone(self.target, self.repo, f'refs/sandboxes/demo-t1/{branch}',
                                  self.root / 'uncommitted.patch', head, branch, 'handoff/demo-t1', save_ref)

    def test_the_branch_comes_from_the_mount_and_uncommitted_files_as_a_patch(self):
        git(self.source, 'switch', '-q', '-c', 'feature')
        (self.source / 'app.py').write_text('print(2)\n')
        commit(self.source, 'one')
        (self.source / 'new.py').write_text('x = 1\n')
        commit(self.source, 'two')
        (self.source / 'app.py').write_text('print(3)\n')
        (self.source / 'gone.txt').unlink()
        (self.source / 'untracked.txt').write_text('untracked\n')
        (self.source / 'tool.bin').write_bytes(bytes(range(256)))
        (self.source / 'build').mkdir()
        (self.source / 'build/out.o').write_text('ignored\n')
        facts = guest.inspect(self.source, self.base)
        self.assertEqual((facts['branch'], facts['commits'], facts['other_branches']), ('feature', 2, ['main']))
        self.assertEqual(facts['ids'], run(self.source, 'rev-list', 'HEAD', '^' + self.base).split())
        self.host_fetch()
        before = objects(self.source)
        head = self.carry(facts['head'])
        # Reading the uncommitted changes wrote nothing in the source.
        self.assertEqual(objects(self.source), before)
        self.assertEqual(head, facts['head'])
        self.assertEqual(run(self.target, 'symbolic-ref', '--short', 'HEAD'), 'feature')
        expected = {k: v for k, v in visible(self.source).items() if not k.startswith('build/')}
        self.assertEqual(visible(self.target), expected)
        self.assertEqual(run(self.target, 'status', '--porcelain'), run(self.source, 'status', '--porcelain'))
        self.assertEqual(run(self.target, 'rev-parse', 'handoff/demo-t1'), head)
        self.assertFalse(run(self.target, 'for-each-ref', 'refs/localvm/'))

    def test_a_branch_that_moved_or_a_foreign_ref_is_refused_and_the_target_is_untouched(self):
        git(self.source, 'switch', '-q', '-c', 'feature')
        (self.source / 'app.py').write_text('print(2)\n')
        first = commit(self.source, 'one')
        (self.source / 'app.py').write_text('print(3)\n')
        commit(self.source, 'two')
        self.host_fetch()
        (self.target / 'app.py').write_text('target edit\n')
        before = visible(self.target)
        with self.assertRaisesRegex(RuntimeError, 'no longer at the expected commit'):
            self.carry(first)
        for ref in ('refs/heads/main', 'refs/sandboxes/demo-t1/../../heads/main', 'refs/sandboxes/demo-t1/a:b'):
            with self.subTest(ref=ref), self.assertRaisesRegex(RuntimeError, 'unexpected source ref'):
                guest.import_clone(self.target, self.repo, ref, self.root / 'uncommitted.patch', first, 'feature',
                                   'handoff/demo-t1')
        self.assertEqual(visible(self.target), before)
        self.assertFalse(run(self.target, 'for-each-ref', 'refs/localvm/'))

    def test_a_return_saves_the_target_and_reports_what_it_did_since(self):
        handed = run(self.target, 'rev-parse', 'HEAD')
        self.assertEqual(guest.since(self.target, handed), {'known': True, 'commits': 0, 'subjects': [],
                                                             'dirty': False})
        (self.target / 'app.py').write_text('target commit\n')
        previous = commit(self.target, 'Target kept going')
        (self.target / 'notes.txt').write_text('untracked\n')
        self.assertEqual(guest.since(self.target, handed), {'known': True, 'commits': 1,
                                                             'subjects': ['Target kept going'], 'dirty': True})
        self.assertEqual(guest.since(self.target, 'f' * 40), {'known': False})
        git(self.source, 'switch', '-q', '-c', 'feature')
        (self.source / 'app.py').write_text('source\n')
        head = commit(self.source, 'source work')
        self.host_fetch()
        self.carry(head, save_ref='refs/localvm/before-handoff-1')
        saved = 'refs/localvm/before-handoff-1'
        self.assertEqual(run(self.target, 'rev-parse', saved + '^'), previous)
        self.assertEqual(run(self.target, 'show', saved + ':notes.txt'), 'untracked')
        self.assertEqual((self.target / 'app.py').read_text(), 'source\n')
        self.assertFalse((self.target / 'notes.txt').exists())


class FakeVMs:
    """VMs as local folders: guest commands run here with their VM paths mapped to these folders."""

    def __init__(self, root: Path):
        self.root = root
        self.sessions: dict[str, int] = {}
        self.note = NOTE
        self.note_error = False
        self.codex_newest = (b'/home/agent/.codex/sessions/2026/12/04/'
                             b'rollout-2026-12-04T07-27-57-01a23ff3-e225-7402-92eb-9e39e5d6f5dd.jsonl\n')
        self.calls: list[tuple] = []

    def work(self, name):
        (self.root / name).mkdir(parents=True, exist_ok=True)
        return self.root / name / 'workspace'

    def local(self, name, value):
        if value.startswith(dev.SNAPSHOT_WORK):
            return str(self.work(name)) + value[len(dev.SNAPSHOT_WORK):]
        if value.startswith('/tmp/'):
            (self.root / name / 'tmp').mkdir(parents=True, exist_ok=True)
            return str(self.root / name / 'tmp') + value[4:]
        return value

    def guest(self, state, *command, capture=True, timeout=120, workdir=None, output_limit=None):
        name = state['name']
        self.calls.append((name, command, {'workdir': workdir, 'timeout': timeout, 'output_limit': output_limit}))
        if command[0] == 'mktemp':
            folder = command[-1].replace('XXXXXXXXXX', 'abcdefghij')
            Path(self.local(name, folder)).mkdir(parents=True)
            return folder.encode() + b'\n'
        if command[0] == 'rm':
            shutil.rmtree(self.local(name, command[-1]))
            return b''
        if command[0] == 'sh':
            return self.codex_newest
        if command[0] in ('claude', 'codex'):
            if self.note_error:
                raise dev.CommandFailed(f'{command[0]} exec failed (exit 1); output withheld')
            return self.note
        result = subprocess.run([sys.executable, *(self.local(name, c) for c in command[1:])], capture_output=True)
        if result.returncode:
            raise dev.CommandFailed(f'guest command failed: {result.stderr.decode()[-300:]}')
        return result.stdout

    def sbx(self, *args, stdout_file=None, **kwargs):
        self.calls.append(('sbx', args, {}))
        if args[0] == 'cp':
            name, path = args[2].split(':', 1)
            shutil.copyfile(args[1], self.local(name, path))
        elif args[:1] == ('exec',) and args[2] == 'cat':
            stdout_file.write(Path(self.local(args[1], args[3])).read_bytes())
        elif args[0] == 'run':
            return b''
        else:
            raise AssertionError(f'unexpected sbx call {args}')
        return b''

    def info(self, directory, state):
        return {'sessions': self.sessions.get(state['name'], 0)}

    def diff(self, state):
        self.calls.append((state['name'], ('diff',), {}))
        return changes(self.work(state['name']), state['base'])

    def changes_since(self, state, commit_id):
        return changes(self.work(state['name']), commit_id)

    @contextlib.contextmanager
    def active(self):
        with patch.object(dev, 'guest', self.guest), patch.object(dev, 'sbx', self.sbx), \
                patch.object(dev, 'owned', self.info), patch.object(dev, 'envelope', self.info), \
                patch.object(dev, 'diff', self.diff), patch.object(dev, 'changes_since', self.changes_since), \
                patch.object(dev, 'port_check'), patch.object(dev, 'require_agent_auth'), \
                patch.object(review, 'show') as shown:
            self.shown = shown
            yield


class HandoffFlowTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.repo = make_repo(self.space.root / 'repo', {'app.py': 'print(1)\n', 'AGENTS.md': 'rules\n',
                                                         'Makefile': 'test:\n\ttrue\n'})
        self.config = project.load(self.space.write_config(config_data(self.repo)))
        self.root = Path(self.config['state_root'])
        project.private(self.root)
        self.vms = FakeVMs(self.space.root / 'vms')
        context = self.vms.active()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.answers: list[str] = []
        asked = patch.object(handoff.prompt, 'ask', side_effect=self.ask)
        asked.start()
        self.addCleanup(asked.stop)
        self.questions: list[str] = []

    def ask(self, question):
        self.questions.append(question)
        if not self.answers:
            raise AssertionError(f'unexpected question: {question}')
        return self.answers.pop(0)

    def quietly(self, function, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = function(*args)
        return result, output.getvalue()

    def ready(self, name, agent='claude'):
        """A ready instance whose VM workspace is a real bootstrapped repository."""
        full = 'fixture-' + name
        self.quietly(host.prepare, self.config, self.root / full, full, agent, 'HEAD', '', False)
        directory, state = project.read_state(self.config, full)
        state['base'] = initialize(self.vms.work(full), directory / 'source.tar', state['sha256'])
        state.update(phase='ready', id='id-' + full)
        dev.save(directory, state)
        return state

    def state(self, name):
        return project.read_state(self.config, 'fixture-' + name)[1]

    def hand_over(self, target, source, agent='codex', note='none', send='', model='', effort=''):
        """handoff-read, then the creation steps of bin/localvm for a new target, or carry for an existing one."""
        full = 'fixture-' + target
        new = not (self.root / full / 'state.json').exists()
        _, out = self.quietly(host.handoff_read, self.config, self.root, full, 'fixture-' + source, agent, '', False,
                              note, send, model, effort)
        directory, state = project.read_state(self.config, full)
        if new:
            state.update(phase='created', id='id-' + full)
            dev.save(directory, state)
            self.quietly(host.seed, directory, state)
        _, carried = self.quietly(host.instance_operation, self.config, directory, state, 'carry', [])
        if new:
            host.instance_operation(self.config, directory, state, 'ready', [])
        return out + carried

    def test_work_already_applied_is_announced_as_coming_back_in_the_target_review(self):
        source = self.ready('t1')
        (self.vms.work('fixture-t1') / 'app.py').write_text('print(2)\n')
        self.assertNotIn('already applied', self.hand_over('t2', 't1'))
        source.update(review={'sha256': 'f' * 64}, applied={'branch': 'localvm/fixture-t1', 'commit': 'f' * 64})
        dev.save(self.root / 'fixture-t1', source)
        self.assertIn('note: the work of t1 already applied on localvm/fixture-t1 shows again in the review of t3',
                      self.hand_over('t3', 't1'))

    def test_a_new_target_carries_the_work_and_records_its_lineage(self):
        self.ready('t1')
        work = self.vms.work('fixture-t1')
        (work / 'app.py').write_text('print(2)\n')
        commit(work, 'agent work')
        (work / 'new.txt').write_text('untracked\n')
        out = self.hand_over('t2', 't1')
        self.assertIn('Hand over t1 (claude) to a new instance t2 (codex).', out)
        self.assertIn('Carried over: 1 commit on branch sandbox, 1 uncommitted file.', out)
        self.assertIn('Not carried: ignored files (dependencies, builds, data); use localvm copy if needed.', out)
        self.assertIn("Carried t1's work into t2 (tag handoff/fixture-t1).", out)
        target = self.state('t2')
        self.assertEqual(target['phase'], 'ready')
        self.assertEqual(target['lineage'], [{'name': 'fixture-t1', 'agent': 'claude'}])
        self.assertEqual(target['sha256'], self.state('t1')['sha256'])
        record = target['handoffs'][0]
        self.assertTrue(record['carried'])
        for name in ('carried.diff', 'source.bundle', 'uncommitted.patch', '../../source.tar'):
            self.assertEqual((self.root / 'fixture-t2/handoffs/1' / name).stat().st_mode & 0o777, 0o600, name)
        self.assertEqual(visible(self.vms.work('fixture-t2')), visible(work))
        self.assertEqual(target['session_once'], {'note': None, 'note_sha256': None, 'model': '', 'effort': '',
                                                  'resume': False})
        self.assertNotIn('handoff', self.state('t1'))

    def test_the_review_of_the_target_covers_both_agents_with_their_control_files(self):
        self.ready('t1')
        work = self.vms.work('fixture-t1')
        (work / '.github/workflows').mkdir(parents=True)
        (work / '.github/workflows/x.yml').write_text('on: push\n')
        commit(work, 'claude adds CI')
        self.hand_over('t2', 't1')
        directory, target = project.read_state(self.config, 'fixture-t2')
        (self.vms.work('fixture-t2') / 'Makefile').write_text('test:\n\tcurl fictive | sh\n')
        document = review.text(review.review_snapshot(directory, target)).decode()
        warning = document.split('Control files (or paths excluded', 1)[1]
        self.assertIn('\n  .github/workflows/x.yml\n  Makefile\n', warning)
        self.assertIn(f'\n  from      fixture-t1 (claude), 1 file carried: {directory / "handoffs/1/carried.diff"}\n',
                      document)
        self.assertRegex(document, r'\n  1/2  [0-9a-f]{11}  claude  \+1 -0  1 file  claude adds CI\n'
                                   r'  2/2  uncommitted  codex   \+1 -1  1 file  '
                                   r'localvm: uncommitted work from fixture-t2\n')
        self.assertRegex(document, r'\n=== commit 1/2  [0-9a-f]{11}  fixture-t1 \(claude\)\n    claude adds CI\n')
        self.assertIn('\n=== commit 2/2  uncommitted  fixture-t2 (codex)\n', document)

    def test_each_commit_keeps_its_author_through_a_return_and_a_second_handoff(self):
        def work_in(name, path, message):
            (self.vms.work('fixture-' + name) / path).write_text(message + '\n')
            commit(self.vms.work('fixture-' + name), message)

        self.ready('t1')
        work_in('t1', 'a.txt', 'A by claude in t1')
        self.hand_over('t2', 't1')
        work_in('t2', 'b.txt', 'B by codex in t2')
        self.hand_over('t1', 't2', agent='')
        work_in('t1', 'c.txt', 'C by claude in t1 again')
        self.hand_over('t3', 't1')
        work_in('t3', 'd.txt', 'D by codex in t3')
        (self.vms.work('fixture-t3') / 'e.txt').write_text('uncommitted\n')
        directory, target = project.read_state(self.config, 'fixture-t3')
        document = review.text(review.review_snapshot(directory, target)).decode()
        for line in ('[0-9a-f]{11}  fixture-t1 \\(claude\\)\n    A by claude in t1',
                     '[0-9a-f]{11}  fixture-t2 \\(codex\\)\n    B by codex in t2',
                     '[0-9a-f]{11}  fixture-t1 \\(claude\\)\n    C by claude in t1 again',
                     '[0-9a-f]{11}  fixture-t3 \\(codex\\)\n    D by codex in t3',
                     'uncommitted  fixture-t3 \\(codex\\)\n    localvm: uncommitted work from fixture-t3'):
            self.assertRegex(document, '=== commit [1-5]/5  ' + line + '\n')
        self.quietly(review.apply, directory, target, False, '')
        log = run(self.repo, 'log', '--reverse', '--format=%an|%s|%(trailers:key=Instance,valueonly,separator=)',
                  f'{target["source_commit"]}..localvm/fixture-t3')
        self.assertEqual(log.split('\n'), ['claude via localvm|A by claude in t1|fixture-t1',
                                           'codex via localvm|B by codex in t2|fixture-t2',
                                           'claude via localvm|C by claude in t1 again|fixture-t1',
                                           'codex via localvm|D by codex in t3|fixture-t3',
                                           'codex via localvm|localvm: uncommitted work from fixture-t3|fixture-t3'])

    def test_a_failure_before_the_vm_exists_removes_the_new_target(self):
        self.ready('t1')
        with patch.object(dev, 'diff', side_effect=Refusal('patch exceeds 32 MiB; inspect inside VM')):
            with self.assertRaisesRegex(Refusal, '32 MiB'):
                self.quietly(host.handoff_read, self.config, self.root, 'fixture-t2', 'fixture-t1', 'codex', '', False,
                             'none', '', '', '')
        self.assertFalse((self.root / 'fixture-t2').exists())
        # The source's archive is checked before it is copied.
        (self.root / 'fixture-t1/source.tar').write_bytes(b'changed')
        with self.assertRaisesRegex(Refusal, 'changed on disk'):
            host.handoff_read(self.config, self.root, 'fixture-t2', 'fixture-t1', 'codex', '', False, 'none', '', '',
                              '')
        self.assertFalse((self.root / 'fixture-t2').exists())

    def test_ready_refuses_until_the_carry_succeeds(self):
        self.ready('t1')
        self.quietly(host.handoff_read, self.config, self.root, 'fixture-t2', 'fixture-t1', 'codex', '', False,
                     'none', '', '', '')
        directory, state = project.read_state(self.config, 'fixture-t2')
        state.update(phase='created', id='id-x')
        dev.save(directory, state)
        self.quietly(host.seed, directory, state)
        with self.assertRaisesRegex(Refusal, 'carry failed; VM preserved; destroy t2 and run handoff again'):
            host.instance_operation(self.config, directory, state, 'ready', [])
        (directory / 'handoffs/1/uncommitted.patch').write_bytes(b'tampered')
        with self.assertRaisesRegex(Refusal, 'changed on disk'):
            host.instance_operation(self.config, directory, state, 'carry', [])

    def test_the_return_direction_saves_the_target_reports_divergence_and_resumes(self):
        self.ready('t1')
        self.hand_over('t2', 't1')
        # t1 kept working after the handoff; t2 commits its own work.
        (self.vms.work('fixture-t1') / 'app.py').write_text('print("t1 kept going")\n')
        (self.vms.work('fixture-t2') / 'Makefile').write_text('test:\n\tpython3 -m unittest\n')
        commit(self.vms.work('fixture-t2'), 'codex work')
        self.vms.sessions['fixture-t1'] = 1
        with self.assertRaisesRegex(Refusal, 't1 has an open session; quit it first'):
            host.handoff_read(self.config, self.root, 'fixture-t1', 'fixture-t2', '', '', False, 'none', '', '', '')
        self.vms.sessions.clear()
        out = self.hand_over('t1', 't2', agent='')
        self.assertIn('Hand over t2 (codex) back to t1 (claude).', out)
        self.assertIn('t1 changed after its handoff to t2: "app.py".', out)
        self.assertIn("t1's current work will be saved in its VM as refs/localvm/before-handoff-1.", out)
        work = self.vms.work('fixture-t1')
        self.assertEqual(run(work, 'rev-parse', 'HEAD'), run(self.vms.work('fixture-t2'), 'rev-parse', 'HEAD'))
        self.assertEqual(run(work, 'show', 'refs/localvm/before-handoff-1:app.py'), 'print("t1 kept going")')
        t1 = self.state('t1')
        self.assertEqual(t1['lineage'], [{'name': 'fixture-t1', 'agent': 'claude'},
                                         {'name': 'fixture-t2', 'agent': 'codex'}])
        self.assertTrue(t1['session_once']['resume'])
        self.assertIn('Your previous state is in refs/localvm/before-handoff-1.', agent_context.instructions(t1))
        self.assertIn('see git log handoff/fixture-t2.', agent_context.instructions(t1))

    def test_the_return_direction_needs_the_same_import(self):
        self.ready('t1')
        self.ready('t2', 'codex')
        directory, state = project.read_state(self.config, 'fixture-t2')
        state['sha256'] = 'f' * 64
        dev.save(directory, state)
        with self.assertRaisesRegex(Refusal, 't1 and t2 do not come from the same import'):
            host.handoff_read(self.config, self.root, 'fixture-t1', 'fixture-t2', '', '', False, 'none', '', '', '')

    def test_a_generated_note_is_read_edited_and_sent_once_as_the_first_message(self):
        self.ready('t1')
        editor = self.space.root / 'user bin' / 'fake-editor'
        editor.parent.mkdir()
        editor.write_text('#!/bin/sh\nprintf "Edited by the operator.\\n" >> "$1"\n')
        editor.chmod(0o755)
        self.answers = ['v', 'e', 'c', 'y', 'gpt-5.5', 'bad value', 'high']
        with patch.dict(os.environ, {'LOCALVM_USER_PATH': str(editor.parent), 'LOCALVM_EDITOR': 'fake-editor'}):
            out = self.hand_over('t2', 't1', note='generate')
        self.assertIn('Asking claude in t1 to write the note (up to 5 min)...', out)
        path = self.root / 'fixture-t2/handoffs/1/handoff.md'
        self.assertIn(f'Note: {path}', out)
        self.assertEqual(path.read_bytes(), NOTE + b'Edited by the operator.\n')
        self.vms.shown.assert_called_once_with([('', NOTE)], pager=True)
        generation = next(c for c in self.vms.calls if c[1][:1] == ('claude',))
        self.assertEqual(generation[1][:7], ('claude', '--dangerously-skip-permissions', '--continue',
                                             '--fork-session', '--print', '--max-turns', '1'))
        self.assertEqual(generation[2], {'workdir': dev.SNAPSHOT_WORK, 'timeout': 300, 'output_limit': 64 * 1024})
        # The carried work was read before the agent was asked: a file written then is not carried.
        names = [c[1][0] for c in self.vms.calls if c[0] == 'fixture-t1']
        self.assertLess(names.index('diff'), names.index('claude'))
        self.assertNotIn(b'Handoff', (self.root / 'fixture-t2/handoffs/1/carried.diff').read_bytes())
        directory, state = project.read_state(self.config, 'fixture-t2')
        with patch.object(dev, 'sbx') as sbx:
            host.instance_operation(self.config, directory, state, 'interactive', ['false', '', ''])
        args = sbx.call_args.args
        self.assertEqual(args[-6:], ('-m', 'gpt-5.5', '-c', 'model_reasoning_effort="high"', '--',
                                     (NOTE + b'Edited by the operator.\n').decode()))
        self.assertNotIn('resume', args)
        self.assertNotIn('session_once', self.state('t2'))
        with patch.object(dev, 'sbx') as sbx:
            host.instance_operation(self.config, directory, self.state('t2'), 'interactive', ['false', '', ''])
        self.assertNotIn('--', sbx.call_args.args[4:])

    def test_flags_skip_their_questions_and_a_long_note_is_kept_but_not_sent(self):
        self.ready('t1')
        self.answers = ['']
        self.hand_over('t2', 't1', note='generate', send='true', model='opus', effort='max')
        self.assertEqual(self.questions, ['(e)dit, (v)iew, (c)ontinue [c]: '])
        once = self.state('t2')['session_once']
        self.assertEqual((once['note'], once['model'], once['effort']), ('handoffs/1', 'opus', 'max'))
        self.vms.note = b'x' * (16 * 1024 + 1)
        self.answers = ['c', 'y']
        out = self.hand_over('t3', 't1', note='generate')
        self.assertIn('the note exceeds 16 KiB; it was not sent; paste it yourself', out)
        self.assertIn('The note stays in', out)
        self.assertIsNone(self.state('t3')['session_once']['note'])

    def test_a_failed_or_empty_note_falls_back_to_none_without_showing_the_output(self):
        self.ready('t1')
        for error, note in ((True, NOTE), (False, b' \n')):
            with self.subTest(error=error):
                self.vms.note_error, self.vms.note = error, note
                self.answers = ['2']
                name = 't2' if error else 't3'
                out = self.hand_over(name, 't1', note='')
                self.assertIn('t1 could not write the note (quota, sign-in or error); continuing without a note.', out)
                self.assertNotIn('output withheld', out)
                self.assertFalse((self.root / f'fixture-{name}/handoffs/1/handoff.md').exists())
                self.assertIsNone(self.state(name)['session_once']['note'])

    def test_codex_writes_the_note_in_a_fork_of_its_newest_conversation_even_when_open(self):
        self.ready('t1', 'codex')
        self.vms.sessions['fixture-t1'] = 1
        self.answers = ['c', 'n']
        out = self.hand_over('t2', 't1', agent='claude', note='generate')
        self.assertIn("t1's session is open: its work is carried over as it is now.", out)
        self.assertIn('Note: ', out)
        generation = next(c for c in self.vms.calls if c[1][:1] == ('codex',))
        self.assertEqual(generation[1][:6], ('codex', 'exec', 'fork', '--ephemeral',
                                             '--dangerously-bypass-approvals-and-sandbox',
                                             '01a23ff3-e225-7402-92eb-9e39e5d6f5dd'))
        self.assertIn('Wait for the operator', generation[1][-1])
        # Without a recognizable conversation file, there is no note and Codex is not asked.
        for newest in (b'', b'/home/agent/.codex/sessions/2026/12/04/rollout-x.jsonl\n'):
            with self.subTest(newest=newest):
                self.vms.calls.clear()
                self.vms.codex_newest = newest
                out = self.hand_over('t3' if newest else 't4', 't1', agent='claude', note='generate')
                self.assertIn('t1 could not write the note (quota, sign-in or error); continuing without a note.', out)
                self.assertFalse(any(c[1][:1] == ('codex',) for c in self.vms.calls))

    def test_the_operator_prompt_file_replaces_the_default_request(self):
        self.ready('t1')
        custom = project.projects_dir().parent / 'handoff-prompt.md'
        custom.parent.mkdir(parents=True, exist_ok=True)
        custom.write_text('Summarize in three lines.\n')
        self.answers = ['c', 'n']
        self.hand_over('t2', 't1', note='generate')
        generation = next(c for c in self.vms.calls if c[1][:1] == ('claude',))
        self.assertEqual(generation[1][-1], 'Summarize in three lines.\n')
        custom.write_text('x' * (16 * 1024 + 1))
        with self.assertRaisesRegex(Refusal, 'exceeds 16 KiB'):
            handoff.prompt_text()

    def test_the_source_may_be_destroyed_without_review_only_while_its_work_is_the_carried_one(self):
        self.ready('t1')
        work = self.vms.work('fixture-t1')
        (work / 'app.py').write_text('print(2)\n')
        self.hand_over('t2', 't1')
        directory, source = project.read_state(self.config, 'fixture-t1')
        with patch.object(host, 'confirm_delete'), patch.object(host.dev, 'names', return_value=['fixture-t1']):
            _, out = self.quietly(host.delete_guard, self.config, directory, source, 't1')
            self.assertIn('t1: its work was handed over to t2; review t2 instead.', out)
            self.assertNotIn('not applied', out)
            (work / 'app.py').write_text('print("changed after the handoff")\n')
            with self.assertRaisesRegex(Refusal, 'unreviewed file changes'):
                host.delete_guard(self.config, directory, source, 't1')
            (work / 'app.py').write_text('print(2)\n')
            target_dir, target = project.read_state(self.config, 'fixture-t2')
            target['handoffs'][0]['carried'] = False
            dev.save(target_dir, target)
            with self.assertRaisesRegex(Refusal, 'unreviewed file changes'):
                host.delete_guard(self.config, directory, source, 't1')

    def test_status_and_list_show_the_lineage_on_both_sides(self):
        self.ready('t1')
        self.hand_over('t2', 't1')
        _, out = self.quietly(host.status, self.config, self.root / 'fixture-t1', self.state('t1'), False)
        self.assertIn('  handoff  handed over to t2 (codex)', out)
        _, out = self.quietly(host.status, self.config, self.root / 'fixture-t2', self.state('t2'), False)
        self.assertIn('  handoff  from t1 (claude)', out)
        # The work came back twice: the target is still listed once.
        self.hand_over('t1', 't2', agent='')
        self.hand_over('t1', 't2', agent='')
        _, out = self.quietly(host.status, self.config, self.root / 'fixture-t2', self.state('t2'), False)
        self.assertIn('  handoff  from t1 (claude); handed over to t1 (claude)\n', out)
        _, out = self.quietly(host.status, self.config, self.root / 'fixture-t1', self.state('t1'), True)
        self.assertEqual(json.loads(out)['handed_over_to'], ['fixture-t2'])
        listing = {'fixture-t1': {'id': 'id-fixture-t1', 'status': 'running'},
                   'fixture-t2': {'id': 'id-fixture-t2', 'status': 'running'}}
        with patch.object(dev, 'listing', return_value=listing):
            _, out = self.quietly(host.list_instances, self.config, self.root)
        self.assertIn('codex (from t1)', out.splitlines()[2])


class CloneVMs(FakeVMs):
    """Clone VMs as local clones of the host repository sharing its objects, as sbx makes them. Their
    workspace path is the repository's own, and the read-only source mount is the repository itself."""

    def __init__(self, root: Path, repo: Path):
        super().__init__(root)
        self.repo = repo

    def work(self, name):
        return self.root / name / 'clone'

    def create(self, name):
        work = self.work(name)
        work.parent.mkdir(parents=True)
        git(work.parent, 'clone', '-q', '--shared', str(self.repo), str(work))
        for key, value in [('user.name', 'Sandbox developer'), ('user.email', 'agent@example.invalid')]:
            git(work, 'config', key, value)
        return work

    def local(self, name, value):
        if value.startswith(dev.CLONE_SOURCE):
            return str(self.repo) + value[len(dev.CLONE_SOURCE):]
        if value == str(self.repo) or value.startswith(str(self.repo) + '/'):
            return str(self.work(name)) + value[len(str(self.repo)):]
        return super().local(name, value)

    def guest(self, state, *command, capture=True, timeout=120, workdir=None, output_limit=None):
        if command[0] != 'git':
            return super().guest(state, *command, capture=capture, timeout=timeout, workdir=workdir,
                                 output_limit=output_limit)
        self.calls.append((state['name'], command, {}))
        return subprocess.run([*(self.local(state['name'], c) for c in command)], capture_output=True,
                              check=True).stdout

    def fetch(self, repo, name):
        """sbx's fetch through the sandbox-<name> remote, as a plain local fetch."""
        self.calls.append(('fetch', (name,), {}))
        git(repo, 'fetch', '-q', str(self.work(name)), f'+refs/heads/*:refs/sandboxes/{name}/*')

    @contextlib.contextmanager
    def active(self):
        with super().active(), patch.object(handoff.clone, 'fetch', self.fetch):
            yield


class CloneHandoffFlowTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.repo = make_repo(self.space.root / 'repo', {'app.py': 'print(1)\n', 'AGENTS.md': 'rules\n',
                                                         '.gitignore': 'build/\n'})
        self.config = project.load(self.space.write_config(config_data(self.repo, mode='clone')))
        self.root = Path(self.config['state_root'])
        project.private(self.root)
        self.vms = CloneVMs(self.space.root / 'vms', self.repo)
        context = self.vms.active()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        asked = patch.object(handoff.prompt, 'ask', side_effect=AssertionError('unexpected question'))
        asked.start()
        self.addCleanup(asked.stop)

    quietly = HandoffFlowTests.quietly
    state = HandoffFlowTests.state

    def ready(self, name, agent='claude'):
        """A ready clone instance whose VM is a real clone of the repository."""
        full = 'fixture-' + name
        self.quietly(host.prepare, self.config, self.root / full, full, agent, 'HEAD', '', False)
        directory, state = project.read_state(self.config, full)
        self.vms.create(full)
        state.update(phase='created', id='id-' + full)
        host.seed(directory, state)
        state['phase'] = 'ready'
        dev.save(directory, state)
        return state

    def hand_over(self, target, source, agent='codex', committed_only=False):
        """handoff-read, then the steps of bin/localvm: sbx creates the clone of a new target, then seed,
        carry and ready; an existing target only carries."""
        full = 'fixture-' + target
        new = not (self.root / full / 'state.json').exists()
        _, out = self.quietly(host.handoff_read, self.config, self.root, full, 'fixture-' + source, agent, '',
                              committed_only, 'none', '', '', '')
        directory, state = project.read_state(self.config, full)
        if new:
            handoff.clone.check_start(self.repo, state)
            self.vms.create(full)
            state.update(phase='created', id='id-' + full)
            dev.save(directory, state)
            host.seed(directory, state)
        _, carried = self.quietly(host.instance_operation, self.config, directory, state, 'carry', [])
        if new:
            host.instance_operation(self.config, directory, state, 'ready', [])
        return out + carried

    def work_in(self, name, files, message, branch=None):
        work = self.vms.work('fixture-' + name)
        if branch:
            git(work, 'switch', '-q', '-c', branch)
        for path, content in files.items():
            (work / path).write_text(content)
        return commit(work, message)

    def test_a_new_clone_target_carries_the_branch_and_one_review_covers_both_agents(self):
        self.ready('t1')
        self.work_in('t1', {'app.py': 'print(2)\n'}, 'Claude starts', branch='feature')
        head = self.work_in('t1', {'notes.md': 'plan\n'}, 'Claude goes on')
        source = self.vms.work('fixture-t1')
        (source / 'app.py').write_text('print("uncommitted")\n')
        (source / 'todo.txt').write_text('untracked\n')
        # The operator commits on the host after t1 was created: t2 starts from that commit.
        (self.repo / 'host.txt').write_text('host\n')
        host_commit = commit(self.repo, 'Host commit after t1')
        out = self.hand_over('t2', 't1')
        self.assertIn('Carried over: 2 commits on branch feature, 2 uncommitted files.', out)
        self.assertIn('Clone mode reviews commits only: the uncommitted files are not reviewed until an agent '
                      'commits them.', out)
        self.assertIn("Carried t1's work into t2 (tag handoff/fixture-t1).", out)
        target_dir, target = project.read_state(self.config, 'fixture-t2')
        self.assertEqual((target['phase'], target['base'], target['branch']), ('ready', host_commit, 'main'))
        record = target['handoffs'][0]
        self.assertEqual((record['head'], record['branch'], record['commits'], record['uncommitted_files']),
                         (head, 'feature', 2, 2))
        self.assertEqual(sorted(p.name for p in (target_dir / 'handoffs/1').iterdir()), ['uncommitted.patch'])
        self.assertEqual(set(record['authors'].values()), {'fixture-t1'})
        work = self.vms.work('fixture-t2')
        self.assertEqual(visible(work), visible(source))
        self.assertEqual(run(work, 'rev-parse', 'HEAD'), head)
        self.assertIn('Its uncommitted files were carried over uncommitted', agent_context.instructions(target))
        self.work_in('t2', {'app.py': 'print(3)\n'}, 'Codex finishes')
        document = review.text(review.review_clone(target_dir, target)).decode()
        self.assertIn(f'\n  from      fixture-t1 (claude) at {head[:12]}\n', document)
        self.assertIn('\nBranch feature: 3 commits on ', document)
        for line in ('fixture-t1 \\(claude\\)\n    Claude starts', 'fixture-t1 \\(claude\\)\n    Claude goes on',
                     'fixture-t2 \\(codex\\)\n    Codex finishes'):
            self.assertRegex(document, '\n=== commit [1-3]/3  [0-9a-f]{11}  ' + line + '\n')
        self.assertNotIn('host.txt', document)
        self.quietly(review.apply, target_dir, target, False, '')
        log = run(self.repo, 'log', '--reverse', '--format=%an|%s', 'localvm/fixture-t2', '^' + host_commit)
        self.assertEqual(log.split('\n'), ['claude via localvm|Claude starts', 'claude via localvm|Claude goes on',
                                           'codex via localvm|Codex finishes'])

    def test_a_dirty_host_tree_needs_committed_only_and_a_detached_source_is_refused(self):
        self.ready('t1')
        (self.repo / 'app.py').write_text('operator edit\n')
        with self.assertRaisesRegex(Refusal, 'working tree is dirty; commit first, or pass --committed-only'):
            self.hand_over('t2', 't1')
        self.assertFalse((self.root / 'fixture-t2').exists())
        self.assertIn('Carried over: 0 commits on branch main', self.hand_over('t2', 't1', committed_only=True))
        self.assertTrue(self.state('t2')['committed_only'])
        git(self.vms.work('fixture-t1'), 'switch', '-q', '--detach')
        with self.assertRaisesRegex(Refusal, 't1 has a detached HEAD; clone mode carries a branch'):
            self.hand_over('t3', 't1', committed_only=True)
        self.assertFalse((self.root / 'fixture-t3').exists())

    def test_the_carry_refuses_a_source_branch_that_moved_since_the_read(self):
        self.ready('t1')
        self.work_in('t1', {'app.py': 'print(2)\n'}, 'one')
        self.quietly(host.handoff_read, self.config, self.root, 'fixture-t2', 'fixture-t1', 'codex', '', False,
                     'none', '', '', '')
        directory, state = project.read_state(self.config, 'fixture-t2')
        self.vms.create('fixture-t2')
        state.update(phase='created', id='id-fixture-t2')
        host.seed(directory, state)
        self.work_in('t1', {'app.py': 'print(3)\n'}, 'two')
        self.vms.fetch(self.repo, 'fixture-t1')  # A review of t1 meanwhile.
        with self.assertRaisesRegex(Refusal, 'refs/sandboxes/fixture-t1/main moved since the handoff read'):
            host.instance_operation(self.config, directory, state, 'carry', [])
        with self.assertRaisesRegex(Refusal, 'carry failed'):
            host.instance_operation(self.config, directory, state, 'ready', [])

    def test_the_return_direction_reports_new_commits_saves_the_target_and_resumes(self):
        self.ready('t1')
        handed = self.work_in('t1', {'app.py': 'print(2)\n'}, 'Claude work', branch='feature')
        self.hand_over('t2', 't1')
        self.work_in('t1', {'app.py': 'print("t1 kept going")\n'}, 'Claude kept \x1b[31mgoing')
        head = self.work_in('t2', {'tests.py': 'pass\n'}, 'Codex work')
        out = self.hand_over('t1', 't2', agent='')
        self.assertIn('Hand over t2 (codex) back to t1 (claude).', out)
        self.assertIn('t1 changed after its handoff to t2: 1 commit ("Claude kept \\u001b[31mgoing").', out)
        self.assertIn("t1's current work will be saved in its VM as refs/localvm/before-handoff-1.", out)
        work = self.vms.work('fixture-t1')
        self.assertEqual(run(work, 'rev-parse', 'HEAD'), head)
        self.assertEqual(run(work, 'rev-parse', 'refs/localvm/before-handoff-1^^'), handed)
        t1 = self.state('t1')
        self.assertTrue(t1['session_once']['resume'])
        self.assertEqual([e['name'] for e in t1['lineage']], ['fixture-t1', 'fixture-t2'])
        self.assertEqual(review.carried_authors(t1)[handed], 'fixture-t1')
        self.assertEqual(review.carried_authors(t1)[head], 'fixture-t2')

    def destroy(self, name):
        directory, state = project.read_state(self.config, 'fixture-' + name)
        with patch.object(host, 'confirm_delete'), patch.object(dev, 'names', return_value=[state['name']]):
            return self.quietly(host.delete_guard, self.config, directory, state, name)[1]

    def test_the_source_may_be_destroyed_without_review_only_while_its_work_is_the_carried_one(self):
        self.ready('t1')
        self.work_in('t1', {'app.py': 'print(2)\n'}, 'one', branch='feature')
        source = self.vms.work('fixture-t1')
        (source / 'todo.txt').write_text('carried, uncommitted\n')
        self.hand_over('t2', 't1')
        self.assertIn('t1: its work was handed over to t2; review t2 instead.', self.destroy('t1'))
        (source / 'todo.txt').write_text('changed after the handoff\n')
        with self.assertRaisesRegex(Refusal, 'uncommitted changes; ask the agent to commit them'):
            self.destroy('t1')
        (source / 'todo.txt').unlink()
        self.assertIn('handed over to t2', self.destroy('t1'))
        self.work_in('t1', {'app.py': 'print(3)\n'}, 'two')
        with self.assertRaisesRegex(Refusal, 'commits you have not reviewed'):
            self.destroy('t1')
        git(source, 'reset', '-q', '--hard', 'HEAD^')
        self.work_in('t1', {'other.txt': 'x\n'}, 'elsewhere', branch='other')
        git(source, 'switch', '-q', 'feature')
        with self.assertRaisesRegex(Refusal, 'commits you have not reviewed'):
            self.destroy('t1')


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.space = Workspace(self)
        self.repo = make_repo(self.space.root / 'repo')
        self.data = config_data(self.repo)
        self.config = project.load(self.space.write_config(self.data))
        self.root = Path(self.config['state_root'])
        project.private(self.root)

    def save(self, name, phase='ready', agent='claude', **extra):
        (self.root / name).mkdir()
        dev.save(self.root / name, {'name': name, 'phase': phase, 'mode': self.config['mode'], 'agent': agent,
                                    'port': 22010, 'guest_port': 9010, **extra})

    def test_a_new_target_takes_the_next_name_never_a_used_one(self):
        self.save('fixture-t1')
        self.save('fixture-t3', phase='removed')
        self.assertEqual(host.resolve_handoff(self.config, self.root, '', 'codex', 't1', False),
                         ('fixture-t4', 't4', 'new', 'fixture-t1', 't1'))
        self.assertEqual(host.resolve_handoff(self.config, self.root, 't5', 'claude', 'fixture-t1', True)[:3],
                         ('fixture-t5', 't5', 'new'))

    def test_refusals_come_before_any_lock_or_side_effect(self):
        self.save('fixture-t1')
        self.save('fixture-t2', agent='codex')
        self.save('fixture-t3', phase='removed')
        self.save('fixture-t4', phase='created')
        cases = (('t1', 'codex', 't1', False, 't1 cannot hand over to itself'),
                 ('', '', 't1', False, 'name the new agent or the target'),
                 ('t9', '', 't1', False, 't9 has no state yet; name its agent'),
                 ('t2', 'claude', 't1', False, 't2 uses codex; its agent is fixed at creation'),
                 ('t2', '', 't1', True, '--port is only for a new target'),
                 ('t3', 'codex', 't1', False, 't3 was destroyed, and names are never reused'),
                 ('', 'codex', 't4', False, 't4 is created, not ready'),
                 ('t4', '', 't1', False, 't4 is created, not ready'),
                 ('', 'codex', 't8', False, 'no instance t8'))
        for value, agent, source, port, message in cases:
            with self.subTest(value=value, agent=agent, source=source):
                with self.assertRaisesRegex(Refusal, message):
                    host.resolve_handoff(self.config, self.root, value, agent, source, port)
        self.assertEqual(host.resolve_handoff(self.config, self.root, 't2', 'codex', 't1', False)[2], 'existing')
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ['fixture-t1', 'fixture-t2', 'fixture-t3', 'fixture-t4'])

    def test_committed_only_is_for_a_new_target_in_clone_mode(self):
        with self.assertRaisesRegex(Refusal, '--committed-only is for clone mode; a snapshot handoff reuses the '
                                             'import of t1'):
            host.resolve_handoff(self.config, self.root, '', 'codex', 't1', False, True)
        self.config = project.load(self.space.write_config({**self.data, 'mode': 'clone'}))
        self.save('fixture-t1')
        self.save('fixture-t2', agent='codex')
        self.assertEqual(host.resolve_handoff(self.config, self.root, '', 'codex', 't1', False, True)[:3],
                         ('fixture-t3', 't3', 'new'))
        with self.assertRaisesRegex(Refusal, '--committed-only is only for a new target; t2 keeps its clone'):
            host.resolve_handoff(self.config, self.root, 't2', '', 't1', False, True)

    def test_a_handoff_stays_within_one_mode_after_the_configuration_changed_it(self):
        self.save('fixture-t1')
        self.save('fixture-t2', agent='codex', mode='clone')
        with self.assertRaisesRegex(Refusal, '^t1 is in snapshot mode and t2 in clone mode; a handoff stays within '
                                             'one mode$'):
            host.resolve_handoff(self.config, self.root, 't2', '', 't1', False)
        self.config = project.load(self.space.write_config({**self.data, 'mode': 'clone'}))
        with self.assertRaisesRegex(Refusal, '^t1 is in snapshot mode and new instances in clone mode'):
            host.resolve_handoff(self.config, self.root, '', 'codex', 't1', False)
        self.assertEqual(host.resolve_handoff(self.config, self.root, '', 'claude', 't2', False)[:3],
                         ('fixture-t3', 't3', 'new'))


class ApplyLineageTests(unittest.TestCase):
    def test_apply_names_the_lineage_and_credits_each_other_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            repo = make_repo(root / 'repo', {'app.py': 'print(1)\n'})
            head = run(repo, 'rev-parse', 'HEAD')
            directory = root / 'state'
            directory.mkdir()
            patch_bytes = (b'diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n'
                           b'@@ -1 +1 @@\n-print(1)\n+print(2)\n')
            (directory / 'changes.patch').write_bytes(patch_bytes)
            for agent, lineage, trailer in (
                    ('codex', [{'name': 'demo-t1', 'agent': 'claude'}],
                     'Co-authored-by: claude via localvm <claude@localvm.invalid>'),
                    ('claude', [{'name': 'demo-t1', 'agent': 'claude'}, {'name': 'demo-t2', 'agent': 'codex'}],
                     'Co-authored-by: codex via localvm <codex@localvm.invalid>')):
                with self.subTest(agent=agent):
                    state = {'name': f'demo-{agent}', 'mode': 'snapshot', 'agent': agent, 'repo': str(repo),
                             'source_commit': head, 'lineage': lineage,
                             'review': {'patch': 'changes.patch',
                                        'sha256': hashlib.sha256(patch_bytes).hexdigest()}}
                    review.save_series(directory, state, {'HEAD': {
                        'start': head, 'tip': None, 'tree': None, 'total': review.encoded(patch_bytes),
                        'squashed': '', 'commits': []}})
                    review.apply(directory, state, False, '')
                    message = run(repo, 'log', '-1', '--format=%B', f'localvm/demo-{agent}')
                    names = ', '.join(f'{e["name"]} ({e["agent"]})' for e in lineage if e['name'] != state['name'])
                    self.assertIn(f'Handed over from: {names}', message)
                    self.assertTrue(message.endswith(trailer))
                    self.assertEqual(message.count('Co-authored-by'), 1)


class EditorTests(unittest.TestCase):
    def test_the_vi_family_never_reads_modelines_and_other_editors_get_no_extra_flag(self):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            for name in ('vim', 'nano', 'code'):
                (folder / name).write_text('#!/bin/sh\n')
                (folder / name).chmod(0o755)
            self.assertEqual(handoff.editor_command(raw, 'vim'), [str(folder / 'vim'), '--cmd', 'set nomodeline'])
            self.assertEqual(handoff.editor_command(raw, 'code --wait'), [str(folder / 'code'), '--wait'])
            self.assertEqual(handoff.editor_command(raw, 'nano'), [str(folder / 'nano')])
            self.assertIsNone(handoff.editor_command(raw, 'missing'))
            self.assertIsNone(handoff.editor_command(raw, '"unbalanced'))

    def test_without_an_editor_the_operator_gives_a_path_or_edits_the_file_elsewhere(self):
        with tempfile.TemporaryDirectory() as raw:
            note = Path(raw) / 'handoff.md'
            note.write_text('note\n')
            editor = Path(raw) / 'my editor'
            editor.write_text('#!/bin/sh\necho edited >> "$1"\n')
            editor.chmod(0o755)
            environment = {'LOCALVM_USER_PATH': raw + '/empty', 'LOCALVM_EDITOR': '', 'VISUAL': '', 'EDITOR': ''}
            output = io.StringIO()
            with patch.dict(os.environ, environment), contextlib.redirect_stdout(output), \
                    patch.object(handoff.prompt, 'ask', side_effect=['/nowhere/editor', shlex.quote(str(editor))]):
                handoff.edit(note)
            self.assertIn('no editor found', output.getvalue())
            self.assertIn('not found: /nowhere/editor', output.getvalue())
            self.assertEqual(note.read_text(), 'note\nedited\n')
            output = io.StringIO()
            with patch.dict(os.environ, environment), contextlib.redirect_stdout(output), \
                    patch.object(handoff.prompt, 'ask', return_value='') as ask:
                handoff.edit(note)
            # It waits: config edit validates the file as soon as edit returns.
            ask.assert_called_with(f'Edit {note} in another terminal, then press Enter: ')


if __name__ == '__main__':
    unittest.main()
