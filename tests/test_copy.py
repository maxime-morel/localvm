"""Data transfer boundaries, hostile archives, and an in-process fake transport; never sbx."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid
from unittest.mock import patch

from localvm import copying, vm
from localvm.guest import copy_files as files
from localvm.snapshot import Refusal, git
from tests.support import make_repo


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def archive(self, entries):
        path = self.root / 'hostile.tar'
        with tarfile.open(path, 'w') as out:
            for name, kind in entries:
                member = tarfile.TarInfo(name)
                member.type = kind
                if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                    member.linkname = '/tmp/outside'
                member.size = 1 if kind == tarfile.REGTYPE else 0
                out.addfile(member, io.BytesIO(b'x') if member.size else None)
        return path

    def test_directories_files_empty_directories_and_cp_destination_rules(self):
        source = self.root / 'scan'
        (source / 'empty').mkdir(parents=True)
        (source / 'run.json').write_text('{"status":"completed"}')
        archive = self.root / 'copy.tar'
        files.pack(source, archive)
        target = files.unpack(archive, str(self.root / 'new-parent') + '/')
        self.assertEqual(target, self.root / 'new-parent/scan')
        self.assertTrue((target / 'empty').is_dir())
        self.assertEqual((target / 'run.json').read_bytes(), (source / 'run.json').read_bytes())
        renamed = files.unpack(archive, str(self.root / 'renamed'))
        self.assertTrue((renamed / 'run.json').is_file())
        with self.assertRaisesRegex(files.CopyError, 'already exists'):
            files.unpack(archive, str(self.root / 'new-parent'))

    def test_existing_empty_directory_is_not_replaced_during_atomic_install(self):
        source = self.root / 'stage'
        target = self.root / 'existing'
        source.mkdir()
        target.mkdir()
        with self.assertRaisesRegex(files.CopyError, 'already exists'):
            files.rename_new(source, target)
        self.assertTrue(source.is_dir())
        self.assertTrue(target.is_dir())

    def test_hostile_archives_are_rejected_before_creating_destination(self):
        cases = [ [('root', tarfile.DIRTYPE), ('root/link', kind)]
                  for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE)]
        cases += [[('root', tarfile.DIRTYPE), (name, tarfile.REGTYPE)]
                  for name in ('../escape', '/absolute', 'root/../escape', 'root/.git/config',
                               'root/.env', 'root/x\nlog', 'other/file')]
        cases += [[('root', tarfile.DIRTYPE), ('root/x', tarfile.REGTYPE), ('root/x', tarfile.REGTYPE)]]
        for entries in cases:
            with self.subTest(entries=entries), self.assertRaises(files.CopyError):
                files.unpack(self.archive(entries), str(self.root / 'absent/out') + '/')
            self.assertFalse((self.root / 'absent').exists())

    def test_links_and_special_files_in_upload_are_refused_without_following_them(self):
        source = self.root / 'data'
        source.mkdir()
        outside = self.root / 'outside'
        outside.write_bytes(b'private')
        for kind in ('symlink', 'hardlink', 'fifo'):
            with self.subTest(kind=kind):
                path = source / kind
                if kind == 'symlink': path.symlink_to(outside)
                elif kind == 'hardlink': os.link(outside, path)
                else: os.mkfifo(path)
                archive = self.root / (kind + '.tar')
                with self.assertRaises((files.CopyError, OSError)):
                    files.pack(source, archive)
                path.unlink()

    def test_symlink_destination_and_guest_escape_are_refused(self):
        archive = self.archive([('root', tarfile.REGTYPE)])
        (self.root / 'link').symlink_to(self.root / 'elsewhere')
        with self.assertRaisesRegex(files.CopyError, 'symlinks'):
            files.unpack(archive, str(self.root / 'link/new'))
        for path in ('../secret', '/etc/passwd', '.git/config', '.', '/workspace'):
            with self.subTest(path=path), self.assertRaises(files.CopyError):
                files.guest_path(path, '/workspace')
        self.assertEqual(files.guest_path('data/runs/', '/workspace'), '/workspace/data/runs/')

    def test_upload_secret_detection_including_across_a_read_boundary(self):
        for value in (b'sk-' + b'x' * 45, b'x' * (1024**2 - 10) + b' sk-' + b'a' * 50):
            with self.assertRaisesRegex(files.CopyError, 'potential secret'):
                copying.check_upload('scan/raw.txt', io.BytesIO(value))
        for name in ('credentials', '.ssh/id_rsa', 'key.pem'):
            with self.assertRaises(files.CopyError):
                files.safe_name(name)

    def test_size_and_entry_limits_apply_on_upload_and_download(self):
        source = self.root / 'small'
        source.write_bytes(b'123')
        with patch.object(files, 'MAX_BYTES', 2), self.assertRaisesRegex(files.CopyError, '1 GiB'):
            files.pack(source, self.root / 'oversize.tar')
        archive = self.archive([('root', tarfile.DIRTYPE), ('root/x', tarfile.REGTYPE)])
        with patch.object(files, 'MAX_ENTRIES', 1), self.assertRaises(files.CopyError):
            files.unpack(archive, str(self.root / 'out'))
        with patch.object(files, 'MAX_BYTES', 0), self.assertRaises(files.CopyError):
            files.unpack(archive, str(self.root / 'out'))
        self.assertFalse((self.root / 'out').exists())

    def test_streaming_download_is_bounded_without_buffering_the_payload(self):
        path = self.root / 'stream'
        with path.open('wb') as out:
            vm.run([sys.executable, '-c', 'print("data")'], stdout_file=out, output_limit=1024)
        self.assertEqual(path.read_bytes(), b'data\n')
        with path.open('wb') as out, self.assertRaisesRegex(Refusal, 'output exceeds'):
            vm.run([sys.executable, '-c', 'print("x"*100000)'], stdout_file=out, output_limit=16)
        self.assertLessEqual(path.stat().st_size, 16)

    def test_export_cannot_write_source_but_can_add_ignored_data_or_write_outside_git(self):
        repo = make_repo(self.root / 'repo', {'.gitignore': 'data/\n', 'code.txt': 'trusted'})
        config = {'repo': str(repo)}
        copying.export_guard(config, repo / 'data/scan')
        copying.export_guard(config, self.root / 'exports/scan')
        for target in (repo / 'code.txt', repo / 'new-code.py', repo / '.git/hooks/new', repo / '.env'):
            with self.subTest(target=target), self.assertRaises(Refusal):
                copying.export_guard(config, target)
        # An ignored parent cannot hide a tracked file below it.
        (repo / 'data').mkdir()
        (repo / 'data/tracked').write_text('kept')
        git(repo, 'add', '-f', 'data/tracked')
        with self.assertRaises(Refusal):
            copying.export_guard(config, repo / 'data')

    def test_a_new_directory_export_matches_a_directory_only_ignore_pattern(self):
        repo = make_repo(self.root / 'repo', {'.gitignore': 'out/\n', 'code.txt': 'trusted'})
        config = {'repo': str(repo)}
        copying.export_guard(config, repo / 'out', directory=True)
        with self.assertRaisesRegex(Refusal, 'ignored destination'):
            copying.export_guard(config, repo / 'out')

    def test_instance_selection_requires_exactly_one_remote_endpoint(self):
        self.assertEqual(copying.selector('./data', 'vm:data/'), '')
        self.assertEqual(copying.selector('t1:data/run', '../export/'), 't1')
        for source, target in (('a', 'b'), ('vm:a', 't1:b'), ('vm:', 'out')):
            with self.subTest(source=source), self.assertRaises(Refusal):
                copying.selector(source, target)

    def test_round_trip_uses_workspace_paths_and_cleans_all_staging(self):
        work = self.root / 'guest'
        work.mkdir()
        source = self.root / 'scan'
        source.mkdir()
        (source / 'run.json').write_text('{"status":"completed"}')
        state = {'name': 'demo-t1', 'workdir': str(work)}
        staging = []

        def guest(state, *args, **kwargs):
            if args[0] == 'mktemp':
                path = Path('/tmp/localvm-copy-' + uuid.uuid4().hex[:10])
                path.mkdir()
                staging.append(path)
                return str(path).encode()
            if args[0] == 'python3':
                # Execute the staged script: its filename must not shadow stdlib imports.
                result = subprocess.run(args, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout
            elif args[0] == 'rm':
                shutil.rmtree(args[-1])
            return b''

        def sbx(*args, **kwargs):
            if args[0] == 'cp':
                shutil.copyfile(args[1], args[2].split(':', 1)[1])
            elif args[0] == 'exec':
                kwargs['stdout_file'].write(Path(args[-1]).read_bytes())
            else: self.fail(str(args))
            return b''

        with patch.object(vm, 'guest', side_effect=guest), patch.object(vm, 'sbx', side_effect=sbx), \
                patch('sys.stdout', io.StringIO()):
            copying.transfer({}, self.root, state, str(source), 'vm:data/runs/')
            copying.transfer({}, self.root, state, 'vm:data/runs/scan', str(self.root / 'export') + '/')
        self.assertEqual((self.root / 'export/scan/run.json').read_bytes(), (source / 'run.json').read_bytes())
        self.assertTrue(all(not p.exists() for p in staging))
