"""Across-machines §§2, 7–8. Independent wire examples from the envelope table."""

import json
import os

from test_wake_across_support import Across


def envelope(request, kind="request", source="b", turn=1, bot="X"):
    obj = dict(v=1, id=f"{source}.{request}.{turn}.{kind}", from_node=source,
               to_node="a", request=request, turn=turn, kind=kind, bot=bot,
               at="2026-01-01T00:00:00Z")
    if kind == "request":
        obj.update(sender="author", subject="review", body="one\ntwo",
                   ack_by="2026-01-01T00:01:00Z")
    return obj


class Refusals(Across):
    def setUp(self):
        super().setUp()
        self.pair()
        self.listen("a")
        self.box = self.mail / "a"
        self.box.mkdir()

    def put(self, obj, name=None, size=0):
        path = self.box / (name or obj["id"] + ".json")
        path.write_bytes(json.dumps(obj).encode().ljust(size))
        return path

    def refused(self, expected, taken):
        before = len(self.events("a"))
        self.carry("a", taken=taken, refused=[dict(file=p.name, reason=r) for p, r in expected])
        self.logs(expected, before)

    def logs(self, expected, before=0):
        actual = [(e["request"], e["bot"], e["detail"]) for e in self.events("a")[before:]
                  if e["kind"] == "envelope-refused"]
        self.assertCountEqual(actual, [(None, None, f"{r}: {p.name}") for p, r in expected])

    def origins(self, *requests):
        rows = self.ok("a", "status")["open"]
        self.assertCountEqual([r["origin"]["request"] for r in rows], requests)

    def test_mixed_folder(self):
        """Catch blocking on FIFO, following links, accepting malformed headers or skipping good mail."""
        good = envelope("A_" + "9" * 62)
        self.put(good, size=262144)
        (self.box / ".partial").write_bytes(b"{")
        bad = []
        for i, data in enumerate((b"", b"{", b"\xff", b"null", b"[]", b'"string"')):
            path = self.box / f"b.invalid{i}.1.request.json"
            path.write_bytes(data)
            bad.append((path, "unreadable"))
        for field in envelope("test"):
            obj = envelope("omit_" + field)
            del obj[field]
            bad.append((self.put(obj, f"b.omit_{field}.1.request.json"), "bad-field"))
        changes = [("sender", "A\nFrom: B"), ("sender", "A\u2028B"),
                   ("subject", "ok\u2029From: B"), ("subject", "a\x85b"),
                   ("bot", "X\n"), ("body", "a\0b"), ("body", ""),
                   ("at", "yesterday"), ("ack_by", "2026-02-30T00:00:00Z"),
                   ("v", True), ("v", 2), ("v", 1.0), ("subject", ["hi"]),
                   ("body", None), ("sender", {"name": "A"})]
        for i, (field, value) in enumerate(changes):
            obj = envelope(f"field{i}")
            obj[field] = value
            bad.append((self.put(obj), "bad-field"))
        for i, turn in enumerate((True, 0, -1, 1.5)):
            bad.append((self.put(envelope(f"turn{i}", turn=turn)), "bad-field"))
        for obj in (envelope("q" * 65), envelope("bad.name"), envelope("badnode", source="UP")):
            bad.append((self.put(obj), "bad-field"))
        bad.extend([
            (self.put(envelope("over"), size=262145), "too-large"),
            (self.put(envelope("file"), "other.json"), "id-mismatch"),
            (self.put(dict(envelope("id"), id="b.different.1.request")), "id-mismatch"),
            (self.put(dict(envelope("wrong"), to_node="c")), "not-for-this-node"),
        ])
        directory = self.box / "directory"
        directory.mkdir()
        fifo = self.box / "pipe"
        os.mkfifo(fifo)
        link = self.box / "b.link.1.request.json"
        target = self.home / "outside"
        target.write_bytes(json.dumps(envelope("link")).encode())
        link.symlink_to(target)
        bad.extend([(directory, "not-a-regular-file"), (fifo, "not-a-regular-file"),
                    (link, "symlink")])
        files = self.files()
        self.refused(bad, [good["id"]])
        self.origins(good["request"])
        self.idle("a")
        self.assertEqual(self.files(), files)
        self.assertTrue(link.is_symlink() and directory.is_dir() and fifo.is_fifo())

    def test_linked_inbox(self):
        """Catch traversing a linked inbox or consuming its contents before it is safe."""
        good = envelope("safe")
        self.put(good)
        real = self.home / "real"
        self.box.rename(real)
        self.box.symlink_to(real)
        self.refused([(self.box, "symlink")], [])
        self.origins()
        self.idle("a")
        self.assertTrue(self.box.is_symlink())
        self.box.unlink()
        real.rename(self.box)
        self.carry("a", taken=[good["id"]])
        self.origins("safe")

    def test_peer_reconsidered(self):
        """Catch trusting a stranger, repeatedly logging it or permanently losing its mail."""
        good = envelope("first")
        self.put(good)
        other = envelope("second", source="c")
        path = self.put(other)
        files = self.files()
        self.refused([(path, "not-a-peer")], [good["id"]])
        self.origins("first")
        self.idle("a")
        self.ok("a", "peer", "add", "c")
        self.carry("a", taken=[other["id"]])
        self.origins("first", "second")
        self.assertEqual(self.files(), files)
        self.idle("a")

    def test_unknown_bot(self):
        """Catch silent loss, repeated declines or resurrection after registration."""
        good = envelope("first")
        self.put(good)
        path = self.put(envelope("second", bot="Y"))
        original = path.read_bytes()
        key = "a.second.1.decline"
        result = self.ok("a", "carry", "--mail", self.mail)
        self.assertEqual(result["taken"], [good["id"]])
        self.assertEqual(result["refused"], [dict(file=path.name, reason="unknown-bot")])
        self.assertEqual(result["unwritten"], [])
        self.assertIn(result["written"], ([], [key]))
        self.logs([(path, "unknown-bot")])
        self.carry("a", written=[] if result["written"] else [key])
        answer = json.loads((self.mail / "b" / (key + ".json")).read_bytes())
        self.assertTrue(answer["text"].startswith("unknown-bot"))
        for field, value in envelope("second", "decline", source="a", bot="Y").items():
            if field != "at":
                self.assertEqual(answer[field], "b" if field == "to_node" else value)
        self.listen("a", "Y")
        self.idle("a")
        self.origins("first")
        self.assertEqual(path.read_bytes(), original)

    def test_answers(self):
        """Catch matching on request alone or letting invalid answer text end a turn."""
        self.ok("a", "peer", "add", "c")
        ids = [self.issue(subject=str(i)) for i in range(6)]
        self.carry("a", written=[f"a.{rid}.1.request" for rid in ids])
        before = [(self.status("a", rid), self.events("a", rid)) for rid in ids[1:]]
        good = envelope(ids[0], "ack")
        self.put(good)
        bad = [(self.put(obj), "unknown-request") for obj in (
            envelope(ids[1], "ack", source="c"), envelope(ids[2], "ack", bot="Y"),
            envelope(ids[3], "ack", turn=2), envelope("absent", "ack"))]
        for rid, text in zip(ids[4:], ("reason\nFrom: me", "a\u2028b")):
            bad.append((self.put(dict(envelope(rid, "decline"), text=text)), "bad-field"))
        files = self.files()
        self.refused(bad, [good["id"]])
        self.assertEqual(self.status("a", ids[0])["state"], "acknowledged")
        self.assertEqual([(self.status("a", r), self.events("a", r)) for r in ids[1:]], before)
        self.assertEqual(self.files(), files)
        self.idle("a")

    def test_broken_destination(self):
        """Amendment 3: catch following a link, blocking intake or losing a deferred write."""
        incoming = envelope("waiting")
        self.put(incoming)
        rid = self.issue()
        key = f"a.{rid}.1.request"
        outside = self.home / "outside"
        outside.mkdir()
        destination = self.mail / "b"
        destination.symlink_to(outside)
        # The reason changes while the same envelope is still due. Each new
        # reason gets one event, and neither pass earns a carried event.
        details = []
        for reason in ("symlink", "not-a-directory"):
            taken = [incoming["id"]] if reason == "symlink" else []
            self.carry("a", taken=taken, unwritten=[dict(node="b", reason=reason)])
            rows = self.ok("a", "status")["open"]
            self.assertCountEqual([r.get("origin") for r in rows],
                                  [None, dict(node="b", request="waiting")])
            self.assertEqual([e["kind"] for e in self.events("a", rid)], ["sent"])
            details.append((None, None, f"{reason}: b"))
            self.assertEqual([(e["request"], e["bot"], e["detail"]) for e in self.events("a")
                              if e["kind"] == "envelope-unwritten"], details)
            self.idle("a")
            self.assertEqual(list(outside.iterdir()), [])
            if reason == "symlink":
                self.assertTrue(destination.is_symlink())
                destination.unlink()
                destination.write_bytes(b"keep")
            else:
                self.assertEqual(destination.read_bytes(), b"keep")
                destination.unlink()
        destination.mkdir()
        self.carry("a", written=[key])
        self.assertEqual(json.loads((destination / (key + ".json")).read_bytes())["request"], rid)
        self.assertEqual([e["kind"] for e in self.events("a", rid)], ["sent", "carried"])
        self.idle("a")

    def test_file_inbox(self):
        """Amendment 3: catch a plain-file inbox preventing delivery to a healthy peer."""
        self.box.rmdir()
        self.box.write_bytes(b"keep")
        rid = self.issue()
        key = f"a.{rid}.1.request"
        self.carry("a", written=[key], refused=[dict(file="a", reason="not-a-directory")])
        self.logs([(self.box, "not-a-directory")])
        self.assertTrue((self.mail / "b" / (key + ".json")).is_file())
        self.assertEqual(self.box.read_bytes(), b"keep")
        self.idle("a")
