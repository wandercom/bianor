"""A shared channel among three machines that trust one roster, over a folder and over Git."""
import json
import os
from pathlib import Path
from unittest import mock

import test_wake_across_support
from test_wake_across_support import BODY
from test_wake_contract import send
from wake import audit, carry, channel, mailfolder
from wake.store import Store


class Channel(test_wake_across_support.Across):
    def setUp(self):
        super().setUp()
        self.now["c"] = 0
        self.keys = {}
        for node in "abc":
            self.ok(node, "node", node)
            self.keys[node] = self.ok(node, "key", "create", "bot-" + node)["public"]
        self.apply("abc")
        for node in "abc":
            self.ok(node, "channel", "join", "team")

    def apply(self, listed, at="abc"):
        path = self.home / "roster.json"
        path.write_text(json.dumps({"agents": [
            {"agent": "bot-" + n, "node": n, "public": self.keys[n]} for n in listed]}))
        return {node: self.ok(node, "roster", str(path)) for node in at}

    def post(self, node, *more, subject="Hello"):
        return self.ok(node, "post", "team", "--from", "bot-" + node,
                       "--subject", subject, "--body", BODY, *more)

    def read(self, node, *more):
        return self.ok(node, "posts", "team", *more)["posts"]

    def file(self, pid):
        return self.mail / "channel.team" / (pid + ".json")

    def test_conversation_reaches_everyone_once(self):
        first = self.post("a")
        self.assertEqual(first["thread"], first["post"])
        self.carry("a", written=[first["post"]])
        for node in "bc":
            self.carry(node, taken=[first["post"]])
        shown, = self.read("b")
        self.assertEqual((shown["from"], shown["subject"], shown["body"], shown["thread"]),
                         ("bot-a@a", "Hello", BODY, first["post"]))
        reply = self.post("b", "--thread", first["post"], subject="Re")
        self.now["c"] = 5
        nested = self.post("c")
        for node, pid in (("b", reply["post"]), ("c", nested["post"])):
            self.carry(node, written=[pid], taken=[] if node == "b" else [reply["post"]])
        self.now["c"] = 6
        again = self.post("c", "--thread", reply["post"])
        self.assertEqual(again["thread"], first["post"])
        self.carry("c", written=[again["post"]])
        self.carry("a", taken=[reply["post"], nested["post"], again["post"]])
        self.assertEqual([p["id"] for p in self.read("a", "--after", first["post"])],
                         [reply["post"], nested["post"], again["post"]])
        self.assertEqual([p["id"] for p in self.read("a", "--thread", first["post"])],
                         [first["post"], reply["post"], again["post"]])
        self.assertEqual(self.read("a", "--thread", reply["post"]),
                         self.read("a", "--thread", first["post"]))
        self.carry("b", taken=[nested["post"], again["post"]])
        for node in "abc":
            self.carry(node)
        self.assertEqual(self.ok("a", "status")["open"], [])

    def test_paging(self):
        ids = [self.post("a", subject=str(n))["post"] for n in range(5)]
        newest = self.ok("a", "posts", "team", "--limit", "2")
        self.assertEqual(([p["id"] for p in newest["posts"]], newest["more"]), (ids[3:], True))
        after = self.ok("a", "posts", "team", "--after", ids[0], "--limit", "3")
        self.assertEqual(([p["id"] for p in after["posts"]], after["more"]), (ids[1:4], True))
        last = self.ok("a", "posts", "team", "--after", ids[3])
        self.assertEqual(([p["id"] for p in last["posts"]], last["more"]), (ids[4:], False))

    def test_forged_changed_and_unsigned_posts_are_refused(self):
        early = self.post("a")["post"]
        self.carry("a", written=[early])
        cases = []
        for reason, change in (
                ("bad-signature", {"body": "changed"}),
                ("bad-signature", {"subject": "changed"}),
                ("bad-signature", {"thread": early}),
                ("bad-signature", {"at": "2026-01-01T00:00:01Z"}),
                ("bad-signature", {"signature": None}),
                ("unknown-key", {"bot": "someone"}),
                ("unsigned", {"bot": "someone", "signature": None}),
                ("bad-field", {"thread": "anything"}),
                ("not-for-this-node", {"to_node": "channel.other"})):
            pid = self.post("a")["post"]
            self.carry("a", written=[pid])
            fake = {k: v for k, v in dict(json.loads(self.file(pid).read_text()),
                                          **change).items() if v is not None}
            self.file(pid).write_text(json.dumps(fake))
            cases.append({"file": "channel.team/%s.json" % pid, "reason": reason})
        self.carry("b", taken=[early], refused=cases)
        self.assertEqual([p["id"] for p in self.read("b")], [early])
        self.carry("b")

    def test_a_refusal_in_one_channel_says_nothing_about_another(self):
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        other = self.mail / "channel.other"
        other.mkdir()
        (other / (pid + ".json")).write_text(
            json.dumps(dict(json.loads(self.file(pid).read_text()), to_node="channel.other")))
        self.file(pid).write_text(self.file(pid).read_text().replace("Hello", "Bye"))
        self.ok("b", "channel", "join", "other")
        self.carry("b", refused=[
            {"file": "channel.%s/%s.json" % (name, pid), "reason": "bad-signature"}
            for name in ("team", "other")])
        self.carry("b")

    def in_process(self, node, between):
        """A pass during which ``between`` happens after the folder is read."""
        read = mailfolder.read

        def then(*args):
            found = read(*args)
            if args[1] == "channel.team":
                between()
            return found
        with mock.patch.object(mailfolder, "read", then), \
                mock.patch.dict(os.environ, BIANOR_WAKE_NOW="2026-01-01T00:00:00Z"):
            return carry.once(Store(str(self.root(node))), str(self.mail), False)

    def test_nothing_is_taken_after_leaving(self):
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        result = self.in_process("b", lambda: self.ok("b", "channel", "leave", "team"))
        self.assertEqual((result["taken"], result["refused"]), ([], []))
        self.assertEqual(self.read("b"), [])
        self.assertFalse((self.root("b") / "posts").exists())

    def test_two_passes_take_a_post_once(self):
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        store = Store(str(self.root("b")))

        def other():
            with store.transaction() as data:
                data["channels"]["team"]["posts"].append(pid)
        self.assertEqual(self.in_process("b", other)["taken"], [])

    def test_a_post_is_on_disk_before_the_state_names_it(self):
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        folder = self.root("b") / "posts"
        synced, sync = [], os.fsync

        def watch(fd):
            named = pid in (self.root("b") / "state.json").read_text()
            synced.append((Path(os.readlink("/proc/self/fd/%d" % fd)), named,
                           (folder / (pid + ".json")).exists()))
            return sync(fd)
        with mock.patch.object(os, "fsync", watch):
            self.in_process("b", lambda: None)
        for place in (folder, self.root("b")):
            self.assertIn((place, False, True), synced)

    def test_an_unreadable_post_holds_up_nothing_else(self):
        self.listen("b")
        lost, good = self.post("a")["post"], self.post("a")["post"]
        rid = self.ok("a", *send("X@b", sender="bot-a"))["request"]
        path = self.root("a") / "posts" / (lost + ".json")
        content = path.read_bytes()
        path.unlink()
        self.carry("a", written=["a.%s.1.request" % rid, good], unwritten=[
            {"node": "channel.team/" + lost, "reason": "unreadable-post"}])
        self.carry("a")
        listed = self.ok("a", "posts", "team")
        self.assertEqual(([p["id"] for p in listed["posts"]], listed["unreadable"]),
                         ([good], [lost]))
        path.write_bytes(content)
        self.carry("a", written=[lost])
        self.carry("b", taken=["a.%s.1.request" % rid, good, lost])

    def test_a_new_id_never_repeats_one_that_is_here(self):
        first = self.post("a")["post"]
        used, fresh = first.split(".")[1][2:], "0123456789"
        with mock.patch("wake.lifecycle.secrets.token_hex", side_effect=[used, fresh]):
            again = channel.post(Store(str(self.root("a"))), "team", "bot-a", "s", "b", None)
        self.assertEqual(again["post"], "a.r-0123456789.1.post")
        self.assertEqual([p["subject"] for p in self.read("a")], ["Hello", "s"])

    def test_an_agent_taken_off_the_roster_is_no_longer_believed(self):
        early = self.post("a")["post"]
        self.carry("a", written=[early])
        self.carry("b", taken=[early])
        self.assertEqual(self.apply("bc", at="bc")["b"]["removed"], ["bot-a@a"])
        late = self.post("a")["post"]
        self.carry("a", written=[late])
        self.carry("b", refused=[{"file": "channel.team/" + late + ".json", "reason": "not-a-peer"}])
        self.assertEqual([p["id"] for p in self.read("b")], [early])
        self.ok("b", "peer", "add", "a")
        self.carry("b", refused=[{"file": "channel.team/" + late + ".json", "reason": "revoked-key"}])
        self.assertEqual(self.apply("abc", at="b")["b"]["added"], ["bot-a@a"])
        self.carry("b", taken=[late])

    def test_a_replaced_key_waits_for_the_roster(self):
        self.ok("a", "key", "revoke", "bot-a")
        held = self.cli("a", "post", "team", "--from", "bot-a", "--subject", "x", "--body", "y")
        self.assertEqual(held["reason"], "no-signing-key")
        self.keys["a"] = self.ok("a", "key", "create", "bot-a")["public"]
        self.assertEqual(self.ok("a", "roster", str(self.home / "roster.json"))["own"],
                         {"bot-a": "different-key"})
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        self.carry("b", refused=[{"file": "channel.team/" + pid + ".json", "reason": "bad-signature"}])
        self.carry("b")
        self.assertEqual(self.apply("abc", at="b")["b"]["changed"], ["bot-a@a"])
        self.carry("b", taken=[pid])

    def test_a_revoked_author_posts_nothing_that_was_waiting(self):
        self.post("a")
        self.ok("a", "key", "revoke", "bot-a")
        self.carry("a")
        self.assertFalse((self.mail / "channel.team").exists())

    def test_the_roster_decides_about_what_it_lists(self):
        for node in ("a", "d"):  # by hand: one that the roster lists too, and one it doesn't
            self.ok("b", "peer", "add", node)
            self.ok("b", "key", "trust", "bot-a", "--node", node, "--public", self.keys["a"])
        self.apply("abc", at="b")
        self.assertEqual(self.apply("bc", at="b")["b"]["removed"], ["bot-a@a"])
        self.assertEqual(self.ok("b", "peers")["peers"], ["c", "d"])
        trusted = json.loads((self.root("b") / "state.json").read_text())["trusted_keys"]
        self.assertEqual((trusted["a"], trusted["d"]),
                         ({"bot-a": None}, {"bot-a": self.keys["a"]}))

    def test_posts_arrive_in_the_order_of_their_times(self):
        ids = [self.post("a")["post"] for _ in range(3)]
        state = self.root("a") / "posts"
        for pid, at in zip(ids, ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.5Z",
                                 "2026-01-01T00:00:01Z")):
            path = state / (pid + ".json")
            path.write_text(json.dumps(dict(json.loads(path.read_text()), at=at)))
        self.carry("a", written=ids)
        self.carry("b", taken=ids)
        self.assertEqual([p["id"] for p in self.read("b")], ids)

    def test_roster_nodes_send_no_unsigned_requests(self):
        self.listen("b")
        rid = self.ok("a", *send("X@b", sender="nobody"))["request"]
        name = "a.%s.1.request" % rid
        self.carry("a", written=[name])
        self.carry("b", refused=[{"file": name + ".json", "reason": "unsigned"}])
        rid = self.ok("a", *send("X@b", sender="bot-a"))["request"]
        self.carry("a", written=["a.%s.1.request" % rid])
        self.carry("b", taken=["a.%s.1.request" % rid])

    def test_a_doubtful_roster_changes_nothing(self):
        entry = {"agent": "x", "node": "z", "public": self.keys["a"]}
        good = {"agent": "y", "node": "y", "public": self.keys["b"]}
        before = (self.root("a") / "state.json").read_bytes()
        for content in ("", "[]", "{}", '{"agents": 1}',
                        json.dumps({"agents": [entry, entry]}),
                        json.dumps({"agents": [dict(entry, public="ssh-rsa x")]}),
                        json.dumps({"agents": [dict(entry, node="z/..")]}),
                        json.dumps({"agents": [dict(entry, agent="x\n")]}),
                        '{"agents": {}}', '{"agents": ""}', '{"agents": [], "agent": []}',
                        '{"agents": [], "agents": []}',
                        json.dumps({"agents": [good, dict(entry, more=1)]}),
                        json.dumps({"agents": [good, {"agent": "x", "node": "z"}]}),
                        json.dumps({"agents": [good, dict(
                            entry, public="ssh-ed25519 " + "A" * 68)]})):
            path = self.home / "bad.json"
            path.write_text(content)
            self.cli("a", "roster", str(path), code=2)
            self.assertEqual((self.root("a") / "state.json").read_bytes(), before, content)

    def test_a_long_body_is_refused_before_it_is_queued(self):
        for size, answer in ((16384, None), (16385, "too-large")):
            reply = self.cli("a", "post", "team", "--from", "bot-a", "--subject", "s",
                             "--body", "x" * size)
            self.assertEqual(reply.get("reason"), answer)
        pid, = (p["id"] for p in self.read("a"))
        self.carry("a", written=[pid])
        self.carry("b", taken=[pid])

    def test_the_audit_still_reads_a_root_with_posts(self):
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        self.carry("b", taken=[pid])
        for node in "ab":
            audit._check(audit._state(node, str(self.root(node))))

    def test_leaving_and_unknown(self):
        self.assertEqual(self.ok("b", "channel", "leave", "team")["channels"], [])
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        self.carry("b")
        reply = self.cli("b", "post", "team", "--from", "bot-b", "--subject", "x", "--body", "y")
        self.assertEqual(reply["reason"], "not-joined")
        self.assertEqual(self.cli("c", "posts", "other")["reason"], "not-joined")
        reply = self.cli("c", "post", "team", "--from", "bot-c", "--subject", "x", "--body", "y",
                         "--thread", "nothing")
        self.assertEqual(reply["reason"], "unknown-post")
        self.ok("b", "channel", "join", "team")
        self.carry("b", taken=[pid])

    def test_two_clones_post_at_the_same_time(self):
        from test_wake_across_git import GitMail
        fixture = GitMail()
        fixture.home, fixture.environment = self.home, self.environment
        fixture.repositories()
        posts = {node: self.post(node)["post"] for node in "ab"}
        self.carry("a", written=[posts["a"]], repo=fixture.a)
        self.carry("b", written=[posts["b"]], taken=[posts["a"]], repo=fixture.b)
        self.carry("a", taken=[posts["b"]], repo=fixture.a)
        for node in "ab":
            self.assertEqual({p["id"] for p in self.read(node)}, set(posts.values()))
        fixture.preserve()
