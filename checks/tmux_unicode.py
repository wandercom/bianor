"""Pane resolution against fabricated tmux list-panes output."""

from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock

ADAPTER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "wake/adapters/tmux-type"))
PLAIN = "%0 0 0 0 0 0 0 plain\n"
UNICODE = "%1 0 0 0 0 0 0 東\u2028西\n"


def resolve(listing, target):
    tmux = Mock()
    tmux.run.return_value = listing
    return ADAPTER["resolve"](tmux, target)


class PaneRecords(unittest.TestCase):
    def test_unrelated_unicode_session(self):
        self.assertEqual(resolve(PLAIN + UNICODE, "%0"), "%0")

    def test_exact_unicode_session(self):
        self.assertEqual(resolve(PLAIN + UNICODE, "東\u2028西:0.0"), "%1")

    def test_absent_target(self):
        with self.assertRaisesRegex(ADAPTER["Refused"], "not exactly one pane .*0 found"):
            resolve(PLAIN + UNICODE, "absent:0.0")

    def test_ordinary_records(self):
        listing = PLAIN + "%2 0 0 0 0 0 0 two words\n"
        self.assertEqual(resolve(listing, "two words:0.0"), "%2")

    def test_blank_record_refused_even_after_match(self):
        for listing in (PLAIN + "\n" + UNICODE, PLAIN + "\n", "\n" + PLAIN):
            with self.subTest(listing=listing), self.assertRaises(ADAPTER["Refused"]):
                resolve(listing, "plain:0.0")
