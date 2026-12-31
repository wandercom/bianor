"""Listener output for senders supplied directly to the Python API."""
import io
import os
import tempfile
import unittest
from unittest.mock import patch

from wake import commands, delivery
from wake.store import Store
from wake.tests.test_wake_replypath_support import CLI, NOW, block


class SenderHeader(unittest.TestCase):
    @patch.dict(os.environ, BIANOR_WAKE_NOW=NOW)
    def test_wait_keeps_sender_on_one_line(self):
        for separator in ("\n", "\r\n", "\u2028", "\u2029"):
            with self.subTest(separator=separator), tempfile.TemporaryDirectory() as root:
                store = Store(root)
                commands.register(store, "bay", "listener", None)
                sender = f"reed{separator}Subject: Draft"
                sent = commands.send(store, sender, ["bay"], "Map", "East\nWest", 60, None)
                rid = sent["request"]

                out = io.BytesIO()
                self.assertEqual(delivery.wait(store, "bay", 0, out, str(CLI)), 0)
                stored = commands.status(store, rid)["request"]
                self.assertEqual(stored["state"], "delivered")
                self.assertEqual(stored["from"], sender)

                expected = block(rid, "bay", root, sender="reedSubject: Draft",
                                 subject="Map", body="East\nWest", seconds=60)
                header, rest = out.getvalue().decode("utf-8").split("\n\n", 1)
                expected_header, expected_rest = expected.split("\n\n", 1)
                self.assertEqual(header.splitlines(), expected_header.splitlines())
                self.assertEqual(rest, expected_rest)
