"""Actual-file contract tests for policy-independent private record IO."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

import review_private_io as private_io


class PrivateIOTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[2] / 'build' / 'review-tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)
        self.directory = self.runtime / 'one' / 'two'
        self.raw = b'{"value":"original"}'

    def write(self, raw=None, limit=1024):
        return private_io.write_private_record(self.runtime, self.directory, self.raw if raw is None else raw, limit)

    def test_boundary_roundtrip_and_identical_reuse_resync_without_replacement(self):
        path = self.write(limit=len(self.raw))
        before = path.stat()
        events = []
        real_fsync = os.fsync
        def fsync(fd):
            events.append('file' if stat.S_ISREG(os.fstat(fd).st_mode) else 'directory')
            return real_fsync(fd)
        with patch.object(private_io.os, 'fsync', side_effect=fsync):
            self.assertEqual(self.write(limit=len(self.raw)), path)
            self.assertEqual(private_io.read_synced_record(path, len(self.raw)), self.raw)
        self.assertGreaterEqual(events.count('file'), 2)
        self.assertEqual(path.stat().st_ino, before.st_ino)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(path.stem, hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(len(list(self.directory.iterdir())), 1)

    def test_empty_record_and_zero_byte_limit(self):
        path = self.write(b'', 0)
        self.assertEqual(private_io.read_synced_record(path, 0), b'')

    def test_large_valid_integer_limit_does_not_become_a_single_read_size(self):
        self.raw = bytes(range(256)) * 513
        for limit in (len(self.raw), sys.maxsize, sys.maxsize + 100):
            with self.subTest(limit=limit):
                path = self.write(limit=limit)
                self.assertEqual(private_io.read_synced_record(path, limit), self.raw)
                self.assertEqual(self.write(limit=limit), path)

    def test_explicit_bounds_fail_before_creating_state(self):
        for limit in (-1, True, None, '10'):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.write(limit=limit)
        with self.assertRaises(ValueError):
            self.write(limit=len(self.raw) - 1)
        with self.assertRaises(ValueError):
            self.write('not bytes')
        self.assertFalse(self.directory.exists())
        path = self.write()
        with self.assertRaises(ValueError):
            private_io.read_synced_record(path, len(self.raw) - 1)
        with self.assertRaises(ValueError):
            private_io.read_synced_record(path, True)

    def test_bytes_subclass_cannot_misreport_the_written_buffer_length(self):
        class MisleadingBytes(bytes):
            def __len__(self):
                return 0
        raw = MisleadingBytes(b'x' * 2048)
        self.assertEqual(len(raw), 0)
        self.assertEqual(memoryview(raw).nbytes, 2048)
        with self.assertRaises(ValueError):
            self.write(raw, 1)
        self.assertFalse(self.directory.exists())

    def test_conflicting_visible_file_is_never_repaired_or_overwritten(self):
        path = self.write()
        path.write_bytes(b'different')
        for operation in (lambda: self.write(), lambda: private_io.read_synced_record(path, 1024)):
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                operation()
            self.assertEqual(path.read_bytes(), b'different')

    def test_directory_entries_are_synced_leaf_to_root(self):
        events = []
        real_sync = private_io.sync_directory
        def sync(path):
            events.append(path)
            return real_sync(path)
        with patch.object(private_io, 'sync_directory', side_effect=sync):
            private_io.ensure_private_directory(self.runtime, self.directory)
        self.assertEqual(events, [self.directory, self.directory.parent, self.runtime])
        if os.name != 'nt':
            self.directory.chmod(0o500)
            try:
                private_io.ensure_private_directory(self.runtime, self.directory)
                self.assertEqual(self.directory.stat().st_mode & 0o777, 0o500)
            finally:
                self.directory.chmod(0o700)
        outside = self.runtime.parent / 'outside-private-io-test'
        with self.assertRaises(ValueError):
            private_io.ensure_private_directory(self.runtime, outside)
        self.assertFalse(outside.exists())

    def test_initial_directory_sync_failure_propagates_before_file_creation(self):
        with patch.object(private_io, 'sync_directory', side_effect=OSError('directory sync unavailable')):
            with self.assertRaisesRegex(OSError, 'directory sync unavailable'):
                self.write()
        self.assertTrue(self.directory.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_file_sync_failure_requires_successful_read_or_write_resync(self):
        real_fsync = os.fsync
        def fail_file(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('file sync unavailable')
            return real_fsync(fd)
        with patch.object(private_io.os, 'fsync', side_effect=fail_file):
            with self.assertRaisesRegex(OSError, 'file sync unavailable'):
                self.write()
        path = next(self.directory.iterdir())
        self.assertEqual(path.read_bytes(), self.raw)
        with patch.object(private_io.os, 'fsync', side_effect=fail_file):
            with self.assertRaisesRegex(OSError, 'file sync unavailable'):
                private_io.read_synced_record(path, 1024)
            with self.assertRaisesRegex(OSError, 'file sync unavailable'):
                self.write()
        self.assertEqual(self.write(), path)
        self.assertEqual(private_io.read_synced_record(path, 1024), self.raw)

    def test_postwrite_directory_sync_failure_is_not_silently_successful(self):
        real_sync = private_io.sync_directory
        def fail_after_file(path):
            if path == self.directory and any(self.directory.iterdir()):
                raise OSError('entry sync unavailable')
            return real_sync(path)
        with patch.object(private_io, 'sync_directory', side_effect=fail_after_file):
            with self.assertRaisesRegex(OSError, 'entry sync unavailable'):
                self.write()
        path = next(self.directory.iterdir())
        with patch.object(private_io, 'sync_directory', side_effect=fail_after_file):
            with self.assertRaisesRegex(OSError, 'entry sync unavailable'):
                private_io.read_synced_record(path, 1024)
        self.assertEqual(self.write(), path)

    def test_nonregular_file_is_rejected(self):
        self.directory.mkdir(parents=True)
        path = self.directory / (hashlib.sha256(self.raw).hexdigest() + '.json')
        path.mkdir()
        with self.assertRaises((OSError, ValueError)):
            private_io.read_synced_record(path, 1024)
        with self.assertRaises((OSError, ValueError)):
            self.write()
        self.assertTrue(path.is_dir())

    @unittest.skipIf(os.name == 'nt', 'POSIX restrictive umask and owner permissions')
    def test_restrictive_umask_still_allows_written_record_read_and_reuse(self):
        for mask in (0o200, 0o777):
            for preexisting in (False, True):
                with self.subTest(mask=mask, preexisting=preexisting):
                    self.directory = self.runtime / str(mask) / str(preexisting)
                    if preexisting:
                        private_io.ensure_private_directory(self.runtime, self.directory)
                    previous = os.umask(mask)
                    try:
                        control = self.runtime / ('masked-mode-control-' + str(mask) + str(preexisting))
                        fd = os.open(control, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        os.close(fd)
                        self.assertEqual(control.stat().st_mode & 0o777, 0o600 & ~mask)
                        path = self.write()
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
                        self.assertEqual(self.directory.parent.stat().st_mode & 0o777, 0o700)
                        self.assertEqual(private_io.read_synced_record(path, 1024), self.raw)
                        self.assertEqual(self.write(), path)
                    finally:
                        os.umask(previous)

    @unittest.skipIf(os.name == 'nt', 'POSIX owner mode and directory fsync contract')
    def test_owner_private_modes_and_directory_descriptor_validation(self):
        path = self.write()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        path.chmod(0o640)
        with self.assertRaisesRegex(ValueError, 'owner-private'):
            private_io.read_synced_record(path, 1024)
        with self.assertRaises((OSError, ValueError)):
            private_io.sync_directory(path)

    @unittest.skipIf(os.name == 'nt', 'POSIX real symlinks without Windows privilege requirements')
    def test_symlink_records_and_directory_escape_preserve_target(self):
        outside = self.runtime / 'victim'
        outside.write_bytes(b'unchanged')
        self.directory.mkdir(parents=True)
        path = self.directory / (hashlib.sha256(self.raw).hexdigest() + '.json')
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.write()
        with self.assertRaises(ValueError):
            private_io.read_synced_record(path, 1024)
        self.assertEqual(outside.read_bytes(), b'unchanged')
        link = self.runtime / 'linked'
        link.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(ValueError):
            private_io.ensure_private_directory(self.runtime, link / 'child')
        self.assertFalse((self.directory / 'child').exists())


if __name__ == '__main__':
    unittest.main()
