"""A shared channel among three machines that trust one roster, over a folder and over Git."""
import json

import test_wake_across_git
import test_wake_across_support
from test_wake_across_support import BODY
from test_wake_contract import send
from wake import audit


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
        pid = self.post("a")["post"]
        self.carry("a", written=[pid])
        good = json.loads(self.file(pid).read_text())
        cases = []
        for number, (reason, change) in enumerate((
                ("bad-signature", {"body": "changed"}),
                ("bad-signature", {"thread": pid}),
                ("bad-signature", {"bot": "bot-a"}),
                ("unknown-key", {"bot": "someone"}),
                ("unsigned", {"bot": "someone", "signature": None}),
                ("bad-signature", {"signature": None}))):
            fake = dict(good, request="r-%010d" % number, **change)
            fake["id"] = "a.%s.1.post" % fake["request"]
            if fake["signature"] is None:
                del fake["signature"]
            self.file(fake["id"]).write_text(json.dumps(fake))
            cases.append({"file": fake["id"] + ".json", "reason": reason})
        other = self.mail / "channel.other"
        other.mkdir()
        (other / (pid + ".json")).write_text(json.dumps(good))
        self.ok("b", "channel", "join", "other")
        cases.append({"file": pid + ".json", "reason": "not-for-this-node"})
        self.carry("b", taken=[pid], refused=cases)
        self.assertEqual([p["id"] for p in self.read("b")], [pid])
        self.assertEqual(self.ok("b", "posts", "other")["posts"], [])
        self.carry("b")

    def test_an_agent_taken_off_the_roster_is_no_longer_believed(self):
        early = self.post("a")["post"]
        self.carry("a", written=[early])
        self.carry("b", taken=[early])
        self.assertEqual(self.apply("bc", at="bc")["b"]["removed"], ["bot-a@a"])
        late = self.post("a")["post"]
        self.carry("a", written=[late])
        self.carry("b", refused=[{"file": late + ".json", "reason": "not-a-peer"}])
        self.assertEqual([p["id"] for p in self.read("b")], [early])
        self.ok("b", "peer", "add", "a")
        self.carry("b", refused=[{"file": late + ".json", "reason": "revoked-key"}])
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
        self.carry("b", refused=[{"file": pid + ".json", "reason": "bad-signature"}])
        self.carry("b")
        self.assertEqual(self.apply("abc", at="b")["b"]["changed"], ["bot-a@a"])
        self.carry("b", taken=[pid])

    def test_a_revoked_author_posts_nothing_that_was_waiting(self):
        self.post("a")
        self.ok("a", "key", "revoke", "bot-a")
        self.carry("a")
        self.assertFalse((self.mail / "channel.team").exists())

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
        before = self.ok("a", "peers")
        for content in ("", "[]", "{}", '{"agents": 1}',
                        json.dumps({"agents": [entry, entry]}),
                        json.dumps({"agents": [dict(entry, public="ssh-rsa x")]}),
                        json.dumps({"agents": [dict(entry, node="z/..")]}),
                        json.dumps({"agents": [dict(entry, agent="x\n")]})):
            path = self.home / "bad.json"
            path.write_text(content)
            self.cli("a", "roster", str(path), code=2)
        self.assertEqual(self.ok("a", "peers"), before)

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


class GitChannel(test_wake_across_git.GitMail):
    def test_two_clones_post_at_the_same_time(self):
        self.repositories()
        keys = {}
        for node in "ab":
            self.ok(node, "node", node)
            keys[node] = self.ok(node, "key", "create", "bot-" + node)["public"]
            self.ok(node, "channel", "join", "team")
        path = self.home / "roster.json"
        path.write_text(json.dumps({"agents": [
            {"agent": "bot-" + n, "node": n, "public": keys[n]} for n in "ab"]}))
        posts = {}
        for node in "ab":
            self.ok(node, "roster", str(path))
            posts[node] = self.ok(node, "post", "team", "--from", "bot-" + node,
                                  "--subject", "s", "--body", BODY)["post"]
        self.carry("a", written=[posts["a"]], repo=self.a)
        self.carry("b", written=[posts["b"]], taken=[posts["a"]], repo=self.b)
        self.carry("a", taken=[posts["b"]], repo=self.a)
        for node in "ab":
            self.assertEqual({p["id"] for p in self.ok(node, "posts", "team")["posts"]},
                             set(posts.values()))
        self.preserve()
