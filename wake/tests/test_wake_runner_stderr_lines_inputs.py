"""Check the child inputs independently of the runner's failure summaries."""
import os
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from checks import runner_stderr_lines as checks


class RunnerStderrInputs(unittest.TestCase):
    def setUp(self):
        self.case = checks.RunnerStderrLines()

    def capture(self, exercise, *results):
        # Run the actual child commands, supplying the summaries expected by
        # the standalone checks so even discarded stderr remains observable.
        children = []
        summaries = iter(results)

        def run(argv, *args):
            child = subprocess.run(argv, capture_output=True, input=b"", timeout=10)
            children.append((child.returncode, child.stderr))
            return next(summaries)

        with patch.object(checks.runner, "run", run):
            exercise()
        return children

    def failures(self, exercise, *reasons):
        results = [(False, "exit status 7" + (": " + r if r else ""))
                   for r in reasons]
        children = self.capture(exercise, *results)
        self.assertEqual([code for code, _ in children], [7] * len(reasons))
        return [stderr for _, stderr in children]

    def test_complete_unterminated_payload(self):
        for message in ("busy!", "busyé", "busy\x00end"):
            with self.subTest(message=message):
                self.assertEqual(
                    self.failures(lambda: self.case.failure(message), "busy"),
                    [message.encode("utf-8")])

    def test_incomplete_utf8_at_eof(self):
        self.assertEqual(
            self.failures(self.case.test_incomplete_utf8_at_eof, "busy\ufffd"),
            [b"busy\xe2"])

    def test_blank_lines(self):
        self.assertEqual(
            self.failures(self.case.test_blank_line, "queue full", "queue full"),
            [b" " * n + b"\nqueue full\n" for n in (8, 4096)])
        self.assertEqual(
            self.failures(self.case.test_multiple_blank_lines, "queue full"),
            [(b" " * 3000 + b"\t\n") * 4 + b"queue full\nlater\n"])
        self.assertEqual(self.failures(self.case.test_whitespace_only, ""),
                         [b" \t\n" * 4000])

    def test_large_blank_prefix(self):
        stderr, = self.failures(self.case.test_large_blank_prefix, "queue full")
        size = 8 * 1024 * 1024
        self.assertEqual(len(stderr), size + len(b"queue full\n"))
        self.assertEqual(stderr.count(b"\n", 0, size), size)
        self.assertEqual(stderr[size:], b"queue full\n")

    def test_multi_read_reasons(self):
        self.assertEqual(self.failures(self.case.test_long_reason, "x" * 200),
                         [b"x" * 9000])
        padded = b"busy" + b" " * 9000
        self.assertEqual(
            self.failures(self.case.test_spaces_at_cap, "busy", "busy" + " " * 196),
            [padded + b"\nlater", padded + b"again"])

    def test_successful_warning(self):
        self.assertEqual(self.capture(self.case.test_success_ignores_stderr,
                                      (True, None)), [(0, b"warning")])

    def test_delay_before_first_read_only(self):
        events = Mock()

        def probe(message):
            os.pread(3, 4096, 0)
            os.pread(3, len(message.encode("utf-8")) - 4096, 4096)
            return False, "exit status 7: " + message.strip()[:200]

        with patch.object(os, "pread", events.read), \
                patch.object(checks.time, "sleep", events.sleep), \
                patch.object(self.case, "failure", side_effect=probe) as failure:
            self.case.test_slow_scan_keeps_reading()
        self.assertEqual(failure.call_args_list, [
            call(" " * 4096 + "later\n"),
            call("busy" + " " * 4092 + "later\n"),
        ])
        self.assertEqual(events.mock_calls, [
            call.sleep(1.05), call.read(3, 4096, 0), call.read(3, 6, 4096),
        ] * 2)

    def test_separator_bytes(self):
        stderr, = self.failures(self.case.test_split_unicode_separator, "busy")
        self.assertEqual(stderr[:4096], b" " * 4095 + b"\xe2")
        self.assertEqual(stderr[4096:], b"\x80\xa8busy\nlater")

    def test_accented_reason_bytes(self):
        stderr, = self.failures(self.case.test_split_utf8_reason, "déjà vu")
        self.assertEqual(stderr[:4096], b" " * 4094 + b"d\xc3")
        self.assertEqual(stderr[4096:], b"\xa9j\xc3\xa0 vu\n")
