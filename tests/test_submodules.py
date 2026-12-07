"""Snapshot mode flattens each submodule into the VM, then writes its part of the work in its own repository."""
import contextlib
import io
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from localvm import clone, review, vm as dev
from localvm.guest.bootstrap import initialize
from localvm.guest.export import changes, series
from localvm.snapshot import Refusal, archive, git
from tests.support import commit, make_repo

PATH = 'vendor/child'


@contextlib.contextmanager
def quiet_stderr():
    """Silence Git's advice from the guest's export, which writes to the inherited standard error."""
    saved, null = os.dup(2), os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 2)
    try:
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        os.close(null)


def add_submodule(repo: Path, child: Path, path: str) -> None:
    git(repo, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(child), path)
    for key, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid'),
                       ('commit.gpgsign', 'false')]:
        git(repo / path, 'config', key, value)
    commit(repo, 'Add the submodule')


class SubmoduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.upstream = make_repo(self.root / 'upstream', {'lib.py': 'VALUE = 1\n', 'README': 'child\n'})
        self.repo = make_repo(self.root / 'repo', {'app.py': 'print(1)\n'})
        add_submodule(self.repo, self.upstream, PATH)
        self.child = self.repo / PATH
        self.child_base = git(self.child, 'rev-parse', 'HEAD').decode().strip()
        self.directory = self.root / 'state'
        self.directory.mkdir()

    def export(self, **kwargs):
        target = self.root / 'source.tar'
        target.unlink(missing_ok=True)
        manifest = archive(self.repo, 'HEAD', target, **kwargs)
        with tarfile.open(target) as tar:
            files = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
        return manifest, files

    def vm(self):
        """A fresh VM work tree from the import, its base, and the state prepare would write."""
        manifest, _ = self.export()
        self.state = {'name': 'demo-a', 'mode': 'snapshot', 'agent': 'claude', 'repo': str(self.repo),
                      'phase': 'ready', **manifest}
        work = self.root / 'work'
        shutil.rmtree(work, ignore_errors=True)
        return work, initialize(work, self.root / 'source.tar', manifest['sha256'])

    def write(self, work, files):
        for name, content in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(content)

    def review_vm(self, work, base, squash=False):
        with patch.object(dev, 'series', return_value=series(work, base)), \
                patch.object(dev, 'diff', return_value=changes(work, base)):
            return review.text(review.review_snapshot(self.directory, self.state, squash=squash))

    def untouched(self):
        return [(git(r, 'rev-parse', 'HEAD'), git(r, 'status', '--porcelain'), git(r, 'ls-files', '--stage'))
                for r in (self.repo, self.child)]

    def log(self, repo, base):
        return git(repo, 'log', '--reverse', '--format=%s', f'{base}..localvm/demo-a').decode().splitlines()

    def test_the_import_holds_the_submodule_files_under_its_path(self):
        (self.child / '.env').write_text('FICTIVE\n')  # Untracked: the submodule is dirty, nothing is read.
        with self.assertRaisesRegex(Refusal, 'the working tree is dirty'):
            self.export()
        manifest, files = self.export(allow_dirty=True)
        self.assertEqual(manifest['submodules'], [{'path': PATH, 'commit': self.child_base}])
        self.assertEqual(files[f'{PATH}/lib.py'], b'VALUE = 1\n')
        self.assertEqual(sorted(files), ['.gitmodules', 'app.py', f'{PATH}/README', f'{PATH}/lib.py'])
        self.assertEqual(manifest['files'], ['.gitmodules', 'app.py', f'{PATH}/README', f'{PATH}/lib.py'])

    def test_the_submodule_gets_the_checks_of_the_project(self):
        git(self.child, 'switch', '-q', '-c', 'work')
        (self.child / '.claude').mkdir()
        (self.child / '.claude/settings.json').write_text('{}\n')
        commit(self.child)
        git(self.repo, 'add', PATH)
        commit(self.repo, 'Move the submodule')
        manifest, files = self.export()
        self.assertEqual(manifest['excluded'], [f'{PATH}/.claude', f'{PATH}/.claude/settings.json'])
        (self.child / 'key.pem').write_text('FICTIVE\n')
        commit(self.child)
        git(self.repo, 'add', PATH)
        commit(self.repo, 'Move the submodule')
        with self.assertRaisesRegex(Refusal, f'secret requires review: {PATH}/key.pem'):
            self.export()

    def test_an_uninitialized_submodule_or_a_missing_commit_is_refused_without_fetching(self):
        git(self.repo, 'submodule', 'deinit', '-q', '--force', PATH)
        with self.assertRaisesRegex(Refusal, f'submodule {PATH} is not initialized on this host; '
                                             f'run git submodule update --init {PATH}'):
            self.export()
        git(self.repo, '-c', 'protocol.file.allow=always', 'submodule', 'update', '-q', '--init', PATH)
        self.export()
        # A recorded commit that the local submodule does not have: localvm never fetches it.
        git(self.repo, 'update-index', '--cacheinfo', f'160000,{"1" * 40},{PATH}')
        git(self.repo, 'commit', '-q', '-m', 'Point to an unknown commit')
        with self.assertRaisesRegex(Refusal, f'does not have its recorded commit 111111111111'):
            archive(self.repo, 'HEAD', self.root / 'other.tar', allow_dirty=True)

    def test_nested_submodules_are_refused(self):
        grandchild = make_repo(self.root / 'grandchild')
        add_submodule(self.child, grandchild, 'deep')
        git(self.repo, 'add', PATH)
        commit(self.repo, 'Move the submodule')
        with self.assertRaisesRegex(Refusal, f'nested submodule refused: {PATH}/deep'):
            self.export()

    def test_clone_mode_refuses_submodules(self):
        with self.assertRaisesRegex(Refusal, f'clone mode does not support submodules \\("{PATH}"\\); '
                                             'set "mode": "snapshot"'):
            clone.start_point(self.repo, 'HEAD', False)

    def test_each_commit_is_split_between_the_project_and_the_submodule(self):
        work, base = self.vm()
        self.write(work, {'app.py': 'print(2)\n', f'{PATH}/lib.py': 'VALUE = 2\n'})
        commit(work, 'Change both')
        self.write(work, {'app.py': 'print(3)\n'})
        commit(work, 'Change the project only')
        self.write(work, {f'{PATH}/.github/workflows/ci.yml': 'on: push\n'})
        commit(work, 'Add CI to the submodule')
        document = self.review_vm(work, base)
        self.assertIn(f'  submodule {PATH} at {self.child_base[:12]}, its changes applied in its own repository\n'
                      .encode(), document)
        # The submodule's own root counts for control folders.
        self.assertIn(f'Control files (or paths excluded from the VM\'s input):\n  {PATH}/.github/workflows/ci.yml\n'
                      .encode(), document)
        before = self.untouched()
        message = review.apply(self.directory, self.state, True, '')
        self.assertEqual(self.untouched(), before)
        project_tip = git(self.repo, 'rev-parse', 'localvm/demo-a').decode().strip()
        child_tip = git(self.child, 'rev-parse', 'localvm/demo-a').decode().strip()
        self.assertEqual(message.split('\n'), [
            f'created branch localvm/demo-a at {project_tip[:12]}: 3 reviewed commits on the imported commit '
            f'{self.state["source_commit"][:12]}.',
            f'created branch localvm/demo-a in submodule {PATH} at {child_tip[:12]}: 2 commits on '
            f'{self.child_base[:12]}.',
            'Your working tree, index and HEAD are unchanged.'])
        self.assertEqual(self.state['applied']['submodules'], [PATH])
        self.assertEqual(self.log(self.repo, self.state['source_commit']),
                         ['Change both', 'Change the project only', 'Add CI to the submodule'])
        self.assertEqual(self.log(self.child, self.child_base), ['Change both', 'Add CI to the submodule'])
        author = git(self.child, 'log', '-1', '--format=%an|%cn|%B', 'localvm/demo-a').decode()
        self.assertTrue(author.startswith('claude via localvm|Fixture|Add CI to the submodule\n\nInstance: demo-a\n'))
        # Each project commit points to the submodule commit of the same step; no file of it is tracked.
        pointers = [git(self.repo, 'rev-parse', f'localvm/demo-a~{n}:{PATH}').decode().strip() for n in (2, 1, 0)]
        first = git(self.child, 'rev-parse', 'localvm/demo-a~1').decode().strip()
        self.assertEqual(pointers, [first, first, child_tip])
        self.assertEqual(git(self.repo, 'ls-tree', 'localvm/demo-a', f'{PATH}').split()[:2], [b'160000', b'commit'])
        self.assertEqual(git(self.child, 'show', 'localvm/demo-a:lib.py'), b'VALUE = 2\n')
        self.assertEqual(git(self.repo, 'show', 'localvm/demo-a:app.py'), b'print(3)\n')
        # The operator's next steps work offline: the new submodule commits are in its local repository.
        git(self.repo, 'merge', '-q', '--ff-only', 'localvm/demo-a')
        git(self.repo, 'submodule', 'update', '-q')
        self.assertEqual((self.child / 'lib.py').read_text(), 'VALUE = 2\n')
        self.assertTrue((self.child / '.github/workflows/ci.yml').exists())

    def test_squash_writes_one_commit_in_each_repository(self):
        work, base = self.vm()
        self.write(work, {'app.py': 'print(2)\n'})
        commit(work, 'Project')
        self.write(work, {f'{PATH}/lib.py': 'VALUE = 2\n'})
        self.review_vm(work, base, squash=True)
        message = review.apply(self.directory, self.state, False, '')
        self.assertIn(f'in submodule {PATH} at ', message)
        self.assertEqual(self.log(self.repo, self.state['source_commit']), ['localvm: reviewed work from demo-a'])
        self.assertEqual(self.log(self.child, self.child_base), ['localvm: reviewed work from demo-a'])
        self.assertEqual(git(self.repo, 'rev-parse', f'localvm/demo-a:{PATH}'),
                         git(self.child, 'rev-parse', 'localvm/demo-a'))

    def test_work_outside_the_submodule_creates_no_branch_in_it(self):
        work, base = self.vm()
        self.write(work, {'app.py': 'print(2)\n'})
        self.review_vm(work, base)
        message = review.apply(self.directory, self.state, False, '')
        self.assertNotIn('submodule', message)
        self.assertNotIn('submodules', self.state['applied'])
        self.assertFalse(git(self.child, 'for-each-ref', 'refs/heads/localvm/'))
        self.assertEqual(git(self.repo, 'rev-parse', f'localvm/demo-a:{PATH}').decode().strip(), self.child_base)

    def test_a_submodule_entry_written_in_the_vm_is_refused(self):
        work, base = self.vm()
        make_repo(work / 'extra')  # What git submodule add leaves in the VM's work tree.
        git(work, 'add', 'extra')
        git(work, 'commit', '-q', '-m', 'Add a submodule in the VM')
        with quiet_stderr():
            self.review_vm(work, base)
        with self.assertRaisesRegex(Refusal, 'add, remove or change a submodule entry: "extra"; its commits cannot '
                                             'come back'):
            review.apply(self.directory, self.state, True, '')
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))

    def test_a_file_in_place_of_the_submodule_is_refused(self):
        work, base = self.vm()
        shutil.rmtree(work / PATH)
        self.write(work, {PATH: 'a file now\n'})
        self.review_vm(work, base)
        with self.assertRaisesRegex(Refusal, f'replace the submodule {PATH} with a file'):
            review.apply(self.directory, self.state, True, '')

    def test_an_existing_branch_in_the_submodule_needs_replace_and_is_tidied_like_the_project_s(self):
        work, base = self.vm()
        self.write(work, {f'{PATH}/lib.py': 'VALUE = 2\n'})
        self.review_vm(work, base)
        git(self.child, 'branch', 'localvm/demo-a', self.child_base)
        with self.assertRaisesRegex(Refusal, f'branch localvm/demo-a in submodule {PATH} already exists at '
                                             f'{self.child_base[:12]}; merge it first, or pass --replace'):
            review.apply(self.directory, self.state, False, '')
        with patch.object(review.prompt, 'interactive', return_value=True), \
                patch.object(review.prompt, 'ask', return_value='no'), patch('sys.stdout', io.StringIO()) as out, \
                self.assertRaisesRegex(Refusal, 'not applied'):
            review.apply(self.directory, self.state, False, '')
        self.assertIn(f'git -C {PATH} branch <new-name> {self.child_base[:12]}', out.getvalue())
        message = review.apply(self.directory, self.state, False, '', True)
        self.assertIn(f'moved branch localvm/demo-a in submodule {PATH} from {self.child_base[:12]} to ', message)
        self.assertIn('created branch localvm/demo-a at ', message)
        child_tip = git(self.child, 'rev-parse', 'localvm/demo-a').decode().strip()
        git(self.repo, 'merge', '-q', '--ff-only', 'localvm/demo-a')
        self.assertEqual(review.tidy(self.state)[1],
                         f'kept branch localvm/demo-a in submodule {PATH}: no other branch of the submodule contains '
                         f'it; merge it into one of its branches, then git -C {PATH} branch -d localvm/demo-a')
        git(self.child, 'branch', 'main-work', 'localvm/demo-a')
        self.assertEqual(review.tidy(self.state),
                         [f'deleted branch localvm/demo-a in submodule {PATH} ({child_tip[:12]}), '
                          'merged into main-work'])
        self.assertFalse(git(self.child, 'for-each-ref', 'refs/heads/localvm/'))


