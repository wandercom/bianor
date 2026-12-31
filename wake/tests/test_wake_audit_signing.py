"""Audit a signing failure recorded for the sender without a request id."""
import json
import unittest

import test_wake_audit
from test_wake_contract import at
from wake import lifecycle
from wake.store import Store

WINDOW = (at(0).isoformat(), at(30).isoformat())


class AuditSigning(unittest.TestCase):
    def setUp(self):
        self.fixture = test_wake_audit.Audit()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.issue()

    def record(self, second, kind="signing-failed"):
        with Store(self.fixture.root("a")).transaction() as data:
            data["events"].append(lifecycle.event(at(second), None, kind, "sender"))

    def test_existing_views_and_sent_count_are_unchanged(self):
        before = {cmd: self.fixture.shown(cmd) for cmd in ("threads", "bots", "export")}
        self.record(5)
        for cmd, expected in before.items():
            with self.subTest(command=cmd):
                self.assertEqual(self.fixture.shown(cmd), expected)
        self.assertEqual(self.fixture.audit("count", "sent", *WINDOW, places="a"), "1\n")

    def test_feed_adds_one_failure_without_a_thread(self):
        before = self.fixture.audit("feed", *WINDOW).splitlines()
        self.record(5)
        after = self.fixture.audit("feed", *WINDOW).splitlines()
        self.assertEqual(after[:-1], before)
        failure = json.loads(after[-1])
        self.assertEqual(failure["kind"], "signing-failed")
        self.assertEqual(failure["bot"], "sender@a")
        self.assertIsNone(failure["thread"])
        self.assertIsNone(failure["message"])
        self.assertIs(failure["repeat"], False)

    def test_count_signing_failures_in_the_window(self):
        self.record(5)
        self.record(10)
        for start, end, expected in ((0, 5, 0), (5, 10, 1), (0, 30, 2)):
            with self.subTest(start=start, end=end):
                output = self.fixture.audit("count", "signing-failed", at(start).isoformat(),
                                            at(end).isoformat(), places="a")
                self.assertEqual(output, f"{expected}\n")

    def test_unknown_kind_is_still_refused(self):
        self.record(5, "signing-unknown")
        result = self.fixture.run_audit("threads")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("an event has an unknown kind", json.loads(result.stderr)["message"])
        self.fixture.audit("count", "signing-unknown", *WINDOW, code=2)
