"""Temporary mail files belong to the attempt that opened them."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wake import envelope, mailfolder


class MailWrites(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mail = Path(folder.name)
        self.east = self.mail / "east"
        self.east.mkdir()
        self.other = self.east / ".other"
        self.other.write_bytes(b"prior")
        self.env = {"id": "sample", "to_node": "east", "body": "x" * 45}
        self.data = envelope.encode(self.env)
        self.assertEqual(len(self.data), 93)

    def files(self):
        self.assertEqual(self.other.read_bytes(), b"prior")
        return set(self.east.iterdir()) - {self.other}

    def successful_write(self):
        self.assertEqual(mailfolder.write(self.mail, [self.env]), ([self.env], {}))
        final = self.east / "sample.json"
        self.assertEqual(self.files(), {final})
        self.assertEqual(final.read_bytes(), self.data)

    def full_disk(self, replace=None):
        fdopen = os.fdopen

        def limited(handle, *args, **kwargs):
            out = fdopen(handle, *args, **kwargs)
            write = out.write

            def partial(data):
                write(data[:6])
                out.flush()
                if replace:
                    replace()
                raise OSError(errno.ENOSPC, "disk full")

            out.write = partial
            return out

        with patch.object(os, "fdopen", limited):
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        self.assertEqual(self.other.read_bytes(), b"prior")

    def test_retry_after_partial_writes(self):
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                self.full_disk()
                self.assertEqual(self.files(), set())
        self.successful_write()

    def test_replacement_survives(self):
        replacement = self.mail / "replacement"
        replacement.write_bytes(b"other writer")

        def swap():
            temporary, = self.files()
            self.assertEqual(temporary.read_bytes(), self.data[:6])
            replacement.replace(temporary)

        self.full_disk(swap)
        survivor, = self.files()
        self.assertEqual(survivor.read_bytes(), b"other writer")

    def test_replacement_directory_survives(self):
        def swap():
            temporary, = self.files()
            temporary.unlink()
            temporary.mkdir()

        self.full_disk(swap)
        survivor, = self.files()
        self.assertTrue(survivor.is_dir())

    def test_temporary_name_collision_preserves_existing_file(self):
        collision = self.east / ".sample.json.01234567"
        collision.write_bytes(b"other writer")
        with patch.object(mailfolder.secrets, "token_hex", return_value="01234567"):
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        self.assertEqual(self.files(), {collision})
        self.assertEqual(collision.read_bytes(), b"other writer")

    def test_cleanup_error_preserves_publication(self):
        lstat = os.lstat
        final = self.east / "sample.json"

        def fail_cleanup(name, **kwargs):
            if str(name).startswith(".sample.json."):
                self.assertEqual(final.read_bytes(), self.data)
                raise OSError(errno.EIO, "cleanup stat failed")
            return lstat(name, **kwargs)

        with patch.object(os, "lstat", fail_cleanup):
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([self.env], {}))
        temporary, = self.files() - {final}
        self.assertTrue(temporary.samefile(final))
        self.assertEqual(final.read_bytes(), self.data)

    def test_fallback_stops_when_temporary_identity_is_unreadable(self):
        lstat = os.lstat

        def fail_cleanup(name, **kwargs):
            if str(name).startswith(".sample.json."):
                raise OSError(errno.EIO, "cleanup stat failed")
            return lstat(name, **kwargs)

        with patch.object(os, "lstat", fail_cleanup):
            self.check_failed_fallback()

    def test_fallback_stops_when_temporary_unlink_fails(self):
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "unlink failed")):
            self.check_failed_fallback()

    def check_failed_fallback(self):
        unsupported = OSError(errno.ENOTSUP, "hard links unsupported")
        with patch.object(os, "link", side_effect=unsupported) as link, \
                patch.object(os, "fstat", wraps=os.fstat) as fstat:
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        self.check_closed(fstat.call_args.args[0])
        temporary, = self.files()
        self.assertEqual(temporary.name, link.call_args.args[0])
        self.assertEqual(temporary.read_bytes(), self.data)

    def test_fallback_reuses_third_descriptor(self):
        real_open, real_close = os.open, os.close
        active = set()

        def limited_open(*args, **kwargs):
            if len(active) >= 3:
                raise OSError(errno.EMFILE, "too many open files")
            handle = real_open(*args, **kwargs)
            active.add(handle)
            return handle

        def close(handle):
            real_close(handle)
            active.discard(handle)

        unsupported = OSError(errno.ENOTSUP, "hard links unsupported")
        with patch.object(os, "link", side_effect=unsupported), \
                patch.object(os, "open", limited_open), patch.object(os, "close", close):
            self.successful_write()
        self.assertFalse(active)

    def test_restrictive_umask(self):
        previous = os.umask(0o177)
        try:
            self.successful_write()
        finally:
            os.umask(previous)

    def test_unknown_identity_closes_handle(self):
        for _ in range(2):
            before = self.files()
            with patch.object(os, "fstat", side_effect=OSError(errno.EIO, "stat failed")) as failed:
                self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
            self.assertLessEqual(len(self.files() - before), 1)
            self.check_closed(failed.call_args.args[0])

    def check_closed(self, handle):
        with self.assertRaises(OSError) as closed:
            os.fstat(handle)
        self.assertEqual(closed.exception.errno, errno.EBADF)
