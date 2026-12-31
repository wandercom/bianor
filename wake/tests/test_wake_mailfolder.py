"""Temporary mail files belong to the attempt that opened them."""
import errno
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from wake import carry, cli, commands, envelope, mailfolder
from wake.store import Store


class MailWrites(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mail = Path(folder.name)
        self.east = self.mail / "east"
        self.east.mkdir()
        self.other = self.east / ".other"
        self.other.write_bytes(b"prior")
        self.other_stat = self.other.lstat()
        self.env = {"id": "sample", "to_node": "east", "body": "x" * 45}
        self.data = envelope.encode(self.env)
        self.assertEqual(len(self.data), 93)

    def files(self):
        self.assertTrue(os.path.samestat(self.other_stat, self.other.lstat()))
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

    def test_six_byte_file_limit(self):
        # Confine the kernel's file-size limit to a child writing into this fixture.
        limited = """
import resource, signal, sys
from wake import envelope, mailfolder
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (6, 6))
result = mailfolder.write(sys.argv[1], [envelope.decode(sys.stdin.buffer.read())])
if result != ([], {"east": "unwritable"}):
    sys.exit(repr(result))
"""
        writer = subprocess.run([sys.executable, "-B", "-c", limited, self.mail],
                                cwd=Path(__file__).resolve().parents[2], input=self.data,
                                capture_output=True, timeout=10)
        self.assertEqual(writer.returncode, 0, writer.stderr)
        self.assertEqual(self.files(), set())
        self.successful_write()

    def test_sync_failure_removes_temporary_file(self):
        with patch.object(os, "fsync", side_effect=OSError(errno.EIO, "sync failed")) as sync:
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        self.check_closed(sync.call_args.args[0])
        self.assertEqual(self.files(), set())
        self.successful_write()

    def interrupted_sync(self):
        with patch.object(os, "fsync", side_effect=KeyboardInterrupt) as sync:
            with self.assertRaises(KeyboardInterrupt):
                mailfolder.write(self.mail, [self.env])
        self.check_closed(sync.call_args.args[0])

    def test_interrupted_sync_cleans_up_and_propagates(self):
        self.interrupted_sync()
        self.assertEqual(self.files(), set())
        self.successful_write()

    def delayed_close_error(self):
        close = os.close

        def delayed_error(handle):
            is_file = stat.S_ISREG(os.fstat(handle).st_mode)
            close(handle)
            if is_file:
                raise OSError(errno.EIO, "delayed write error")

        return patch.object(os, "close", delayed_error)

    def test_interrupted_sync_with_close_error(self):
        with self.delayed_close_error():
            self.interrupted_sync()
        self.assertEqual(self.files(), set())

    def test_interrupted_sync_with_unreadable_temporary_identity(self):
        lstat = os.lstat
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                before = self.files()
                checks = []

                def fail_lookup(name, **kwargs):
                    if str(name).startswith(".sample.json."):
                        checks.append(name)
                        if len(checks) == fail_at:
                            raise OSError(errno.EIO, "identity unavailable")
                    return lstat(name, **kwargs)

                with patch.object(os, "lstat", fail_lookup):
                    self.interrupted_sync()
                self.assertEqual(len(checks), fail_at)
                self.assertEqual(self.files(), before | {self.east / checks[-1]})

    def test_close_failure_before_publication(self):
        env = envelope.answer(envelope.ACK, "west", "east", "sample", 1, "Bot",
                              "2030-01-01T00:00:00Z")
        final = self.east / (env["id"] + ".json")
        with self.delayed_close_error(), patch.object(os, "link", wraps=os.link) as link:
            self.assertEqual(mailfolder.write(self.mail, [env]), ([], {"east": "unwritable"}))
        link.assert_not_called()
        self.assertEqual(mailfolder.read(self.mail, "east", set()), [])
        self.assertEqual(self.files(), set())
        self.assertEqual(mailfolder.write(self.mail, [env]), ([env], {}))
        self.assertEqual(self.files(), {final})
        self.assertEqual(mailfolder.read(self.mail, "east", set()), [(final.name, None, env)])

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

    def test_replacement_during_close_survives(self):
        replacement = self.mail / "replacement"
        replacement.write_bytes(b"other writer")
        temporary = self.east / ".sample.json.01234567"
        close = os.close

        def close_then_swap(handle):
            is_file = stat.S_ISREG(os.fstat(handle).st_mode)
            close(handle)
            if is_file:
                replacement.replace(temporary)

        with patch.object(mailfolder.secrets, "token_hex", return_value="01234567"), \
                patch.object(os, "close", close_then_swap):
            self.full_disk()
        self.assertEqual(self.files(), {temporary})
        self.assertEqual(temporary.read_bytes(), b"other writer")

    def test_replacement_directory_survives(self):
        def swap():
            temporary, = self.files()
            temporary.unlink()
            temporary.mkdir()

        self.full_disk(swap)
        survivor, = self.files()
        self.assertTrue(survivor.is_dir())

    def test_link_refused_for_replacement_directory(self):
        original = self.mail / "moved"

        def refuse_link(source, destination, **kwargs):
            temporary = self.east / source
            temporary.rename(original)
            temporary.mkdir()
            raise PermissionError(errno.EPERM, "cannot link a directory")

        with patch.object(os, "link", refuse_link), \
                patch.object(os, "unlink", wraps=os.unlink) as unlink:
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        unlink.assert_not_called()
        survivor, = self.files()
        self.assertTrue(survivor.is_dir())
        self.assertEqual(original.read_bytes(), self.data)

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

        with patch.object(os, "lstat", fail_cleanup), \
                patch.object(os, "unlink", wraps=os.unlink) as unlink:
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        unlink.assert_not_called()
        temporary, = self.files() - {final}
        self.assertTrue(temporary.samefile(final))
        self.assertEqual(final.read_bytes(), self.data)
        # The next pass recognizes the published file without rewriting it.
        self.assertEqual(mailfolder.write(self.mail, [self.env]), ([self.env], {}))
        self.assertEqual(self.files(), {temporary, final})
        self.assertTrue(temporary.samefile(final))

    def pending_request(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        store = Store(root.name)
        commands.node(store, "west")
        commands.peer(store, "east", True)
        sent = commands.send(store, "Sender", ["Bot@east"], "Review", "Sample", 600, None)
        return store, envelope.name("west", sent["request"], 1, envelope.REQUEST)

    def check_delivered_once(self, store, key):
        (name, reason, env), = mailfolder.read(self.mail, "east", set())
        self.assertEqual((name, reason), (key + ".json", None))
        self.assertEqual(env["body"], "Sample")
        self.assertEqual((self.east / name).read_bytes(), envelope.encode(env))
        with store.transaction() as state:
            carried = [e["detail"] for e in state["events"] if e["kind"] == "carried"]
        self.assertEqual(carried, [key])

    def test_directory_search_denied_after_publication(self):
        store, key = self.pending_request()
        final = self.east / (key + ".json")

        def deny_after_link(operation):
            def checked(name, **kwargs):
                if str(name).startswith("." + final.name + ".") and final.exists():
                    raise PermissionError(errno.EACCES, "directory search denied")
                return operation(name, **kwargs)
            return checked

        with patch.object(os, "lstat", deny_after_link(os.lstat)), \
                patch.object(os, "unlink", deny_after_link(os.unlink)):
            first = carry.once(store, self.mail, False)
        self.assertEqual(first["written"], [])
        self.assertEqual(first["unwritten"], [{"node": "east", "reason": "unwritable"}])
        temporary, = self.files() - {final}
        self.assertTrue(temporary.samefile(final))
        self.assertEqual(carry.once(store, self.mail, False)["written"], [key])
        self.assertEqual(carry.once(store, self.mail, False)["written"], [])
        self.assertEqual(self.files(), {temporary, final})
        self.assertTrue(temporary.samefile(final))
        self.check_delivered_once(store, key)

    def test_fallback_on_share_that_refuses_unlink_while_open(self):
        store, key = self.pending_request()
        real_open, unlink = os.open, os.unlink
        handles = {}

        def track_open(name, *args, **kwargs):
            handle = real_open(name, *args, **kwargs)
            if str(name).startswith("." + key + ".json."):
                handles[name] = handle
            return handle

        def unlink_closed(name, **kwargs):
            if name not in handles:
                return unlink(name, **kwargs)
            try:
                current = os.fstat(handles[name])
            except OSError as exc:
                self.assertEqual(exc.errno, errno.EBADF)
            else:
                if os.path.samestat(current, os.lstat(name, **kwargs)):
                    raise PermissionError(errno.EACCES, "file still open")
            unlink(name, **kwargs)

        unsupported = OSError(errno.ENOTSUP, "hard links unsupported")
        with patch.object(os, "open", track_open), \
                patch.object(os, "link", side_effect=unsupported) as link, \
                patch.object(os, "unlink", unlink_closed):
            results = [carry.once(store, self.mail, False) for _ in range(3)]
        self.assertEqual([r["written"] for r in results], [[key], [], []])
        self.assertEqual([r["unwritten"] for r in results], [[], [], []])
        link.assert_called_once()
        self.assertIn(link.call_args.args[0], handles)
        self.assertEqual(self.files(), {self.east / (key + ".json")})
        self.check_delivered_once(store, key)

    def test_fallback_stops_when_temporary_identity_is_unreadable(self):
        lstat = os.lstat

        def fail_cleanup(name, **kwargs):
            if str(name).startswith(".sample.json."):
                raise OSError(errno.EIO, "cleanup stat failed")
            return lstat(name, **kwargs)

        with patch.object(os, "lstat", fail_cleanup):
            self.check_fallback_reports_unwritable()

    def test_fallback_publishes_when_temporary_unlink_fails(self):
        with patch.object(os, "unlink", side_effect=OSError(errno.EIO, "unlink failed")):
            self.check_fallback_reports_unwritable(published=True)

    def check_fallback_reports_unwritable(self, published=False):
        unsupported = OSError(errno.ENOTSUP, "hard links unsupported")
        with patch.object(os, "link", side_effect=unsupported) as link, \
                patch.object(os, "fstat", wraps=os.fstat) as fstat:
            self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
        self.check_closed(fstat.call_args.args[0])
        final = self.east / "sample.json"
        files = self.files()
        temporary, = files - {final}
        self.assertEqual(temporary.name, link.call_args.args[0])
        self.assertEqual(temporary.read_bytes(), self.data)
        self.assertEqual(final in files, published)
        if published:
            self.assertEqual(final.read_bytes(), self.data)
            self.assertFalse(temporary.samefile(final))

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
            self.assertEqual(stat.S_IMODE((self.east / "sample.json").stat().st_mode), 0o600)
        finally:
            os.umask(previous)

    def test_unknown_identity_closes_handle(self):
        for _ in range(2):
            before = self.files()
            with patch.object(os, "fstat", side_effect=OSError(errno.EIO, "stat failed")) as failed:
                self.assertEqual(mailfolder.write(self.mail, [self.env]), ([], {"east": "unwritable"}))
            self.check_closed(failed.call_args.args[0])
            after = self.files()
            self.assertTrue(before <= after)
            self.assertLessEqual(len(after - before), 1)
            for leftover in after - before:
                self.assertTrue(leftover.name.startswith(".sample.json."))
                self.assertEqual(leftover.read_bytes(), b"")
        self.assertEqual(mailfolder.write(self.mail, [self.env]), ([self.env], {}))
        final = self.east / "sample.json"
        self.assertEqual(self.files(), after | {final})
        self.assertEqual(final.read_bytes(), self.data)

    def check_closed(self, handle):
        with self.assertRaises(OSError) as closed:
            os.fstat(handle)
        self.assertEqual(closed.exception.errno, errno.EBADF)

    def test_fallback_on_share_allowing_creation_but_not_deletion(self):
        self.check_fallback_with_failed_deletion(errno.EPERM, errno.EPERM)

    def test_fallback_on_share_without_link_or_unlink(self):
        self.check_fallback_with_failed_deletion(errno.ENOSYS, errno.ENOSYS)

    def test_fallback_when_unlink_returns_enotsup(self):
        self.check_fallback_with_failed_deletion(errno.ENOTSUP, errno.ENOTSUP)

    def test_fallback_when_unlink_returns_eopnotsupp(self):
        self.check_fallback_with_failed_deletion(errno.ENOTSUP, errno.EOPNOTSUPP)

    def test_fallback_with_busy_temporary_file(self):
        self.check_fallback_with_failed_deletion(errno.ENOTSUP, errno.EBUSY)

    def test_fallback_when_unlink_reports_io_error(self):
        self.check_fallback_with_failed_deletion(errno.ENOTSUP, errno.EIO)

    def check_fallback_with_failed_deletion(self, link_errno, unlink_errno):
        store, key = self.pending_request()
        final = self.east / (key + ".json")
        unlink = os.unlink

        def deny_deletion(name, **kwargs):
            if str(name).startswith("." + final.name + "."):
                raise OSError(unlink_errno, "cannot delete temporary file")
            return unlink(name, **kwargs)

        with patch.object(os, "link", side_effect=OSError(link_errno, "no links")) as link, \
                patch.object(os, "unlink", deny_deletion):
            first = carry.once(store, self.mail, False)
            temporary = self.east / link.call_args.args[0]
            self.assertEqual(self.files(), {temporary, final})
            self.assertFalse(temporary.samefile(final))
            self.assertEqual(temporary.read_bytes(), final.read_bytes())
            results = [first] + [carry.once(store, self.mail, False) for _ in range(2)]
        self.assertEqual([r["written"] for r in results], [[], [key], []])
        self.assertEqual([r["unwritten"] for r in results],
                         [[{"node": "east", "reason": "unwritable"}], [], []])
        link.assert_called_once()
        self.assertEqual(self.files(), {temporary, final})
        self.check_delivered_once(store, key)

    def test_replacement_symlink_to_original_survives(self):
        original = self.mail / "original"

        def swap():
            temporary, = self.files()
            temporary.rename(original)
            temporary.symlink_to(original)

        self.full_disk(swap)
        survivor, = self.files()
        self.assertTrue(survivor.is_symlink())
        self.assertTrue(survivor.samefile(original))
        self.assertEqual(original.read_bytes(), self.data[:6])

    def test_fallback_stops_when_identity_recheck_is_denied(self):
        lstat = os.lstat
        checked = False

        def deny_recheck(name, **kwargs):
            nonlocal checked
            if str(name).startswith(".sample.json."):
                if checked:
                    raise PermissionError(errno.EACCES, "directory search denied")
                checked = True
            return lstat(name, **kwargs)

        with patch.object(os, "lstat", deny_recheck), \
                patch.object(os, "unlink", wraps=os.unlink) as unlink:
            self.check_fallback_reports_unwritable()
        unlink.assert_not_called()

    def test_unlink_error_preserves_interrupt_during_sync(self):
        store, key = self.pending_request()
        commands.peer(store, "north", True)
        sent = commands.send(store, "Sender", ["Bot@north"], "Review", "Second", 600, None)
        north_key = envelope.name("west", sent["request"], 1, envelope.REQUEST)
        prefix = "." + key + ".json."
        fsync, unlink = os.fsync, os.unlink

        def interrupt_east(handle):
            if any(os.path.samestat(os.fstat(handle), path.lstat())
                   for path in self.east.glob(prefix + "*")):
                raise KeyboardInterrupt
            fsync(handle)

        def fail_cleanup(name, **kwargs):
            if str(name).startswith(prefix):
                raise OSError(errno.EIO, "unlink failed")
            return unlink(name, **kwargs)

        with patch.object(os, "fsync", interrupt_east), \
                patch.object(os, "unlink", fail_cleanup), \
                patch.object(sys, "stdout", io.StringIO()) as out:
            code = cli.main(["--root", store.root, "carry", "--mail", str(self.mail)])
        self.assertEqual(code, 130)
        self.assertEqual(out.getvalue(), "")
        self.assertFalse((self.mail / "north").exists())
        temporary, = self.files()
        self.assertTrue(temporary.name.startswith(prefix))
        self.assertCountEqual(carry.once(store, self.mail, False)["written"], [key, north_key])
