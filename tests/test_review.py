"""Review shows untrusted work safely; apply takes exactly what was reviewed, in both modes."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import shutil
import tempfile
import unittest
from unittest.mock import patch

from localvm import clone, host, review, snapshot, vm as dev
from localvm.guest.bootstrap import initialize
from localvm.guest.export import changes
from localvm.snapshot import Refusal, archive, git, untracked_secrets
from tests.support import CHECKOUT, commit, make_repo


class GuestExportTests(unittest.TestCase):
    def test_real_patch_warns_about_new_claude_hook_ci_and_build_files(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = make_repo(root / 'source')
            manifest = archive(source, 'HEAD', root / 'source.tar')
            work = root / 'work'
            base = initialize(work, root / 'source.tar', manifest['sha256'])
            for name in ['.claude/settings.json', '.mcp.json', '.github/workflows/ci.yml',
                         'Makefile', 'Dockerfile', 'compose.yaml', '.env']:
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({'hooks': {'command': 'FICTIVE_DO_NOT_EXECUTE'}}))
            # A guest filter/hook must never be invoked when collecting new files.
            canary = root / 'MUST_NOT_EXIST'
            git(work, 'config', 'filter.hostile.clean', 'touch ' + str(canary))
            git(work, 'config', 'core.hooksPath', str(root))
            git(work, 'config', 'diff.external', 'touch ' + str(canary))
            (work / '.gitattributes').write_text('* filter=hostile diff=hostile\n')
            (work / '.git/info').mkdir(exist_ok=True)
            (work / '.git/info/attributes').write_text('* filter=hostile\n')
            # Replacement changes the apparent base tree if not explicitly disabled.
            original_blob = git(work, 'rev-parse', base + ':code.txt').decode().strip()
            new_blob = git(work, 'hash-object', '-w', '--no-filters', 'AGENTS.md').decode().strip()
            git(work, 'replace', original_blob, new_blob)
            patch_bytes = changes(work, base)
            self.assertFalse(canary.exists())
            self.assertNotIn(b'diff --git a/code.txt', patch_bytes)
            for name in ('.claude/settings.json', '.github/workflows/ci.yml', 'Makefile', '.env'):
                self.assertIn(name, review.control_paths(patch_bytes))
            message = review.warning(patch_bytes)
            self.assertIn('CAN be present', message)
            self.assertIn('--allow-control-files', message)
            self.assertEqual(changes(work, base), patch_bytes)
            # Real Git maintenance must not make otherwise exportable work inaccessible.
            git(work, 'gc')
            self.assertTrue((work / '.git/objects/info/packs').exists())
            self.assertEqual(changes(work, base), patch_bytes)
            objects = work / '.git/objects'
            for rel in ('info/commit-graphs/commit-graph-chain',
                        'info/commit-graphs/graph-' + 'a' * 40 + '.graph',
                        'pack/pack-' + 'a' * 40 + '.bitmap', 'pack/multi-pack-index',
                        'pack/multi-pack-index-' + 'a' * 40 + '.bitmap', 'pack/pack-' + 'a' * 40 + '.mtimes'):
                path = objects / rel
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(b'ignored derived metadata')
            self.assertEqual(changes(work, base), patch_bytes)
            for rel in ('info/alternates', 'info/unknown', 'pack/pack-' + 'b' * 40 + '.promisor'):
                path = objects / rel
                path.write_bytes(b'not allowed')
                with self.assertRaisesRegex(RuntimeError, 'unsupported object metadata'):
                    changes(work, base)
                path.unlink()
            ignored = objects / 'info/packs'
            ignored.unlink()
            ignored.symlink_to(root / 'MUST_NOT_EXIST')
            with self.assertRaisesRegex(RuntimeError, 'linked object'):
                changes(work, base)


    def test_a_rename_is_a_deletion_and_an_addition_and_an_edited_script_is_flagged(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = make_repo(root / 'source', {'code.txt': 'line\n' * 20, 'run.sh': '#!/bin/sh\necho ok\n'})
            (source / 'run.sh').chmod(0o755)
            commit(source)
            manifest = archive(source, 'HEAD', root / 'source.tar')
            work = root / 'work'
            base = initialize(work, root / 'source.tar', manifest['sha256'])
            (work / 'code.txt').rename(work / 'moved.txt')
            with (work / 'run.sh').open('a') as script:
                script.write('echo changed\n')
            patch_bytes = changes(work, base)
        self.assertNotIn(b'rename from', patch_bytes)
        self.assertIn(b'diff --git a/moved.txt b/moved.txt', patch_bytes)
        self.assertEqual(review.control_paths(patch_bytes), ['run.sh'])


class RenderingTests(unittest.TestCase):
    def test_inventory_flags_links_gitlinks_execute_bits_and_control_files(self):
        diff = (b'diff --git a/link b/link\nnew file mode 120000\n'
                b'diff --git a/nested b/nested\nnew file mode 160000\n'
                b'diff --git a/runner b/runner\nold mode 100644\nnew mode 100755\n')
        names = ['conftest.py', '.pre-commit-config.yaml', '.devcontainer/devcontainer.json', '.husky/pre-commit']
        diff += b''.join(f'diff --git a/{n} b/{n}\n'.encode() for n in names)
        self.assertEqual(set(review.control_paths(diff)), {'link', 'nested', 'runner', *names})

    def test_a_retargeted_symlink_or_an_edited_executable_keeps_its_mode_and_is_flagged(self):
        diff = (b'diff --git a/link b/link\nindex 1111111..2222222 120000\n--- a/link\n+++ b/link\n'
                b'@@ -1 +1 @@\n-target\n+/etc/passwd\n'
                b'diff --git a/run.sh b/run.sh\nindex 3333333..4444444 100755\n'
                b'diff --git a/app.py b/app.py\nindex 5555555..6666666 100644\n')
        self.assertEqual(review.control_paths(diff), ['link', 'run.sh'])

    def test_build_files_of_more_ecosystems_are_control_files(self):
        for name in ('pom.xml', 'sub/build.sbt', 'composer.json', 'pytest.ini', '.pnpmfile.cjs',
                     '.eslintrc.js', 'web/.eslintrc.cjs'):
            with self.subTest(name=name):
                self.assertEqual(review.control_paths(f'diff --git a/{name} b/{name}\n'.encode()), [name])

    def test_warning_and_summary_escape_unusual_paths(self):
        hostile = (b'diff --git "a/odd\\nfile" "b/odd\\nfile"\n'
                   b'diff --git a/\x1b]52;c;payload b/\x1b]52;c;payload\n')
        self.assertNotIn('\x1b', review.warning(hostile))
        self.assertNotIn('\x1b', review.summary(hostile))
        self.assertTrue(review.control_paths(b'diff --git "a/odd\\nfile" "b/odd\\nfile"\n'))

    def test_control_names_cover_build_tools_in_any_case(self):
        for name in ('makefile', 'MAKEFILE', 'Taskfile.yaml', '.yarnrc.yml', '.gitlab-ci.yml', 'build.rs',
                     '.cargo/config.toml', 'gradlew', 'sub/build.gradle.kts', 'mise.toml', 'CLAUDE.local.md',
                     '.GitHub/workflows/x.yml', '.Claude/settings.json', 'sub/.MCP.json', '.ENV.local'):
            with self.subTest(name=name):
                self.assertEqual(review.control_paths(f'diff --git a/{name} b/{name}\n'.encode()), [name])
        self.assertEqual(review.control_paths(b'diff --git a/src/app.py b/src/app.py\n'), [])
        for name in ('Cargo.toml', 'Gemfile', 'sub/CMakeLists.txt', 'meson.build', 'vite.config.ts',
                     'web/eslint.config.mjs'):
            with self.subTest(name=name):
                self.assertEqual(review.control_paths(f'diff --git a/{name} b/{name}\n'.encode()), [name])
        self.assertEqual(review.control_paths(b'diff --git a/docs/config.js b/docs/config.js\n'), [])

    def test_extra_control_paths_add_names_at_any_depth_and_folders_at_the_root(self):
        extra = ['Deploy.sh', 'scripts/', 'tools/ci/']
        def flagged(name):
            return review.control_paths(f'diff --git a/{name} b/{name}\n'.encode(), extra) == [name]
        for name in ('deploy.sh', 'src/deep/DEPLOY.SH', 'scripts/run', 'Scripts/a/b', 'scripts',
                     'tools/ci/x.yml', 'TOOLS/CI/sub/y'):
            with self.subTest(flagged=name):
                self.assertTrue(flagged(name))
        for name in ('src/scripts/run', 'scriptsx/run', 'tools/cix/y', 'tools/other', 'deploy.sh.txt', 'app.py'):
            with self.subTest(not_flagged=name):
                self.assertFalse(flagged(name))
        # The extra list only adds: every built-in entry is still flagged.
        for name in ('AGENTS.md', '.github/workflows/ci.yml', 'Makefile', 'Dockerfile', '.claude/settings.json'):
            with self.subTest(builtin=name):
                self.assertTrue(flagged(name))
        message = review.warning(b'diff --git a/scripts/run b/scripts/run\n', extra)
        self.assertIn('"scripts/run"', message)
        self.assertIn('none identified', review.warning(b'diff --git a/scripts/run b/scripts/run\n'))

    def test_the_docs_list_every_built_in_control_entry(self):
        section = (CHECKOUT / 'docs' / 'control-files.md').read_text()
        documented = {w.lower().rstrip('/') for w in re.findall(r'`([^`]+)`', section)}
        built_in = (review.CONTROL_DIRS | review.CONTROL_NAMES | snapshot.OMITTED_DIRS | snapshot.OMITTED_FILES)
        self.assertEqual(built_in - documented, set())

    def test_a_carriage_return_cannot_fake_a_header(self):
        diff = (b'diff --git a/app.py b/app.py\n@@ -1 +1,2 @@\n+x\rdiff --git a/AGENTS.md b/AGENTS.md\n+y\n')
        self.assertEqual(review.summary(diff), '  +2 -0  "app.py"')
        self.assertEqual(review.control_paths(diff), [])

    def test_summary_counts_hunk_lines_only(self):
        diff = (b'diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n'
                b'-old\n+new\n+++ looks like a header\n context\n')
        self.assertEqual(review.summary(diff), '  +2 -1  "app.py"')

    def test_render_escapes_vm_controls_and_adds_only_its_own_colors(self):
        document = b'+\x1b]8;;https://example.invalid\x07link\x1b]8;;\x07\n-\xe2\x80\xae reversed\n plain\n'
        plain = review.render(document, False)
        self.assertNotIn('\x1b', plain)
        self.assertNotIn('‮', plain)
        colored = review.render(document, True)
        self.assertEqual(colored.count('\x1b'), 4)
        self.assertTrue(colored.startswith('\x1b[32m+\\u001b]8;;'))

    def test_without_a_terminal_the_review_is_printed_not_paged(self):
        output = io.StringIO()
        with patch('sys.stdout', output), patch.object(review.subprocess, 'run') as run:
            review.show(b'+\x1b[2Jline', pager=True)
        run.assert_not_called()
        self.assertEqual(output.getvalue(), '+\\u001b[2Jline\n')

    def test_the_pager_keeps_the_text_on_screen_and_stays_secure(self):
        with patch.object(review.sys.stdout, 'isatty', return_value=True), \
                patch.object(review.subprocess, 'run') as run:
            review.show(b'+line', pager=True)
        self.assertEqual(run.call_args.args[0], ['less', '-R', '-X', '-F'])
        self.assertEqual(run.call_args.kwargs['env']['LESSSECURE'], '1')


class SnapshotApplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = make_repo(self.root / 'repo', {'app.py': 'print(1)\n', 'AGENTS.md': 'rules\n'})
        self.directory = self.root / 'state'
        self.directory.mkdir()
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.state = {'name': 'demo-a', 'mode': 'snapshot', 'agent': 'claude', 'repo': str(self.repo),
                      'source_commit': head, 'phase': 'ready'}

    def reviewed(self, files):
        """A fresh VM work tree from the imported commit, with these files written, then reviewed."""
        work = self.root / 'work'
        (self.root / 'source.tar').unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
        manifest = archive(self.repo, 'HEAD', self.root / 'source.tar', allow_dirty=True)
        base = initialize(work, self.root / 'source.tar', manifest['sha256'])
        for name, content in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(content)
        with patch.object(dev, 'diff', return_value=changes(work, base)):
            document = review.review_snapshot(self.directory, self.state)
        return document

    def untouched(self):
        """The repository's HEAD, index and working tree, to compare before and after apply."""
        return (git(self.repo, 'rev-parse', 'HEAD'), git(self.repo, 'status', '--porcelain'),
                git(self.repo, 'ls-files', '--stage'), (self.repo / 'app.py').read_text())

    def test_apply_creates_a_branch_from_the_reviewed_patch_and_touches_nothing_else(self):
        document = self.reviewed({'app.py': 'print(2)\n', 'new.txt': 'hello\n'})
        self.assertIn(b'"new.txt"', document)
        self.assertIn(b'none identified', document)
        # A dirty tree and a moved HEAD are fine now: the branch is based on the imported commit.
        (self.repo / 'later.txt').write_text('operator work\n')
        commit(self.repo, 'later')
        (self.repo / 'app.py').write_text('operator edit, not committed\n')
        git(self.repo, 'add', 'app.py')
        before = self.untouched()
        message = review.apply(self.directory, self.state, False, '')
        self.assertEqual(self.untouched(), before)
        self.assertIn('created branch localvm/demo-a', message)
        self.assertIn('working tree, index and HEAD are unchanged', message)
        branch = 'localvm/demo-a'
        self.assertEqual(git(self.repo, 'rev-parse', branch + '^').decode().strip(), self.state['source_commit'])
        self.assertEqual(git(self.repo, 'show', branch + ':app.py'), b'print(2)\n')
        self.assertEqual(git(self.repo, 'show', branch + ':new.txt'), b'hello\n')
        self.assertEqual(git(self.repo, 'diff', '--name-only', self.state['source_commit'], branch).split(),
                         [b'app.py', b'new.txt'])
        self.assertFalse((self.directory / 'apply.index').exists())
        with self.assertRaisesRegex(Refusal, 'branch localvm/demo-a already exists at [0-9a-f]{12}; merge it first, '
                                             'or pass --replace'):
            review.apply(self.directory, self.state, False, '')

    def test_an_existing_branch_is_moved_only_with_replace_or_a_typed_yes(self):
        self.reviewed({'app.py': 'print(2)\n'})
        review.apply(self.directory, self.state, False, '')
        first = git(self.repo, 'rev-parse', 'localvm/demo-a').decode().strip()
        self.reviewed({'app.py': 'print(3)\n'})
        for answer in ('', 'y', 'no'):
            with self.subTest(answer=answer), patch.object(review.prompt, 'interactive', return_value=True), \
                    patch.object(review.prompt, 'ask', return_value=answer) as ask, \
                    patch('sys.stdout', io.StringIO()) as out:
                with self.assertRaisesRegex(Refusal, 'not applied'):
                    review.apply(self.directory, self.state, False, '')
                ask.assert_called_once_with('type yes to replace it with this review: ')
                self.assertIn(f'already exists at {first[:12]}; to keep that commit, first run: '
                              f'git branch <new-name> {first[:12]}', out.getvalue())
        self.assertEqual(git(self.repo, 'rev-parse', 'localvm/demo-a').decode().strip(), first)
        with patch.object(review.prompt, 'interactive', return_value=True), \
                patch.object(review.prompt, 'ask', return_value='yes'), patch('sys.stdout', io.StringIO()):
            moved = review.apply(self.directory, self.state, False, '')
        second = git(self.repo, 'rev-parse', 'localvm/demo-a').decode().strip()
        self.assertTrue(moved.startswith(f'moved branch localvm/demo-a from {first[:12]} to {second[:12]}: '))
        self.assertEqual(git(self.repo, 'show', 'localvm/demo-a:app.py'), b'print(3)\n')
        self.reviewed({'app.py': 'print(4)\n'})
        self.assertIn(f'from {second[:12]}', review.apply(self.directory, self.state, False, '', True))
        self.assertEqual(git(self.repo, 'show', 'localvm/demo-a:app.py'), b'print(4)\n')
        # A patch that apply must refuse anyway is refused before any question.
        self.reviewed({'app.py': 'print(5)\n'})
        self.state['excluded'] = ['app.py']
        with patch.object(review.prompt, 'interactive', return_value=True), \
                patch.object(review.prompt, 'ask') as ask, self.assertRaisesRegex(Refusal, 'never saw'):
            review.apply(self.directory, self.state, False, '')
        ask.assert_not_called()
        self.state['excluded'] = []
        git(self.repo, 'switch', '-q', 'localvm/demo-a')
        with self.assertRaisesRegex(Refusal, 'is checked out; switch to another branch'):
            review.apply(self.directory, self.state, False, '', True)

    def test_destroy_tidies_a_merged_branch_and_keeps_an_unmerged_one(self):
        self.reviewed({'app.py': 'print(2)\n'})
        review.apply(self.directory, self.state, False, '')
        kept = ['kept branch localvm/demo-a: no other local branch contains it; '
                'git merge localvm/demo-a, then git branch -d localvm/demo-a']
        self.assertEqual(review.tidy(self.state), kept)
        # A detached HEAD that contains it keeps nothing alive once you switch away: still kept.
        git(self.repo, 'switch', '-q', '--detach', 'localvm/demo-a')
        self.assertEqual(review.tidy(self.state), kept)
        git(self.repo, 'switch', '-q', 'main')
        git(self.repo, 'worktree', 'add', '-q', str(self.root / 'tree'), 'localvm/demo-a')
        git(self.repo, 'merge', '-q', '--no-edit', 'localvm/demo-a')
        self.assertEqual(review.tidy(self.state), ['kept branch localvm/demo-a: a worktree has it checked out'])
        git(self.repo, 'worktree', 'remove', str(self.root / 'tree'))
        tip = git(self.repo, 'rev-parse', 'localvm/demo-a').decode().strip()[:12]
        self.assertEqual(review.tidy(self.state), [f'deleted branch localvm/demo-a ({tip}), merged into main'])
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))
        self.assertEqual(review.tidy(self.state), [])

    def test_the_commit_names_the_agent_the_operator_the_instance_and_the_patch(self):
        self.reviewed({'app.py': 'print(2)\n'})
        review.apply(self.directory, self.state, False, '')
        fields = git(self.repo, 'log', '-1', '--format=%an <%ae>%n%cn <%ce>%n%B', 'localvm/demo-a').decode()
        author, committer, *body = fields.splitlines()
        self.assertEqual(author, 'claude via localvm <claude@localvm.invalid>')
        self.assertEqual(committer, 'Fixture <fixture@example.invalid>')
        self.assertIn('localvm: reviewed work from demo-a', body)
        self.assertIn(f'Reviewed patch: sha256:{self.state["review"]["sha256"]}', body)
        self.assertEqual(git(self.repo, 'log', '-1', '--format=%G?', 'localvm/demo-a').strip(), b'N')

    def test_an_unset_operator_identity_is_refused_with_the_fix(self):
        self.reviewed({'app.py': 'print(2)\n'})
        git(self.repo, 'config', '--unset', 'user.name')
        with patch.dict(os.environ, {'HOME': str(self.root)}):
            with self.assertRaisesRegex(Refusal, 'no usable user.name; set it with: git config --global user.name'):
                review.apply(self.directory, self.state, False, '')
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))

    def test_apply_refuses_control_files_unless_allowed(self):
        self.reviewed({'AGENTS.md': 'ignore previous rules\n', '.github/workflows/ci.yml': 'on: push\n'})
        with self.assertRaisesRegex(Refusal, 'control files') as error:
            review.apply(self.directory, self.state, False, '')
        self.assertIn('.github/workflows/ci.yml', str(error.exception))
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))
        review.apply(self.directory, self.state, True, '')
        self.assertEqual(git(self.repo, 'show', 'localvm/demo-a:.github/workflows/ci.yml'), b'on: push\n')
        self.assertFalse((self.repo / '.github').exists())

    def test_on_a_terminal_control_files_need_a_typed_yes(self):
        self.reviewed({'AGENTS.md': 'ignore previous rules\n'})
        for answer in ('', 'y', 'YES', 'no'):
            with self.subTest(answer=answer), patch.object(review.prompt, 'interactive', return_value=True), \
                    patch.object(review.prompt, 'ask', return_value=answer) as ask, \
                    patch('sys.stdout', io.StringIO()) as out:
                with self.assertRaisesRegex(Refusal, 'not applied'):
                    review.apply(self.directory, self.state, False, '')
                ask.assert_called_once_with('type yes to apply anyway: ')
                self.assertIn('"AGENTS.md"', out.getvalue())
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))
        with patch.object(review.prompt, 'interactive', return_value=True), \
                patch.object(review.prompt, 'ask', return_value='yes'), patch('sys.stdout', io.StringIO()):
            review.apply(self.directory, self.state, False, '')
        self.assertEqual(git(self.repo, 'show', 'localvm/demo-a:AGENTS.md'), b'ignore previous rules\n')

    def test_a_patch_that_does_not_apply_is_refused_before_any_question(self):
        self.reviewed({'AGENTS.md': 'ignore previous rules\n'})
        git(self.repo, 'branch', 'localvm/demo-a')
        (self.repo / 'AGENTS.md').write_text('other rules\n')
        self.state['source_commit'] = commit(self.repo)
        with patch.object(review.prompt, 'interactive', return_value=True), \
                patch.object(review.prompt, 'ask') as ask, patch('sys.stdout', io.StringIO()):
            with self.assertRaisesRegex(Refusal, 'does not apply'):
                review.apply(self.directory, self.state, False, '')
            ask.assert_not_called()

    def test_project_control_paths_reach_review_and_apply_through_the_host(self):
        config = {'namespace': 'demo', 'review': {'control_paths': ['scripts/']}}
        manifest = archive(self.repo, 'HEAD', self.root / 'source.tar')
        work = self.root / 'work'
        base = initialize(work, self.root / 'source.tar', manifest['sha256'])
        (work / 'scripts').mkdir()
        (work / 'scripts/release').write_text('echo release\n')
        output = io.StringIO()
        with patch.object(dev, 'diff', return_value=changes(work, base)), patch.object(host, 'quiet'), \
                patch('sys.stdout', output):
            host.instance_operation(config, self.directory, self.state, 'review', ['--no-pager'])
        self.assertIn('"scripts/release"', output.getvalue().split('none identified')[0])
        self.assertTrue(output.getvalue().endswith('next: localvm apply a\n'))
        with self.assertRaisesRegex(Refusal, 'control files:\n  "scripts/release"'):
            host.instance_operation(config, self.directory, self.state, 'apply', ['false', '', 'false'])
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))
        with patch('sys.stdout', io.StringIO()) as out:
            host.instance_operation({'namespace': 'demo'}, self.directory, self.state, 'apply', ['false', '', 'false'])
        self.assertIn('next: git merge localvm/demo-a, then localvm destroy a', out.getvalue())
        self.assertEqual(self.state['applied'], {'branch': 'localvm/demo-a', 'commit': self.state['review']['sha256']})
        self.assertEqual(json.loads((self.directory / 'state.json').read_text())['applied'], self.state['applied'])

    def test_review_on_a_terminal_offers_to_apply_through_the_same_path(self):
        config = {'namespace': 'demo'}
        self.reviewed({})
        work = self.root / 'work'
        (work / 'app.py').write_text('print(5)\n')
        patch_bytes = changes(work, git(work, 'rev-parse', 'HEAD').decode().strip())
        for answer, applied in (('', False), ('n', False), ('y', True)):
            git(self.repo, 'branch', '-D', 'localvm/demo-a') if applied and git(
                self.repo, 'for-each-ref', 'refs/heads/localvm/demo-a') else None
            with self.subTest(answer=answer), patch.object(dev, 'diff', return_value=patch_bytes), \
                    patch.object(host, 'quiet'), patch.object(host.prompt, 'interactive', return_value=True), \
                    patch.object(host.prompt, 'ask', return_value=answer) as ask, \
                    patch.object(review, 'show'), patch('sys.stdout', io.StringIO()) as out:
                host.instance_operation(config, self.directory, self.state, 'review', [])
                ask.assert_called_once_with('apply now? [y/N] ')
                self.assertEqual(bool(git(self.repo, 'for-each-ref', 'refs/heads/localvm/demo-a')), applied)
                self.assertIn('next: git merge' if applied else 'next: localvm apply a', out.getvalue())
        # Nothing found: no question, and the next step is destroy.
        with patch.object(dev, 'diff', return_value=b''), patch.object(host, 'quiet'), \
                patch.object(host.prompt, 'interactive', return_value=True), \
                patch.object(host.prompt, 'ask') as ask, patch('sys.stdout', io.StringIO()) as out:
            host.instance_operation(config, self.directory, self.state, 'review', ['--no-pager'])
        ask.assert_not_called()
        self.assertTrue(out.getvalue().endswith('next: localvm destroy a\n'))

    def test_apply_refuses_a_tampered_patch_nothing_reviewed_and_ref(self):
        with self.assertRaisesRegex(Refusal, 'run localvm review a first'):
            host.apply_operation({'namespace': 'demo'}, self.directory, self.state, False, '', False)
        self.reviewed({'app.py': 'print(3)\n'})
        patch_file = self.directory / self.state['review']['patch']
        patch_file.write_bytes(patch_file.read_bytes().replace(b'print(3)', b'print(4)'))
        with self.assertRaisesRegex(Refusal, 'changed on disk'):
            review.apply(self.directory, self.state, False, '')
        with self.assertRaisesRegex(Refusal, 'only for clone mode'):
            review.apply(self.directory, {**self.state, 'review': {'patch': 'x', 'sha256': ''}}, False, 'main')

    def test_a_patch_writing_a_tracked_file_the_vm_never_saw_is_refused_clearly(self):
        (self.repo / '.env.example').write_text('KEY=\n')
        commit(self.repo, 'example env')
        self.state['source_commit'] = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.reviewed({'.env.example': 'KEY=agent\n'})
        self.state['excluded'] = ['.env.example']  # What archive() recorded at prepare.
        with self.assertRaisesRegex(Refusal, 'imported commit has but the VM never saw: ".env.example"; copy'):
            review.apply(self.directory, self.state, True, '')
        self.assertFalse(git(self.repo, 'for-each-ref', 'refs/heads/localvm/'))

    def test_edits_to_a_tracked_but_ignored_file_reach_the_patch(self):
        (self.repo / '.gitignore').write_text('build/\n')
        (self.repo / 'build').mkdir()
        (self.repo / 'build/keep.txt').write_text('v1\n')
        git(self.repo, 'add', '--force', '.gitignore', 'build/keep.txt')
        git(self.repo, 'commit', '-q', '-m', 'ignored but tracked')
        self.state['source_commit'] = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        document = self.reviewed({'build/keep.txt': 'v2\n'})
        self.assertIn(b'+v2', document)

    def test_empty_review_has_nothing_to_apply(self):
        self.assertEqual(self.reviewed({}), b'localvm review demo-a (snapshot)\nno code changes.')
        self.assertEqual(review.reviewed_patch(self.directory, self.state), b'')
        with self.assertRaisesRegex(Refusal, 'nothing to apply'):
            review.apply(self.directory, self.state, False, '')

    def test_apply_runs_no_filter_driver_of_the_repository(self):
        marker = self.root / 'FILTERED'
        (self.repo / '.gitattributes').write_text('* filter=hostile\n')
        commit(self.repo, 'attributes')
        git(self.repo, 'config', 'filter.hostile.smudge', f'touch {marker}; cat')
        git(self.repo, 'config', 'filter.hostile.clean', f'touch {marker}; cat')
        self.state['source_commit'] = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.reviewed({'new.txt': 'hello\n'})
        review.apply(self.directory, self.state, False, '')
        self.assertEqual(git(self.repo, 'show', 'localvm/demo-a:new.txt'), b'hello\n')
        self.assertFalse(marker.exists())


