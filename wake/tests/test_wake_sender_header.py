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
                actual = out.getvalue().decode("utf-8")
                header = actual.partition("\n\n")[0]
                expected_header = expected.partition("\n\n")[0]
                self.assertEqual(header.splitlines(), expected_header.splitlines())
                self.assertEqual(actual, expected)

    @patch.dict(os.environ, BIANOR_WAKE_NOW=NOW)
    def test_wait_delivers_numeric_sender_alongside_text_sender(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            commands.register(store, "bay", "listener", None)
            first = commands.send(store, 42, ["bay"], "Map", "East\nWest", 60, None)
            second = commands.send(store, "reed", ["bay"], "Route", "North", 60, None)

            out = io.BytesIO()
            self.assertEqual(delivery.wait(store, "bay", 0, out, str(CLI)), 0)
            expected = [
                block(first["request"], "bay", root, sender="42",
                      subject="Map", body="East\nWest", seconds=60),
                block(second["request"], "bay", root, sender="reed",
                      subject="Route", body="North", seconds=60),
            ]
            self.assertEqual(out.getvalue().decode("utf-8"), "\n".join(expected))
            for sent, sender in ((first, 42), (second, "reed")):
                stored = commands.status(store, sent["request"])["request"]
                self.assertEqual(stored["state"], "delivered")
                self.assertEqual(stored["from"], sender)
