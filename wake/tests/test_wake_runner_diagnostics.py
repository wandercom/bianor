"""Exact failure details returned by wake commands."""

import os
import signal
import sys
import unittest

from wake import runner


class RunnerDiagnostics(unittest.TestCase):
    def run_child(self, source):
        return runner.run([sys.executable, "-c", source], stdin_text="",
                          request_id="test-request", program=sys.executable,
                          root=os.getcwd())

    def fail_with_stderr(self, message):
        return self.run_child(
            "import sys; sys.stderr.write(%r); sys.exit(7)" % message)

    def test_silent_exit(self):
        self.assertEqual(self.run_child("raise SystemExit(7)"),
                         (False, "exit status 7"))

    def test_sigterm(self):
        result = self.run_child(
            "import os, signal; os.kill(os.getpid(), signal.SIGTERM)")
        self.assertEqual(result, (False, "killed by signal %d" % signal.SIGTERM))

    def test_first_nonempty_line_is_trimmed(self):
        result = self.fail_with_stderr("\n  \t\n  missing input \t\nmore details\n")
        self.assertEqual(result, (False, "exit status 7: missing input"))

    def test_reason_removes_embedded_control_character(self):
        self.assertEqual(self.fail_with_stderr("a\x07b"),
                         (False, "exit status 7: ab"))

    def test_reason_length_limit(self):
        reason = "a" * 199 + "b"
        for message in (reason, reason + "c"):
            with self.subTest(length=len(message)):
                result = self.fail_with_stderr("\n\n" + message + "\n")
                self.assertEqual(result, (False, "exit status 7: " + reason))
