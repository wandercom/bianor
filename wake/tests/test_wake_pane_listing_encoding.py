"""Exercise both pane lookups with fabricated tmux stdout bytes."""

import io
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/tmux-type"
PREFIX = b"%3 0 0 0 0 0 0 "


class PaneListingEncoding(unittest.TestCase):
    def invoke(self, session, first, second):
        main = runpy.run_path(str(ADAPTER))["main"]
        listings = iter((first, second))
        self.calls = []

        def fake_tmux(command, **kwargs):
            self.assertEqual(command[:3], ["tmux", "-L", "demo"])
            self.calls.append((command[3:], kwargs["input"]))
            output = PREFIX + next(listings) + b"\n" if command[3] == "list-panes" else b""
            return subprocess.CompletedProcess(command, 0, output, b"")

        argv = ["tmux-type", "--socket", "demo", "--target", session + ":0.0"]
        self.stderr = io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(sys, "stderr", self.stderr), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello"))), \
                patch.dict(main.__globals__, take_turn=lambda tmux, pane: None), \
                patch.object(subprocess, "run", fake_tmux):
            return main()

    def assert_refused(self, first, second, lookups):
        self.assertEqual(self.invoke("a\ufffd", first, second), 1)
        self.assertIn("UTF-8", self.stderr.getvalue())
        self.assertEqual([args[0] for args, _ in self.calls], ["list-panes"] * lookups)

    def test_invalid_session_bytes(self):
        self.assert_refused(b"a\xff", b"a\xff", 1)

    def test_truncated_utf8_on_recheck(self):
        self.assert_refused("a\ufffd".encode(), b"a\xef\xbf", 2)

    def assert_delivered(self, session):
        self.assertEqual(self.invoke(session, session.encode(), session.encode()), 0,
                         self.stderr.getvalue())
        self.assertEqual([args[0] for args, _ in self.calls],
                         ["list-panes", "list-panes", "load-buffer", "paste-buffer",
                          "delete-buffer", "send-keys"])
        self.assertEqual(self.calls[2][1], b"hello")
        self.assertEqual(self.calls[3][0][-2:], ["-t", "%3"])
        self.assertEqual(self.calls[-1][0], ["send-keys", "-t", "%3", "Enter"])

    def test_genuine_replacement_character(self):
        self.assert_delivered("a\ufffd")

    def test_plain_session(self):
        self.assert_delivered("plain")
