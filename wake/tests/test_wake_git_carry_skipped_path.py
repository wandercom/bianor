"""A file written locally can still fail Git carry's presence check."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from wake import carry, clock, commands, envelope, exchange, gitmail, mailfolder
from wake.errors import GitError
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
            if found and mailfolder.path(env) == mailfolder.path(target):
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

        for env in due:
            self.assertEqual((self.mail / mailfolder.path(env)).read_bytes(), envelope.encode(env))
        # The recovery commit before pull must still exclude the readable
        # sibling when the other probe fails.
        self.send("bank")
        bank = self.due()[-1]
        with self.fail_probe(due[1]):
            retry = self.git_pass(bank)
        self.assertEqual(retry["written"], [bank["id"]])
        self.assertEqual(retry["unwritten"], [])
        self.assertEqual(self.carried(), [(bank["request"], bank["id"])])
        self.assertEqual(self.due(), due)

        recovered = self.git_pass(*due)
        self.assertEqual(recovered["written"], [env["id"] for env in due])
        self.assertEqual(recovered["unwritten"], [])
        self.assertEqual(self.due(), [])
        self.assertEqual(self.carried(), [(env["request"], env["id"]) for env in [bank, *due]])

    def test_recovery_commits_complete_destinations_before_pull(self):
        self.send("reef")
        self.send("bank")
        reef, bank = self.due()
        mailfolder.write(self.mail, [reef, bank])
        self.send("reef", "compass")
        due = self.due()
        with patch.object(gitmail, "Git", autospec=True) as git:
            result = carry._pass(self.store, self.mail, use_git=True)
        git.return_value.assert_has_calls([call.commit([mailfolder.path(bank)]), call.pull()])
        # The new file was missing before pull, but can be confirmed after writing.
        git.return_value.commit.assert_called_with([mailfolder.path(env) for env in due])
        git.return_value.push.assert_called_once_with()
        self.assertEqual(result["written"], [env["id"] for env in due])
        self.assertEqual(result["unwritten"], [])
        self.assertEqual(self.due(), [])

    def test_plain_folder_needs_no_git_confirmation(self):
        self.send("reef")
        reef, = self.due()
        with self.fail_probe(reef):
            result = carry._pass(self.store, self.mail, use_git=False)
        self.assertEqual(result["written"], [reef["id"]])
        self.assertEqual(result["unwritten"], [])
        self.assertEqual(self.carried(), [(reef["request"], reef["id"])])

    def test_both_fresh_paths_are_confirmed_after_writing(self):
        self.send("reef")
        self.send("bank")
        due = self.due()
        result = self.git_pass(*due)
        self.assertCountEqual(result["written"], [env["id"] for env in due])
        self.assertEqual(result["unwritten"], [])
        self.assertCountEqual(self.carried(), [(env["request"], env["id"]) for env in due])
        self.assertEqual(self.due(), [])

    def test_repeated_bank_failure_is_reported_once_until_recovery(self):
        self.send("reef")
        self.send("bank")
        reef, bank = self.due()
        lstat = os.lstat

        def fail_after_creation(name, **kwargs):
            info = lstat(name, **kwargs)
            if name == bank["id"] + ".json":
                raise OSError("temporary I/O failure")
            return info

        with patch.object(os, "lstat", fail_after_creation):
            first = self.git_pass(reef)
        self.assertEqual((self.mail / mailfolder.path(bank)).read_bytes(), envelope.encode(bank))
        with self.fail_probe(bank):
            repeat = self.git_pass()
        problem = [{"node": "bank", "reason": "unwritable"}]
        self.assertEqual(first["unwritten"], problem)
        self.assertEqual(first["written"], [reef["id"]])
        self.assertEqual(repeat["unwritten"], [])
        self.assertEqual(repeat["written"], [])
        self.assertEqual(self.due(), [bank])
        self.assertEqual(self.carried(), [(reef["request"], reef["id"])])
        events = commands.log(self.store, None)["events"]
        self.assertEqual([e["detail"] for e in events if e["kind"] == "envelope-unwritten"],
                         ["unwritable: bank"])
        self.assertEqual(self.git_pass(bank)["written"], [bank["id"]])
        self.send("bank", "compass")
        new, = self.due()
        with self.fail_probe(new):
            self.assertEqual(self.git_pass()["unwritten"], problem)

    def test_failed_push_records_neither_credit_nor_skip(self):
        self.send("reef")
        self.send("bank")
        reef, bank = self.due()
        before = commands.log(self.store, None)
        with self.fail_probe(reef), patch.object(gitmail, "Git", autospec=True) as git:
            git.return_value.push.side_effect = GitError("push", "unavailable")
            with self.assertRaises(GitError):
                carry._pass(self.store, self.mail, use_git=True)
            git.return_value.commit.assert_called_with([mailfolder.path(bank)])
        self.assertEqual(commands.log(self.store, None), before)
        self.assertEqual(self.due(), [reef, bank])
        retry = self.git_pass(reef, bank)
        self.assertCountEqual(retry["written"], [reef["id"], bank["id"]])
        self.assertEqual(retry["unwritten"], [])
        self.assertEqual(self.due(), [])

    def test_matching_answer_ids_credit_only_the_confirmed_path(self):
        # Independent peers can issue the same request id. Their answers have
        # the same filename in different destination directories.
        commands.register(self.store, "fin", "listener", None)
        incoming = [envelope.request(node, "quay", "r-0011223344", 1, "fin",
                                     "2030-01-01T00:00:00Z", "sender", "map", "review",
                                     "2030-01-01T00:05:00Z") for node in ("reef", "bank")]
        mailfolder.write(self.mail, incoming)
        self.assertCountEqual(self.git_pass()["taken"], [env["id"] for env in incoming])
        copies = {req["origin"]["node"]: req["id"]
                  for req in commands.status(self.store, None)["open"]}
        for node in ("reef", "bank"):
            self.assertTrue(commands.ack(self.store, copies[node], "fin")["ok"])
        answers = {env["to_node"]: env for env in self.due()}
        reef, bank = answers["reef"], answers["bank"]
        self.assertEqual(reef["id"], bank["id"])
        with self.fail_probe(reef):
            first = self.git_pass(bank)
        self.assertEqual(first["unwritten"], [{"node": "reef", "reason": "unwritable"}])
        origins = {rid: node for node, rid in copies.items()}
        self.assertEqual({"due": [env["to_node"] for env in self.due()],
                          "carried": [origins[rid] for rid, _ in self.carried()]},
                         {"due": ["reef"], "carried": ["bank"]})
        self.assertEqual(self.git_pass(reef)["written"], [reef["id"]])
        self.assertEqual(self.due(), [])
        self.assertEqual(self.carried(), [(copies["bank"], bank["id"]),
                                          (copies["reef"], reef["id"])])
