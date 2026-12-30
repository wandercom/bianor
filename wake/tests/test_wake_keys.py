"""Authentication across independent temporary roots."""
import json

from test_wake_contract import send
from test_wake_across_refusals import envelope
from test_wake_across_support import Across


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
        self.ok("a", "key", "create", "other")
        held = self.issue()
        other = self.ok("a", *send("X@b", sender="other"))["request"]
        incoming = self.issue("X@a", node="b")
        name = f"b.{incoming}.1.request"
        self.carry("b", written=[name])
        self.carry("a", written=[f"a.{other}.1.request"], taken=[name])
        path = self.mail / "b" / f"a.{held}.1.request.json"
        self.assertFalse(path.exists())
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
        from test_wake_across_git import GitMail
        fixture = GitMail()
        fixture.home, fixture.environment = self.home, self.environment
        fixture.repositories()
        self.round_trip(fixture.a, fixture.b)
