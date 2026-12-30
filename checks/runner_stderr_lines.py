"""Failure details from child stderr spanning several reads."""
import os
import sys
import unittest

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
