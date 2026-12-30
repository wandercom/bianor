"""Inbox refusal rules in docs/ACROSS-MACHINES.md, lines 195–197 and 215–218."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

# Discovery from wake/ needs the package's parent during import.
with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2]), *sys.path]):
    from wake import mailfolder


class InboxRefusals(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mail = Path(folder.name)
        self.inbox = self.mail / "a"
        self.inbox.mkdir()

    def test_unlistable_inbox_is_reported_once_under_node_name(self):
        with patch.object(mailfolder.os, "listdir", side_effect=PermissionError):
            entries = mailfolder.read(self.mail, "a", set())

        self.assertEqual(entries, [("a", "unreadable", None)])

    def test_entry_that_becomes_a_directory_is_refused_before_reading(self):
        entry = self.inbox / "message.json"
        entry.write_bytes(b"{}")
        # Model a replacement between the path check and opening the descriptor.
        with patch.object(mailfolder.os, "fstat", return_value=self.inbox.stat()), \
                patch.object(mailfolder.os, "read", return_value=b"") as read:
            entries = mailfolder.read(self.mail, "a", set())

        read.assert_not_called()
        self.assertEqual(entries, [(entry.name, "not-a-regular-file", None)])