class SplitTests(unittest.TestCase):
    def test_headers_are_routed_by_their_path_quoted_or_not(self):
        patch_text = (b'diff --git a/app.py b/app.py\n+x\n'
                      b'diff --git a/sub/x.py b/sub/x.py\n+y\n'
                      b'diff --git "a/sub/\\303\\251" "b/sub/\\303\\251"\n+z\n'
                      b'diff --git a/subway/x b/subway/x\n+w\n')
        own, parts = review.split(patch_text, ['sub'])
        self.assertEqual(own, b'diff --git a/app.py b/app.py\n+x\ndiff --git a/subway/x b/subway/x\n+w\n')
        self.assertEqual(parts['sub'], b'diff --git a/sub/x.py b/sub/x.py\n+y\n'
                                       b'diff --git "a/sub/\\303\\251" "b/sub/\\303\\251"\n+z\n')
        self.assertEqual(review.split(patch_text, []), (patch_text, {}))

    def test_control_folders_count_from_each_submodule_root(self):
        diff = b'diff --git a/sub/.github/ci.yml b/sub/.github/ci.yml\ndiff --git a/src/.github/x b/src/.github/x\n'
        self.assertEqual(review.control_paths(diff), [])
        self.assertEqual(review.control_paths(diff, roots=['sub']), ['sub/.github/ci.yml'])


if __name__ == '__main__':
    unittest.main()
