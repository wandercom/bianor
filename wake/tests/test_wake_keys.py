"""Authentication across independent temporary roots."""
import json
import os
import subprocess
from unittest import mock

from test_wake_contract import send
from test_wake_across_refusals import envelope
from test_wake_across_support import Across
from wake import carry, envelope as envelopes
from wake.errors import StoreError
from wake.store import Store


class Keys(Across):
    def setUp(self):
        super().setUp()
        self.pair()
        (self.mail / "a").mkdir()

    def put(self, obj):
        path = self.mail / "a" / (obj["id"] + ".json")
        path.write_text(json.dumps(obj))
        return {"file": path.name, "reason": "unsigned-answer"}

    def test_day_after(self):
        state = self.root("a") / "state.json"
        data = json.loads(state.read_text())
        data["unsigned_until"] = "2025-12-31"
        state.write_text(json.dumps(data))
        rid = self.issue()
        refused = self.put(envelope(rid, "ack"))
        self.carry("a", written=[f"a.{rid}.1.request"], refused=[refused])
        self.assertEqual(self.status("a", rid)["state"], "sent")

    def test_day_before(self):
        self.ok("a", "unsigned-until", "2026-01-02")
        rid = self.issue()
        ack = envelope(rid, "ack")
        self.put(ack)
        self.carry("a", written=[f"a.{rid}.1.request"], taken=[ack["id"]])
        self.assertEqual(self.status("a", rid)["authentication"], {ack["id"]: "unsigned"})

    def test_unsigned_request_after_cutoff(self):
        self.listen("a")
        self.ok("a", "unsigned-until", "2025-12-31")
        request = envelope("review")
        self.put(request)
        self.carry("a", taken=[request["id"]])
        copy, = self.ok("a", "status")["open"]
        self.assertEqual(copy["authentication"], {request["id"]: "unsigned"})

    def enroll(self, node, peer, agent):
        public = self.ok(node, "key", "create", agent)["public"]
        self.ok(peer, "key", "trust", agent, "--node", node, "--public", public)
        path, = self.root(node).glob(".signing-*/key")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_enrollment_with_large_pending_request(self):
        body = self.home / "large"
        body.write_bytes(b"x" * 261800)
        large = self.ok("a", *send("X@b", body="@" + str(body)))["request"]
        small = self.ok("a", *send("X@b", sender="other"))["request"]
        result = self.cli("a", "key", "create", "sender")
        self.carry("a", written=[f"a.{rid}.1.request" for rid in (large, small)])
        self.assertEqual(result, {"ok": False, "reason": "pending-too-large"})
        self.enroll("a", "b", "sender")

    def test_enrollment_with_large_pending_answer(self):
        self.listen("b")
        rid = self.issue()
        name = f"a.{rid}.1.request"
        self.carry("a", written=[name])
        self.carry("b", taken=[name])
        copy, = self.ok("b", "status")["open"]
        # JSON escapes each quote, keeping the CLI argument under 128 KiB.
        self.ok("b", "decline", copy["id"], "--bot", "X", "--reason", '"' * 130900)
        self.assertEqual(self.cli("b", "key", "create", "X"),
                         {"ok": False, "reason": "pending-too-large"})
        self.carry("b", written=[f"b.{rid}.1.decline"])
        self.enroll("b", "a", "X")

    def test_local_revocation_holds_only_that_agents_mail(self):
        self.listen("a")
        self.enroll("a", "b", "sender")
        self.enroll("b", "a", "sender")
        rid = self.issue()
        self.ok("a", "key", "revoke", "sender")
        incoming = self.issue("X@a", node="b")
        name = f"b.{incoming}.1.request"
        self.carry("b", written=[name])
        self.carry("a", taken=[name])
        copy, = [r for r in self.ok("a", "status")["open"] if r["id"] != rid]
        self.reply("a", "ack", copy["id"])
        self.carry("a", written=[f"a.{incoming}.1.ack"])
        path = self.mail / "b" / f"a.{rid}.1.request.json"
        self.assertFalse(path.exists())
        self.ok("a", "key", "create", "sender")
        self.carry("a", written=[path.stem])
        self.assertIn("signature", json.loads(path.read_text()))

    def test_missing_key_holds_only_that_agents_mail(self):
        self.listen("a")
        self.enroll("a", "b", "sender")
        key, = self.root("a").glob(".signing-*/key")
        backup = key.rename(key.with_name("backup"))
        public = self.ok("a", "key", "create", "other")["public"]
        self.ok("b", "key", "trust", "other", "--node", "a", "--public", public)
        self.listen("b")
        held = self.issue()
        other = self.ok("a", *send("X@b", sender="other"))["request"]
        incoming = self.issue("X@a", node="b")
        name = f"b.{incoming}.1.request"
        self.carry("b", written=[name])
        self.carry("a", written=[f"a.{other}.1.request"], taken=[name])
        path = self.mail / "b" / f"a.{held}.1.request.json"
        self.assertFalse(path.exists())
        self.carry("b", taken=[f"a.{other}.1.request"])
        copy, = [r for r in self.ok("b", "status")["open"] if r["from"] == "other@a"]
        self.assertEqual(copy["authentication"], {f"a.{other}.1.request": "signed"})
        failure, = [e for e in self.events("a") if e["kind"] == "signing-failed"]
        self.assertEqual(failure["bot"], "sender")
        self.assertIsNone(failure["detail"])
        backup.rename(key)
        self.carry("a", written=[path.stem])
        self.assertIn("signature", json.loads(path.read_text()))

    def test_wrong_signing_key(self):
        self.listen("b")
        self.enroll("a", "b", "sender")
        self.ok("a", "key", "revoke", "sender")
        self.ok("a", "key", "create", "sender")
        rid = self.issue()
        name = f"a.{rid}.1.request"
        self.carry("a", written=[name])
        path = self.mail / "b" / (name + ".json")
        self.assertIn("signature", json.loads(path.read_text()))
        self.carry("b", refused=[dict(file=path.name, reason="bad-signature")])
        self.assertEqual(self.ok("b", "status")["open"], [])

    def test_forged(self):
        self.listen("a")
        self.enroll("b", "a", "X")
        rid = self.issue()
        request = dict(envelope("fake"), sender="X")
        refused = []
        for obj in (request, envelope(rid, "ack"), dict(envelope(rid, "done"), text="yes")):
            refused.append(dict(self.put(obj), reason="bad-signature"))
        self.carry("a", written=[f"a.{rid}.1.request"], refused=refused)
        self.carry("a")
        self.assertEqual(self.status("a", rid)["state"], "sent")
        self.assertEqual(len(self.ok("a", "status")["open"]), 1)

    def test_tampering_and_revocation(self):
        self.listen("b")
        self.enroll("a", "b", "sender")
        rid = self.issue()
        name = f"a.{rid}.1.request"
        self.carry("a", written=[name])
        path = self.mail / "b" / (name + ".json")
        original = json.loads(path.read_text())
        path.write_text(json.dumps(dict(original, body="edited")))
        other = dict(original, id="a.other.1.request", request="other")
        copied = path.with_name(other["id"] + ".json")
        copied.write_text(json.dumps(other))
        self.carry("b", refused=[dict(file=p.name, reason="bad-signature")
                                 for p in (path, copied)])
        self.ok("b", "key", "revoke", "sender", "--node", "a")
        path.write_text(json.dumps(original))
        self.carry("b", refused=[dict(file=p.name, reason="revoked-key")
                                 for p in (path, copied)])

    def carried(self, node, **patches):
        """One pass inside this process, with parts of ``wake.envelope`` replaced."""
        now = {"BIANOR_WAKE_NOW": "2026-01-01T00:00:00Z"}
        with mock.patch.multiple(envelopes, **patches), mock.patch.dict(os.environ, now):
            return carry.once(Store(str(self.root(node))), str(self.mail), False)

    def test_delivered_request_says_whether_it_was_signed(self):
        record = self.recorder("b")
        self.enroll("a", "b", "sender")
        for sender, line in (
                ("sender", "Trust: Signed with the key that this machine trusts for sender@a."),
                ("stranger", "Trust: NOT SIGNED. Nothing shows that stranger@a wrote this. Anyone "
                             "who can write to the mail folder could have.")):
            rid = self.ok("a", *send("X@b", sender=sender))["request"]
            self.carry("a", written=[f"a.{rid}.1.request"])
            self.carry("b", taken=[f"a.{rid}.1.request"])
            self.ok("b", "tick")
            self.assertEqual(record.read_text().splitlines()[3], line)
            self.assertIn(line[len("Trust: "):],
                          [r["trust"] for r in self.ok("b", "status")["open"]])
            record.unlink()

    def test_failed_check_holds_one_message_until_it_can_be_made(self):
        self.listen("b")
        self.enroll("a", "b", "sender")
        held = self.issue()
        other = self.ok("a", *send("X@b", sender="other"))["request"]
        names = [f"a.{rid}.1.request" for rid in (held, other)]
        self.carry("a", written=names)
        ssh = envelopes.ssh
        unfinished = subprocess.CompletedProcess(
            [], 255, b"", b"Unable to open allowed keys file: Too many open files\r\n"
                          b"Could not verify signature.\r\n")
        for patches in (
                {"subprocess": mock.Mock(**{"run.return_value": unfinished,
                                            "TimeoutExpired": subprocess.TimeoutExpired})},
                {"tempfile": mock.Mock(**{"TemporaryDirectory.side_effect": OSError(28, "full")})},
                {"ssh": mock.Mock(side_effect=StoreError("cannot run ssh-keygen"))}):
            with self.subTest(patches=list(patches)):
                result = self.carried("b", **patches)
                self.assertEqual(result["taken"], names[1:])
                self.assertEqual(result["refused"],
                                 [{"file": names[0] + ".json", "reason": "cannot-verify"}])
                names[1:] = []
                # Said once, and never remembered as a verdict.
                state = json.loads((self.root("b") / "state.json").read_text())
                self.assertNotIn("bad_signatures", state)
                state["mail"]["refused"] = {}
                (self.root("b") / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.carried("b", ssh=ssh)["taken"], names)

    def test_bad_signature_is_checked_once_per_content_and_key(self):
        self.listen("b")
        self.enroll("a", "b", "sender")
        rid = self.issue()
        name = f"a.{rid}.1.request"
        self.carry("a", written=[name])
        path = self.mail / "b" / (name + ".json")
        original = path.read_text()
        path.write_text(json.dumps(dict(json.loads(original), body="edited")))
        refused = [{"file": path.name, "reason": "bad-signature"}]
        ssh = mock.Mock(side_effect=envelopes.ssh)
        self.assertEqual(self.carried("b", ssh=ssh)["refused"], refused)
        self.assertEqual(self.carried("b", ssh=ssh)["taken"], [])
        self.assertEqual(ssh.call_count, 1)
        path.write_text(json.dumps(dict(json.loads(original), body="edited again")))
        self.carried("b", ssh=ssh)
        self.assertEqual(ssh.call_count, 2)
        other = self.ok("b", "key", "create", "spare")["public"]
        self.ok("b", "key", "trust", "sender", "--node", "a", "--public", other)
        self.carried("b", ssh=ssh)
        self.assertEqual(ssh.call_count, 2, "a signature by another key needs no check")
        path.write_text(original)
        self.ok("b", "key", "trust", "sender", "--node", "a", "--public",
                next(self.root("a").glob(".signing-*/key.pub")).read_text().strip())
        self.assertEqual(self.carried("b", ssh=ssh)["taken"], [name])

    def test_trust_takes_only_keys_that_openssh_reads(self):
        good = self.ok("a", "key", "create", "sender")["public"]
        trust = ("key", "trust", "sender", "--node", "a", "--public")
        self.ok("b", *trust, good)
        before = (self.root("b") / "state.json").read_bytes()
        for bad in ("ssh-ed25519 " + "A" * 68, good[:-4] + "AAA=", good + "\n", good + " x",
                    good.replace("AAAAC3", "AAAAC4")):
            with self.subTest(bad=bad):
                self.cli("b", *trust, bad, code=2)
        self.assertEqual((self.root("b") / "state.json").read_bytes(), before)

    def test_cutoff_takes_one_way_of_writing_a_date(self):
        for bad in ("20260102", "2026-W01-5", "2026-1-2", "2026-02-30", "2026-01-02 "):
            with self.subTest(bad=bad):
                self.cli("a", "unsigned-until", bad, code=2)
        self.assertNotIn("unsigned_until", json.loads((self.root("a") / "state.json").read_text()))

    def rotate_between_file_and_record(self, repo_a=None, repo_b=None, meanwhile=None):
        """The pass stops after the file is out; the key is replaced before the next one."""
        self.listen("b")
        self.enroll("a", "b", "sender")
        rid = self.issue()
        name = f"a.{rid}.1.request"
        state = self.root("a") / "state.json"
        before = state.read_bytes()
        self.carry("a", written=[name], repo=repo_a)
        state.write_bytes(before)
        self.ok("a", "key", "revoke", "sender")
        public = self.ok("a", "key", "create", "sender")["public"]
        self.ok("b", "key", "trust", "sender", "--node", "a", "--public", public)
        self.carry("b", refused=[dict(file=name + ".json", reason="bad-signature")], repo=repo_b)
        if meanwhile:
            meanwhile(name)
        self.carry("a", written=[name], repo=repo_a)
        self.carry("b", taken=[name], repo=repo_b)
        self.assertIn({name: "signed"},
                      [r.get("authentication") for r in self.ok("b", "status")["open"]])
        return name

    def test_rotation_in_folder(self):
        name = self.rotate_between_file_and_record()
        self.assertEqual([p.name for p in (self.mail / "b").iterdir()], [name + ".json"])

    def git_mail(self):
        from test_wake_across_git import GitMail
        fixture = GitMail()
        fixture.home, fixture.environment = self.home, self.environment
        fixture.repositories()
        return fixture

    def test_rotation_in_git_adds_a_commit(self):
        mail = self.git_mail()
        name = self.rotate_between_file_and_record(mail.a, mail.b)
        log = mail.git(mail.a, "log", "--format=%s", "--", f"b/{name}.json")
        self.assertEqual(len(log.splitlines()), 2)

    def unreadable_for_a_while(self, a=None, b=None):
        def check(name):
            path = (a or self.mail) / "b" / (name + ".json")
            path.chmod(0)
            rid = self.ok("a", *send("X@b", sender="other"))["request"]
            other = f"a.{rid}.1.request"
            self.carry("a", written=[other], repo=a,
                       unwritten=[{"node": "b/" + name, "reason": "unreadable"}])
            self.carry("a", repo=a)
            self.carry("b", taken=[other], repo=b,
                       refused=[] if b else [{"file": name + ".json", "reason": "unreadable"}])
            path.chmod(0o644)
        self.rotate_between_file_and_record(a, b, meanwhile=check)

    def test_due_mail_waits_until_its_file_can_be_read(self):
        self.unreadable_for_a_while()

    def test_due_mail_waits_until_its_file_can_be_read_in_git(self):
        mail = self.git_mail()
        self.unreadable_for_a_while(mail.a, mail.b)

    def test_due_mail_waits_until_its_signature_can_be_checked(self):
        def unchecked(name):
            result = self.carried("a", verified=mock.Mock(
                side_effect=StoreError("cannot run ssh-keygen")))
            self.assertEqual((result["written"], result["unwritten"]),
                             ([], [{"node": "b/" + name, "reason": "cannot-verify"}]))
        self.rotate_between_file_and_record(meanwhile=unchecked)

    def test_answers_with_one_id_are_counted_per_destination(self):
        """An answer that is held back must not be dropped because another with its id went out."""
        for node in ("b", "c"):
            self.now.setdefault(node, 0)
        self.ok("c", "node", "c")
        self.ok("c", "peer", "add", "a")
        self.ok("a", "peer", "add", "c")
        self.listen("a")
        names = {}
        for node in ("b", "c"):
            request = dict(envelope("same", source=node), subject=node)
            (self.mail / "a" / (request["id"] + ".json")).write_text(json.dumps(request))
            names[node] = request["id"]
        self.carry("a", taken=list(names.values()))
        for copy in self.ok("a", "status")["open"]:
            self.reply("a", "ack", copy["id"])
        (self.mail / "b").write_text("in the way")
        self.carry("a", written=["a.same.1.ack"],
                   unwritten=[{"node": "b", "reason": "not-a-directory"}])
        (self.mail / "b").unlink()
        self.carry("a", written=["a.same.1.ack"])
        self.assertTrue((self.mail / "b" / "a.same.1.ack.json").exists())

    def round_trip(self, a=None, b=None):
        self.listen("b")
        self.enroll("a", "b", "sender")
        self.enroll("b", "a", "X")
        rid = self.issue()
        name = f"a.{rid}.1.request"
        self.carry("a", written=[name], repo=a)
        self.carry("b", taken=[name], repo=b)
        copy, = self.ok("b", "status")["open"]
        self.assertEqual(copy["authentication"], {name: "signed"})
        ids = []
        for kind in ("ack", "done"):
            self.reply("b", kind, copy["id"])
            ids.append(f"b.{rid}.1.{kind}")
        self.carry("b", written=ids, repo=b)
        self.carry("a", taken=ids, repo=a)
        result = self.status("a", rid)
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["authentication"], dict.fromkeys(ids, "signed"))

    def test_folder(self):
        self.round_trip()

    def test_git(self):
        mail = self.git_mail()
        self.round_trip(mail.a, mail.b)
