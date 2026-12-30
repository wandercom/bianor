"""Exercise tmux-type with simulated pane listings and locking."""
import io
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

ADAPTER = Path(__file__).resolve().parents[1] / "wake/adapters/tmux-type"
LAB = "%7 0 0 0 0 0 0 lab\n"
WEST = "%7 0 0 0 0 0 0 lab-west\n"


class TruncatedListing(unittest.TestCase):
    def invoke(self, *listings):
        main = runpy.run_path(str(ADAPTER))["main"]
        replies = iter(listings)
        self.calls = []

        def run(command, *args, data=None):
            self.calls.append((command, args, data))
            return next(replies) if command == "list-panes" else ""

        argv = ["tmux-type", "--socket", "fake", "--target", "lab:0.0"]
        stdin = io.TextIOWrapper(io.BytesIO(b"hello"))
        stderr = io.StringIO()
        with stdin, patch.multiple(sys, argv=argv, stdin=stdin, stderr=stderr), \
                patch.dict(main.__globals__, Tmux=Mock(return_value=Mock(run=run)),
                           take_turn=Mock(), time=Mock()):
            status = main()
        return status, stderr.getvalue()

    def refused(self, first, second, count, reason):
        status, error = self.invoke(first, second)
        self.assertEqual(status, 1)
        self.assertIn(reason, error)
        self.assertEqual([cmd for cmd, _, _ in self.calls], ["list-panes"] * count)

    def test_truncated_session_prefix(self):
        self.refused(LAB[:-1], WEST, 1, "incomplete")

    def test_truncated_after_lock(self):
        self.refused(LAB, LAB[:-2], 2, "incomplete")

    def test_short_record(self):
        for ending in ("", "\n"):
            with self.subTest(ending=ending):
                self.refused("%7 0 0 0" + ending, WEST, 1, "incomplete")

    def test_longer_session_name(self):
        self.refused(WEST, WEST, 1, "0 found")

    def test_complete_match(self):
        self.assertEqual(self.invoke(LAB, LAB), (0, ""))
        self.assertEqual([cmd for cmd, _, _ in self.calls], [
            "list-panes", "list-panes", "load-buffer", "paste-buffer",
            "delete-buffer", "send-keys"])
        self.assertEqual(self.calls[2][2], b"hello")
        self.assertEqual(self.calls[3][1][-2:], ("-t", "%7"))
        self.assertEqual(self.calls[-1][1], ("-t", "%7", "Enter"))


if __name__ == "__main__":
    unittest.main()
