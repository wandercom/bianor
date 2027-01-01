"""Program-facing feed guarantees from docs/AUDIT.md, The stream."""

import json
import unittest

import test_wake_audit
from test_wake_contract import at


class AuditFeed(unittest.TestCase):
    def setUp(self):
        self.fixture = test_wake_audit.Audit()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.issue()
        self.feed = ("feed", at(0).isoformat(), at(60).isoformat())

    def test_unreadable_root_leaves_stdout_empty(self):
        # Root a has events, but root c is missing.
        output = self.fixture.audit(*self.feed, places="ac", code=1)
        self.assertEqual(output, "")

    def test_every_row_identifies_the_stream_version(self):
        self.fixture.now["a"] = 5
        self.fixture.issue(subject="second")
        lines = self.fixture.audit(*self.feed).splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(json.loads(line)["schema"], "bianor-stream/1")