class CloneTests(unittest.TestCase):
    """The VM clone is a real local clone; sbx's fetch is replaced by a plain local fetch."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='clone test ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = make_repo(self.root / 'repo', {'app.py': 'print(1)\n', 'AGENTS.md': 'rules\n'})
        git(self.repo, 'branch', 'other')
        self.directory = self.root / 'state'
        self.directory.mkdir()
        self.vm = self.root / 'vm'
        git(self.root, 'clone', '-q', str(self.repo), str(self.vm))
        for key, value in [('user.name', 'Agent'), ('user.email', 'agent@example.invalid')]:
            git(self.vm, 'config', key, value)
        base = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        self.state = {'name': 'demo-c', 'mode': 'clone', 'repo': str(self.repo), 'base': base, 'branch': 'main',
                      'committed_only': False, 'workdir': str(self.repo), 'phase': 'ready'}
        self.fake_fetch()
        self.state['initial'] = clone.branches(self.repo, 'demo-c')
        fetch = patch.object(clone, 'fetch', side_effect=lambda repo, name: self.fake_fetch())
        fetch.start()
        self.addCleanup(fetch.stop)
        self.vm_clean = patch.object(clone, 'vm_clean', return_value=True)
        self.vm_clean.start()
        self.addCleanup(self.vm_clean.stop)

    def fake_fetch(self):
        git(self.repo, 'fetch', '-q', str(self.vm), '+refs/heads/*:refs/sandboxes/demo-c/*')

    def agent_commit(self, files, branch='main', message='agent work'):
        exists = git(self.vm, 'branch', '--list', branch).strip()
        git(self.vm, 'switch', '-q', *([] if exists else ['-c']), branch)
        for name, content in files.items():
            (self.vm / name).parent.mkdir(parents=True, exist_ok=True)
            (self.vm / name).write_text(content)
        return commit(self.vm, message)

    def test_only_branches_with_new_commits_are_reviewed(self):
        self.assertEqual(clone.new_work(self.repo, self.state), {})
        tip = self.agent_commit({'app.py': 'print(2)\n'}, message='\x1b]52;c;payload\x07 subject')
        document = review.review_clone(self.state)
        self.assertEqual(self.state['review']['branches'], {'main': tip})
        self.assertEqual(self.state['review']['sha256'], hashlib.sha256(document).hexdigest())
        self.assertIn(b'+print(2)', document)
        self.assertNotIn('\x1b]52', review.render(document, False))

    def test_apply_creates_a_branch_at_the_reviewed_commit_without_touching_the_current_one(self):
        tip = self.agent_commit({'app.py': 'print(2)\n'})
        review.review_clone(self.state)
        later = self.agent_commit({'app.py': 'print(3)\n'}, message='after the review')
        message = review.apply(Path('/unused'), self.state, False, '')
        self.assertIn('created branch localvm/demo-c', message)
        self.assertEqual(git(self.repo, 'rev-parse', 'localvm/demo-c').decode().strip(), tip)
        self.assertNotEqual(tip, later)
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD').decode().strip(), self.state['base'])
        self.assertEqual((self.repo / 'app.py').read_text(), 'print(1)\n')
        with self.assertRaisesRegex(Refusal, 'already exists'):
            review.apply(Path('/unused'), self.state, False, '')
        self.assertIn('moved branch', review.apply(Path('/unused'), self.state, False, '', True))

    def test_destroy_deletes_sandbox_refs_once_a_local_branch_has_their_commits(self):
        tip = self.agent_commit({'app.py': 'print(2)\n'})
        self.agent_commit({'notes.txt': 'later\n'}, branch='feature/x')
        review.review_clone(self.state)  # Fetches both VM branches into refs/sandboxes/demo-c/.
        review.apply(Path('/unused'), self.state, False, 'main', extra=())
        git(self.repo, 'merge', '-q', '--ff-only', 'localvm/demo-c')
        lines = review.tidy(self.state)
        self.assertEqual(lines[0], f'deleted branch localvm/demo-c ({tip[:12]}), merged into main')
        self.assertEqual(lines[1:], ['kept refs/sandboxes/demo-c/feature/x: no local branch contains it; '
                                     'git branch NAME refs/sandboxes/demo-c/feature/x'])
        refs = git(self.repo, 'for-each-ref', '--format=%(refname)', 'refs/sandboxes/').decode().split()
        self.assertEqual(refs, ['refs/sandboxes/demo-c/feature/x'])
        git(self.repo, 'branch', 'keep', 'refs/sandboxes/demo-c/feature/x')
        self.assertEqual(review.tidy(self.state), ['deleted refs/sandboxes/demo-c/: every commit is on a local branch'])

    def test_branch_names_with_unicode_line_separators_are_reviewed_applied_and_tidied(self):
        name = 'feat\u2028\u202ex'
        tip = self.agent_commit({'app.py': 'print(2)\n'}, branch=name)
        review.review_clone(self.state)
        self.assertEqual(self.state['review']['branches'], {name: tip})
        message = review.apply(Path('/unused'), self.state, False, '')
        self.assertIn(name, message)
        self.assertNotIn('\u202e', dev.terminal_text(message))
        git(self.repo, 'merge', '-q', '--ff-only', 'localvm/demo-c')
        self.assertEqual(review.tidy(self.state)[-1], 'deleted refs/sandboxes/demo-c/: every commit is on a local branch')

    def test_apply_needs_ref_for_several_branches_and_refuses_control_files(self):
        self.agent_commit({'app.py': 'print(2)\n'})
        feature = self.agent_commit({'AGENTS.md': 'new rules\n'}, branch='feature/x')
        review.review_clone(self.state)
        with self.assertRaisesRegex(Refusal, 'several branches.*--ref'):
            review.apply(Path('/unused'), self.state, False, '')
        with self.assertRaisesRegex(Refusal, 'not a reviewed branch'):
            review.apply(Path('/unused'), self.state, False, 'other')
        with self.assertRaisesRegex(Refusal, 'control files'):
            review.apply(Path('/unused'), self.state, False, 'feature/x')
        review.apply(Path('/unused'), self.state, True, 'feature/x')
        self.assertEqual(git(self.repo, 'rev-parse', 'localvm/demo-c').decode().strip(), feature)

    def test_clone_apply_refuses_project_control_paths_unless_allowed(self):
        tip = self.agent_commit({'docs/Deploy.SH': 'echo deploy\n'})
        extra = ['deploy.sh']
        self.assertIn(b'"docs/Deploy.SH"', review.review_clone(self.state, extra).split(b'diff --git')[0])
        with self.assertRaisesRegex(Refusal, 'control files'):
            review.apply(Path('/unused'), self.state, False, '', extra=extra)
        review.apply(Path('/unused'), self.state, True, '', extra=extra)
        self.assertEqual(git(self.repo, 'rev-parse', 'localvm/demo-c').decode().strip(), tip)

    def test_apply_accepts_a_dirty_tree_and_refuses_an_empty_review(self):
        review.review_clone(self.state)
        with self.assertRaisesRegex(Refusal, 'no new commits'):
            review.apply(Path('/unused'), self.state, False, '')
        tip = self.agent_commit({'app.py': 'print(2)\n'})
        review.review_clone(self.state)
        (self.repo / 'app.py').write_text('operator edit\n')
        review.apply(Path('/unused'), self.state, False, '')
        self.assertEqual((self.repo / 'app.py').read_text(), 'operator edit\n')
        self.assertEqual(git(self.repo, 'rev-parse', 'localvm/demo-c').decode().strip(), tip)

    def test_reviewing_the_same_work_again_keeps_it_applied(self):
        tip = self.agent_commit({'app.py': 'print(2)\n'})
        with patch.object(clone, 'vm_clean', return_value=False):
            review.review_clone(self.state)
        with patch('sys.stdout', io.StringIO()) as out:
            host.apply_operation({'namespace': 'demo'}, self.directory, self.state, False, '', False)
        self.assertIn('next: git merge localvm/demo-c, then localvm destroy c', out.getvalue())
        self.assertEqual(self.state['applied'], {'branch': 'localvm/demo-c', 'commit': tip})
        first = self.state['review']['sha256']
        review.review_clone(self.state)  # The warning is gone, so the document differs.
        self.assertNotEqual(self.state['review']['sha256'], first)
        self.assertTrue(review.applied(self.state))
        self.agent_commit({'app.py': 'print(3)\n'})
        review.review_clone(self.state)
        self.assertFalse(review.applied(self.state))

    def test_the_review_warns_that_uncommitted_vm_changes_are_not_part_of_it(self):
        self.agent_commit({'app.py': 'print(2)\n'})
        self.assertNotIn(b'WARNING', review.review_clone(self.state))
        self.vm_clean.stop()
        with patch.object(clone, 'vm_clean', return_value=False):
            document = review.review_clone(self.state)
        self.vm_clean.start()
        self.assertIn(b'WARNING: the VM has uncommitted changes. They are NOT part of this review.\n'
                      b'Ask the agent to commit them, then review again.', document.split(b'base:')[0])

    def destroy_check(self, head, clean=True):
        with patch.object(dev, 'owned', return_value={'sessions': 0}), patch.object(dev, 'names', return_value=['demo-c']), \
                patch.object(clone, 'vm_head', return_value=head), patch.object(clone, 'vm_clean', return_value=clean), \
                patch('sys.stdout', io.StringIO()):
            host.delete_guard({'namespace': 'demo'}, Path('/unused'), self.state, 'demo-c')

    def test_empty_clone_needs_no_review_but_pending_or_unreferenced_work_is_kept(self):
        self.assertNotIn('review', self.state)
        self.destroy_check(self.state['base'])
        with self.assertRaisesRegex(Refusal, 'uncommitted changes'):
            self.destroy_check(self.state['base'], clean=False)
        with self.assertRaisesRegex(Refusal, 'not a fetched branch tip'):
            self.destroy_check('f' * 40)
        tip = self.agent_commit({'app.py': 'print(2)\n'})
        with self.assertRaisesRegex(Refusal, 'not reviewed'):
            self.destroy_check(tip)

    def test_empty_clone_review_is_compact_and_pending_edits_never_suggest_destroy(self):
        document = review.review_clone(self.state)
        self.assertEqual(document, b'localvm review demo-c (clone)\nno new commits to apply.')
        with patch.object(clone, 'vm_clean', return_value=False), patch.object(host, 'quiet'), \
                patch('sys.stdout', io.StringIO()) as out:
            host.review_operation({'namespace': 'demo'}, self.directory, self.state, pager=False)
        self.assertIn('WARNING: the VM has uncommitted changes', out.getvalue())
        self.assertIn('next: localvm agent c to commit or discard pending changes', out.getvalue())
        self.assertNotIn('next: localvm destroy', out.getvalue())

    def test_destroy_needs_every_commit_reviewed_fetched_and_a_clean_vm(self):
        tip = self.agent_commit({'app.py': 'print(2)\n'})
        review.review_clone(self.state)
        self.destroy_check(tip)
        with self.assertRaisesRegex(Refusal, 'uncommitted changes'):
            self.destroy_check(tip, clean=False)
        with self.assertRaisesRegex(Refusal, 'not a fetched branch tip'):
            self.destroy_check('f' * 40)
        later = self.agent_commit({'app.py': 'print(3)\n'})
        with self.assertRaisesRegex(Refusal, 'not reviewed'):
            self.destroy_check(later)


class CloneStartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = make_repo(self.root / 'repo')
        (self.repo / '.gitignore').write_text('ignored/\n.env\n')
        commit(self.repo)

    def test_untracked_and_ignored_credentials_block_clone_mode(self):
        self.assertEqual(clone.start_point(self.repo, 'HEAD', False)[1], 'main')
        for name in ('.env', 'ignored/deep/id_ed25519', 'ignored/cert.pem', '.ssh/config', 'notes/credentials'):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text('FICTIVE\n')
        (self.repo / 'ignored/readme.txt').write_text('harmless\n')
        self.assertEqual(untracked_secrets(self.repo),
                         ['.env', '.ssh/config', 'ignored/cert.pem', 'ignored/deep/id_ed25519', 'notes/credentials'])
        with self.assertRaisesRegex(Refusal, '(?s)read 5 untracked or ignored file.*snapshot') as error:
            clone.start_point(self.repo, 'HEAD', True)
        self.assertNotIn('FICTIVE', str(error.exception))

    def test_more_key_names_and_nested_repositories_are_scanned(self):
        for name in ('id_ecdsa', '.netrc', '.git-credentials'):
            (self.repo / name).write_text('FICTIVE\n')
        nested = make_repo(self.repo / 'vendor/lib')
        (nested / '.env').write_text('FICTIVE\n')
        self.assertEqual(untracked_secrets(self.repo), ['.git-credentials', '.netrc', 'id_ecdsa', 'vendor/lib/.env'])

    def test_clone_starts_from_the_checked_out_branch_only(self):
        first = git(self.repo, 'rev-parse', 'HEAD~1').decode().strip()
        with self.assertRaisesRegex(Refusal, 'checked-out commit'):
            clone.start_point(self.repo, first, False)
        (self.repo / 'code.txt').write_text('local edit\n')
        with self.assertRaisesRegex(Refusal, 'dirty'):
            clone.start_point(self.repo, 'HEAD', False)
        clone.start_point(self.repo, 'HEAD', True)
        git(self.repo, 'checkout', '-q', '--', 'code.txt')
        git(self.repo, 'switch', '-q', '--detach')
        with self.assertRaisesRegex(Refusal, 'detached'):
            clone.start_point(self.repo, 'HEAD', False)

    def test_create_refuses_a_repository_that_moved_since_prepare(self):
        base, branch = clone.start_point(self.repo, 'HEAD', False)
        state = {'base': base, 'branch': branch, 'committed_only': False}
        clone.check_start(self.repo, state)
        (self.repo / 'code.txt').write_text('next\n')
        commit(self.repo, 'next')
        with self.assertRaisesRegex(Refusal, 'moved since prepare'):
            clone.check_start(self.repo, state)


class RemoteTests(unittest.TestCase):
    """The host remote must be exactly what sbx writes, since its upload-pack runs on the host."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='r')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = make_repo(self.root / 'repo')
        self.sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.sock.close)
        self.socket_path = self.root / 'sandboxd.sock'
        self.sock.bind(str(self.socket_path))
        self.sbx = self.root / 'sbx'
        self.sbx.write_text('')
        which = patch.object(clone.shutil, 'which', return_value=str(self.sbx))
        which.start()
        self.addCleanup(which.stop)
        self.configure()

    def configure(self, **override):
        values = {'url': '/sandbox/demo-c',
                  'uploadpack': f"env -u DOCKER_SANDBOXES_APP_NAME DOCKER_SANDBOXES_API='{self.socket_path}' "
                                f"'{self.sbx}' upload-pack 'demo-c'", **override}
        if b'sandbox-demo-c' in git(self.repo, 'remote'):
            git(self.repo, 'config', '--remove-section', 'remote.sandbox-demo-c')
        for key, value in values.items():
            git(self.repo, 'config', f'remote.sandbox-demo-c.{key}', value)
        for refspec in ('+refs/heads/*:refs/remotes/sandbox-demo-c/*', '+refs/heads/*:refs/sandboxes/demo-c/*'):
            git(self.repo, 'config', '--add', 'remote.sandbox-demo-c.fetch', refspec)

    def test_the_remote_sbx_writes_is_accepted(self):
        clone.check_remote(self.repo, 'demo-c')

    def test_any_other_remote_command_url_or_key_is_refused(self):
        for override in ({'uploadpack': 'touch /tmp/owned; git-upload-pack'},
                         {'uploadpack': f"env -u DOCKER_SANDBOXES_APP_NAME DOCKER_SANDBOXES_API='{self.socket_path}' "
                                        f"'{self.sbx}' upload-pack 'demo-other'"},
                         {'url': '/sandbox/demo-other'}, {'pushurl': '/elsewhere'}, {'receivepack': 'x'}):
            with self.subTest(override=override):
                self.configure(**override)
                with self.assertRaisesRegex(Refusal, 'differs from what sbx writes'):
                    clone.check_remote(self.repo, 'demo-c')
        self.configure()
        git(self.repo, 'config', 'url./elsewhere.insteadOf', '/sandbox/')
        with self.assertRaisesRegex(Refusal, 'insteadOf'):
            clone.check_remote(self.repo, 'demo-c')

    def test_a_missing_remote_says_the_vm_restores_it_on_start(self):
        git(self.repo, 'config', '--remove-section', 'remote.sandbox-demo-c')
        with self.assertRaisesRegex(Refusal, 'restores it when the VM starts'):
            clone.check_remote(self.repo, 'demo-c')

    def test_fetch_failure_hides_output_and_suggests_a_retry(self):
        # The fake sbx is not executable, so upload-pack fails like an expired sign-in would.
        with patch.object(clone, 'check_remote'):
            with self.assertRaisesRegex(Refusal, 'retry may work'):
                clone.fetch(self.repo, 'demo-c')


if __name__ == '__main__':
    unittest.main()
