"""Failure details from child stderr spanning several reads."""
import os
import sys
import time
import unittest
from unittest.mock import patch

from wake import runner


class RunnerStderrLines(unittest.TestCase):
    def failure(self, message):
        source = "import sys; sys.stderr.buffer.write(%r); sys.exit(7)" % message.encode()
        return runner.run([sys.executable, "-c", source], "", "test-request",
                          sys.executable, os.getcwd())

    def test_blank_line(self):
        for length in (8, 4096):
            with self.subTest(length=length):
                self.assertEqual(self.failure(" " * length + "\nqueue full\n"),
                                 (False, "exit status 7: queue full"))

    def test_multiple_blank_lines(self):
        blanks = (" " * 3000 + "\t\n") * 4
        self.assertEqual(self.failure(blanks + "queue full\nlater\n"),
                         (False, "exit status 7: queue full"))

    def test_whitespace_only(self):
        self.assertEqual(self.failure(" \t\n" * 4000), (False, "exit status 7"))

    def test_slow_scan_keeps_reading(self):
        pread = os.pread

        def slow_first_read(fd, count, offset):
            if offset == 0:
                time.sleep(1.05)
            return pread(fd, count, offset)

        with patch.object(os, "pread", slow_first_read):
            for prefix in ("", "busy"):
                with self.subTest(prefix=prefix):
                    message = prefix.ljust(4096) + "later\n"
                    expected = message.strip()[:200]
                    self.assertEqual(self.failure(message),
                                     (False, "exit status 7: " + expected))

    def test_large_blank_prefix(self):
        source = r"import sys; sys.stderr.write('\n' * (8 * 1024 * 1024) + 'queue full\n'); sys.exit(7)"
        self.assertEqual(runner.run([sys.executable, "-c", source], "", "test-request",
                                    sys.executable, os.getcwd()),
                         (False, "exit status 7: queue full"))

    def test_success_ignores_stderr(self):
        source = "import sys; sys.stderr.write('warning')"
        self.assertEqual(runner.run([sys.executable, "-c", source], "", "test-request",
                                    sys.executable, os.getcwd()), (True, None))

    def test_incomplete_utf8_at_eof(self):
        source = r"import sys; sys.stderr.buffer.write(b'busy\xe2'); sys.exit(7)"
        self.assertEqual(runner.run([sys.executable, "-c", source], "", "test-request",
                                    sys.executable, os.getcwd()),
                         (False, "exit status 7: busy\ufffd"))

    def test_long_reason(self):
        self.assertEqual(self.failure("x" * 9000),
                         (False, "exit status 7: " + "x" * 200))

    def test_spaces_at_cap(self):
        padded = "busy" + " " * 9000
        self.assertEqual(self.failure(padded + "\nlater"),
                         (False, "exit status 7: busy"))
        self.assertEqual(self.failure(padded + "again"),
                         (False, "exit status 7: " + padded[:200]))

    def test_split_unicode_separator(self):
        self.assertEqual(self.failure(" " * 4095 + "\u2028busy\nlater"),
                         (False, "exit status 7: busy"))

    def test_split_utf8_reason(self):
        self.assertEqual(self.failure(" " * 4094 + "déjà vu\n"),
                         (False, "exit status 7: déjà vu"))


if __name__ == "__main__":
    unittest.main()
