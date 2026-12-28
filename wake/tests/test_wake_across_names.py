"""Across-machines §§1–3, Names and addresses."""

from test_wake_across_support import Across, action, send


class Names(Across):
    def test_identity(self):
        """Catch where creating a root or a second name replacing the first."""
        self.assertIsNone(self.ok("a", "where")["node"])
        self.assertFalse(self.root("a").exists())
        for bad in ("", "A", "a_b", "a/b", "é", "a\n", "a" * 33):
            with self.subTest(name=bad):
                self.cli("a", "node", bad, code=2)
        name = "a-" + "9" * 30
        for _ in range(2):
            self.assertEqual(self.cli("a", "node", name), dict(ok=True, node=name))
        self.assertEqual(self.cli("a", "node", "b"),
                         dict(ok=False, reason="node-already-named", node=name))
        self.assertEqual(self.ok("a", "where")["node"], name)

    def test_peers(self):
        """Catch duplicates, self-peering or a list lost on naming."""
        self.cli("a", "peer", "add", "UP", code=2)
        for peer, names in [("z", ["z"]), ("b", ["b", "z"]), ("z", ["b", "z"])]:
            self.assertEqual(self.ok("a", "peer", "add", peer)["peers"], names)
        self.assertEqual(self.ok("a", "peers"), dict(ok=True, node=None, peers=["b", "z"]))
        self.assertIsNone(self.ok("a", "where")["node"])
        self.ok("a", "node", "a")
        self.assertEqual(self.cli("a", "peer", "add", "a"), dict(ok=False, reason="own-node"))
        for _ in range(2):
            self.assertEqual(self.ok("a", "peer", "remove", "b")["peers"], ["z"])
        self.assertEqual(self.ok("a", "peers"), dict(ok=True, node="a", peers=["z"]))

    def test_validation(self):
        """Catch partial sends, checking local bots first globally or counting characters."""
        self.listen("a")
        self.cli("a", "carry", "--mail", self.mail, code=2)
        self.assertEqual(self.cli("a", *send("X@b")), dict(ok=False, reason="no-node"))
        self.pair()
        before = self.snapshot("a")
        for bad in ("@b", "X@", "X@b@c", "X@A", ".X@b", "X@" + "a" * 33):
            self.cli("a", *send("X," + bad), code=2)
        self.assertEqual(self.cli("a", *send("Y,X@c")), dict(ok=False, reason="unknown-bot", bot="Y"))
        self.assertEqual(self.cli("a", *send("X@c,Y")), dict(ok=False, reason="unknown-peer", node="c"))
        body = self.home / "large"
        body.write_bytes(("é" * 131073).encode())
        self.assertEqual(self.cli("a", *send("X,Y@b", body="@" + str(body))),
                         dict(ok=False, reason="too-large"))
        self.assertEqual(self.snapshot("a"), before)
        self.assertEqual(before[0]["open"], [])

    def test_namesake(self):
        """Catch a local listener, command or reply claiming a remote turn."""
        self.pair()
        self.listen("a")
        self.listen("a", "Y")
        sent = self.ok("a", *send("X@a,X@b,Y"))
        rid = sent["request"]
        self.assertEqual(sent["to"], "X")
        self.assertEqual(self.status("a", rid)["then"], ["X@b", "Y"])
        self.reply("a", "decline", rid)
        row = self.status("a", rid)
        self.assertEqual(row["to"], "X@b")
        self.assertEqual([h["bot"] for h in row["holders"]], ["X", "X@b"])
        self.assertEqual(self.raw("a", "wait", "X", "--timeout", "0.1", code=3), "")
        record = self.recorder("a")
        self.ok("a", "tick")
        self.assertFalse(record.exists())
        for verb in ("ack", "decline", "done"):
            self.assertIs(self.cli("a", *action(verb, rid, "X"))["ok"], False)
        self.assertEqual(self.status("a", rid), row)
