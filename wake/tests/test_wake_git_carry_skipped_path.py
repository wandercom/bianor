"""A file written locally can still fail Git carry's presence check."""
import errno
import os
import subprocess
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

    def send(self, node, subject="map", ack_within=300):
        sent = commands.send(self.store, "sender", ["fin@" + node], subject, "review",
                             ack_within, None)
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
            git.return_value._run.return_value = (0, "")  # Nothing staged.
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
        lstat = os.lstat

        def fail_before_pull(name, **kwargs):
            if name == due[-1]["id"] + ".json" and not git.return_value.pull.called:
                raise OSError("temporary I/O failure")
            return lstat(name, **kwargs)

        # An I/O error cannot establish that the sibling is new. Defer reef
        # until the write and its confirmation can both succeed.
        with patch.object(gitmail, "Git", autospec=True) as git, \
                patch.object(os, "lstat", fail_before_pull):
            git.return_value._run.return_value = (0, "")  # Both files are unstaged.
            result = carry._pass(self.store, self.mail, use_git=True)
        git.return_value.assert_has_calls([call.commit([mailfolder.path(bank)]), call.pull()])
        git.return_value.commit.assert_called_with([mailfolder.path(env) for env in due])
        git.return_value.push.assert_called_once_with()
        self.assertEqual(result["written"], [env["id"] for env in due])
        self.assertEqual(result["unwritten"], [])
        self.assertEqual(self.due(), [])

    def test_staged_retry_with_a_new_request_for_the_same_destination(self):
        self.send("reef")
        self.send("bank")
        original = self.due()
        staged = set()

        def fail_after_add(paths):
            if paths:
                staged.update(paths)
                raise GitError("commit", "failed after staging")

        with patch.object(gitmail, "Git", autospec=True) as git:
            git.return_value.commit.side_effect = fail_after_add
            with self.assertRaises(GitError):
                carry._pass(self.store, self.mail, use_git=True)
            git.return_value.push.assert_not_called()
        self.assertEqual(staged, {mailfolder.path(env) for env in original})
        self.assertEqual(self.carried(), [])
        self.assertEqual(self.due(), original)

        self.send("reef", "compass")
        due = self.due()

        def divergent_pull():
            # Upstream advanced while the two older files were staged.
            if staged:
                raise GitError("pull", "staged files prevent a merge")
            self.assertFalse((self.mail / mailfolder.path(due[-1])).exists())

        with patch.object(gitmail, "Git", autospec=True) as git:
            retry = git.return_value
            retry.commit.side_effect = staged.difference_update
            retry.pull.side_effect = divergent_pull
            result = carry._pass(self.store, self.mail, use_git=True)
        self.assertEqual(retry.method_calls, [
            call.check(), call.commit([mailfolder.path(env) for env in original]),
            call.pull(), call.commit([mailfolder.path(env) for env in due]), call.push(),
        ])
        for env in due:
            self.assertEqual((self.mail / mailfolder.path(env)).read_bytes(), envelope.encode(env))
        self.assertEqual(result["written"], [env["id"] for env in due])
        self.assertEqual(result["unwritten"], [])
        self.assertEqual(self.due(), [])
        self.assertEqual(self.carried(), [(env["request"], env["id"]) for env in due])

    def test_staged_retry_when_new_sibling_lookup_fails_before_expiry(self):
        self.check_retry_before_expiry(intent_to_add=False)

    def test_intent_to_add_retry_when_new_sibling_lookup_fails_before_expiry(self):
        self.check_retry_before_expiry(intent_to_add=True)

    @patch.dict(os.environ, clear=True, PATH=os.environ["PATH"], GIT_ALLOW_PROTOCOL="file",
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    def check_retry_before_expiry(self, *, intent_to_add):
        home = self.mail.parent
        upstream, other = home / "upstream.git", home / "other"

        def git(repo, *args):
            result = subprocess.run(["git", *args], cwd=repo, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, (args, result.stderr))
            return result.stdout.splitlines()

        git(home, "init", "--bare", upstream)
        git(home, "clone", upstream, self.mail)
        git(home, "clone", upstream, other)
        os.environ["BIANOR_WAKE_NOW"] = "2030-01-01T00:00:00Z"
        commands.register(self.store, "fin", "listener", None)
        self.send("reef", ack_within=15)
        self.send("bank")
        old, bank = self.due()

        # An index lock stops add. A branch lock lets add finish but stops commit.
        if intent_to_add:
            lock = self.mail / ".git" / "index.lock"
        else:
            branch, = git(self.mail, "symbolic-ref", "HEAD")
            lock = self.mail / ".git" / (branch + ".lock")
        lock.touch(exist_ok=False)
        try:
            with self.assertRaises(GitError) as failure:
                carry._pass(self.store, self.mail, use_git=True)
            self.assertEqual(failure.exception.step, "commit")
        finally:
            lock.unlink()
        paths = [mailfolder.path(old), mailfolder.path(bank)]
        for env in (old, bank):
            self.assertEqual((self.mail / mailfolder.path(env)).read_bytes(), envelope.encode(env))
        if intent_to_add:
            self.assertEqual(git(self.mail, "ls-files"), [])
            git(self.mail, "add", "-N", ".")
            self.assertCountEqual(git(self.mail, "ls-files"), paths)
            self.assertCountEqual(git(self.mail, "diff", "--name-only"), paths)
        else:
            self.assertCountEqual(git(self.mail, "diff", "--cached", "--name-only"), paths)
        self.assertEqual(self.carried(), [])

        os.environ["BIANOR_WAKE_NOW"] = "2030-01-01T00:00:05Z"
        self.send("reef", "compass")
        new = self.due()[-1]
        peer = Store(home / "peer")
        commands.node(peer, "bank")
        commands.peer(peer, "quay", True)
        commands.send(peer, "sender", ["fin@quay"], "chart", "review", 300, None)
        incoming, = carry._pass(peer, other, use_git=True)["written"]
        lstat = os.lstat

        def fail_new_lookup(name, **kwargs):
            if name == new["id"] + ".json":
                raise OSError(errno.EIO, "temporary I/O failure")
            return lstat(name, **kwargs)

        os.environ["BIANOR_WAKE_NOW"] = "2030-01-01T00:00:10Z"
        with patch.object(os, "lstat", fail_new_lookup):
            result = carry._pass(self.store, self.mail, use_git=True)
        self.assertEqual(result["written"], [bank["id"]])
        self.assertEqual(result["unwritten"], [{"node": "reef", "reason": "unwritable"}])
        self.assertEqual(result["taken"], [incoming])
        self.assertEqual(self.carried(), [(bank["request"], bank["id"])])
        self.assertEqual([env["id"] for env in self.due()], [old["id"], new["id"]])
        self.assertEqual(git(self.mail, "diff", "--cached", "--name-only"), [])
        # The merge's first parent must already contain both recovered files.
        self.assertCountEqual(git(upstream, "ls-tree", "-r", "--name-only", "HEAD^1"), paths)
        self.assertCountEqual(git(upstream, "ls-tree", "-r", "--name-only", "HEAD"),
                              paths + ["quay/" + incoming + ".json"])
        self.assertEqual(git(upstream, "show", "HEAD:" + mailfolder.path(old)),
                         envelope.encode(old).decode().splitlines())

        # The older file can no longer be recovered from the due list after +15s.
        os.environ["BIANOR_WAKE_NOW"] = "2030-01-01T00:00:20Z"
        retry = carry._pass(self.store, self.mail, use_git=True)
        self.assertEqual(retry["written"], [new["id"]])
        self.assertEqual(retry["taken"], [])
        self.assertEqual(retry["unwritten"], [])
        self.assertEqual(commands.status(self.store, old["request"])["request"]["state"],
                         "unclaimed")
        self.assertIn(mailfolder.path(new), git(upstream, "ls-tree", "-r", "--name-only", "HEAD"))
        self.assertEqual(self.due(), [])

        os.environ["BIANOR_WAKE_NOW"] = "2030-01-01T00:00:30Z"
        idle = carry._pass(self.store, self.mail, use_git=True)
        self.assertEqual(idle, dict(ok=True, written=[], taken=[], refused=[], unwritten=[]))
        self.assertEqual(self.carried(), [(env["request"], env["id"]) for env in (bank, new)])

    def test_failed_probe_preserves_incoming_mail_and_other_write_errors(self):
        commands.peer(self.store, "cove", True)
        for node in ("reef", "bank", "cove"):
            self.send(node)
        reef, bank, cove = self.due()
        (self.mail / "cove").write_bytes(b"not a directory")
        commands.register(self.store, "fin", "listener", None)
        incoming = envelope.request("bank", "quay", "r-0011223344", 1, "fin",
                                    "2030-01-01T00:00:00Z", "sender", "chart", "review",
                                    "2030-01-01T00:05:00Z")
        mailfolder.write(self.mail, [incoming])

        with self.fail_probe(reef):
            result = self.git_pass(bank)
        self.assertEqual(result["taken"], [incoming["id"]])
        self.assertEqual(result["written"], [bank["id"]])
        self.assertEqual(result["unwritten"], [{"node": "cove", "reason": "not-a-directory"},
                                               {"node": "reef", "reason": "unwritable"}])
        self.assertEqual(self.due(), [reef, cove])
        self.assertEqual(self.carried(), [(bank["request"], bank["id"])])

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
