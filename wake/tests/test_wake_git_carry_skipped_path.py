"""A file written locally can still fail Git carry's presence check."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wake import carry, clock, commands, envelope, exchange, gitmail, mailfolder
from wake.store import Store


@patch.dict(os.environ, BIANOR_WAKE_NOW="2030-01-01T00:00:00Z")
class GitCarrySkippedPath(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.store = Store(Path(home.name) / "root")
        self.mail = Path(home.name) / "mail"
        self.mail.mkdir()
        commands.node(self.store, "quay")
        for node in ("reef", "bank"):
            commands.peer(self.store, node, True)

    def send(self, node, subject="map"):
        sent = commands.send(self.store, "sender", ["fin@" + node], subject, "review", 300, None)
        self.assertFalse(sent["duplicate"])

    def due(self):
        with self.store.transaction() as data:
            return exchange.due(data, clock.now())

    def carried(self):
        return [(e["request"], e["detail"]) for e in commands.log(self.store, None)["events"]
                if e["kind"] == "carried"]

    def fail_probe(self, target):
        present = mailfolder.present

        def probe(directory, env):
            found = present(directory, env)
            if found and env["id"] == target["id"]:
                return False
            return found

        return patch.object(mailfolder, "present", probe)

    def git_pass(self, *expected):
        # On retry Git can see the same unchanged path before and after the pull.
        committed = set()
        with patch.object(gitmail, "Git", autospec=True) as git:
            git.return_value.commit.side_effect = committed.update
            result = carry._pass(self.store, self.mail, use_git=True)
        self.assertTrue(result["ok"])
        git.return_value.push.assert_called_once_with()
        self.assertEqual(committed, {mailfolder.path(env) for env in expected})
        return result

    def test_retry_only_the_unconfirmed_destination(self):
        self.send("reef")
        self.send("bank")
        reef, bank = self.due()
        with self.fail_probe(reef):
            first = self.git_pass(bank)
        for env in (reef, bank):
            self.assertEqual((self.mail / mailfolder.path(env)).read_bytes(), envelope.encode(env))
        self.assertEqual(first["written"], [bank["id"]])
        self.assertEqual(first["unwritten"], [{"node": "reef", "reason": "unwritable"}])
        self.assertEqual(self.carried(), [(bank["request"], bank["id"])])
        self.assertEqual(self.due(), [reef])

        retry = self.git_pass(reef)
        self.assertEqual(retry["written"], [reef["id"]])
        self.assertEqual(retry["unwritten"], [])
        self.assertEqual(self.due(), [])
        events = [(bank["request"], bank["id"]), (reef["request"], reef["id"])]
        self.assertEqual(self.carried(), events)

        idle = self.git_pass()
        self.assertEqual(idle["written"], [])
        self.assertEqual(idle["unwritten"], [])
        self.assertEqual(self.carried(), events)

    def test_one_failed_probe_defers_the_whole_destination(self):
        self.send("reef", "map")
        self.send("reef", "compass")
        due = self.due()
        with self.fail_probe(due[1]):
            result = self.git_pass()
        self.assertEqual(result["written"], [])
        self.assertEqual(result["unwritten"], [{"node": "reef", "reason": "unwritable"}])
        self.assertEqual(self.carried(), [])
        self.assertEqual(self.due(), due)

    def test_plain_folder_needs_no_git_confirmation(self):
        self.send("reef")
        reef, = self.due()
        with self.fail_probe(reef):
            result = carry._pass(self.store, self.mail, use_git=False)
        self.assertEqual(result["written"], [reef["id"]])
        self.assertEqual(result["unwritten"], [])
        self.assertEqual(self.carried(), [(reef["request"], reef["id"])])
