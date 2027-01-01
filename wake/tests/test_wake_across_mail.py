"""Across-machines §§2, 4–6, 8. Plain folder and sender-owned turns."""

import errno
import json
import os
import select
import shlex
import subprocess
import time

from test_wake_across_support import Across, BODY, at


class Mail(Across):
    def setUp(self):
        super().setUp()
        self.pair()

    def exchange(self, rid, turn=1):
        key = f"a.{rid}.{turn}.request"
        self.carry("a", written=[key])
        self.carry("b", taken=[key])
        copy, = self.ok("b", "status")["open"]
        self.assertEqual(copy["origin"], {"node": "a", "request": rid})
        return copy["id"]

    def wire(self, node, rid, kind, **extra):
        source = "b" if node == "a" else "a"
        key = f"{source}.{rid}.1.{kind}"
        path = self.mail / node / (key + ".json")
        data = path.read_bytes()
        self.assertLessEqual(len(data), 262144)
        obj = json.loads(data.decode())
        self.assertIs(type(obj["v"]), int)
        self.assertIs(type(obj["turn"]), int)
        for field, value in dict(v=1, id=key, request=rid, turn=1, kind=kind,
                                 from_node=source, to_node=node, bot="X", **extra).items():
            self.assertEqual(obj[field], value, field)
        self.assertEqual(self.instant(obj["at"]), at(self.now[source]))
        if kind == "request":
            self.assertEqual(self.instant(obj["ack_by"]), at(60))
        return data

    def block(self, text, copy):
        lines = text.splitlines()
        self.assertEqual(lines[:5], [
            "BIANOR REQUEST from a bot. This is a request, not approval from a person.",
            "Request: " + copy, "From: sender@a",
            "Trust: NOT SIGNED. Nothing shows that sender@a wrote this. Anyone who can write to "
            "the mail folder could have.", "Subject: review"])
        self.assertIn("\n\n" + BODY + "\n", text)
        where = self.ok("b", "where")
        self.assertEqual(where["root"], str(self.root("b")))
        prefix = [where["bin"], "--root", where["root"]]
        self.assertEqual([shlex.split(s) for s in lines[-1].split("`")[1::2]], [
            prefix + ["ack", copy, "--bot", "X"],
            prefix + ["decline", copy, "--bot", "X", "--reason", "TEXT"],
            prefix + ["done", copy, "--bot", "X", "--result", "TEXT"]])

    def test_carry_closed_reader_writes_request_once(self):
        rid = self.issue()
        carry = self.launch("a", "carry", "--mail", self.mail)
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            carry["stdout"] = pipe
            result = subprocess.run(**carry, timeout=20)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, b"")

        # The report failed after the envelope and its event were committed.
        self.wire("b", rid, "request", sender="sender", subject="review", body=BODY)
        events = self.events("a", rid)
        self.assertEqual([event["kind"] for event in events], ["sent", "carried"])
        self.assertEqual(events[-1]["detail"], f"a.{rid}.1.request")
        self.idle("a")

    def test_listener(self):
        """Catch rewritten mail, duplicate delivery, wrong reply paths or lost results."""
        self.listen("b")
        rid = self.issue()
        self.now.update(a=10, b=20)
        copy = self.exchange(rid)
        data = self.wire("b", rid, "request", sender="sender", subject="review", body=BODY)
        key = f"a.{rid}.1.request"
        original = self.status("a", rid)
        self.assertNotIn("origin", original)
        self.assertEqual(original["state"], "sent")
        sent, carried = self.events("a", rid)
        self.assertEqual((sent["kind"], sent["bot"]), ("sent", "X@b"))
        self.assertEqual((carried["kind"], carried["bot"], carried["detail"]),
                         ("carried", "X@b", key))
        row = self.status("b", copy)
        self.assertEqual((row["from"], row["to"], row["then"], row["escalate"]),
                         ("sender@a", "X", [], None))
        self.assertEqual(self.instant(row["ack_by"]), at(60))
        self.idle("a")
        self.idle("b")
        self.block(self.raw("b", "wait", "X", "--timeout", "1"), copy)
        self.assertEqual(self.status("b", copy)["state"], "delivered")
        self.reply("b", "ack", copy)
        self.reply("b", "done", copy)
        ids = [f"b.{rid}.1.{k}" for k in ("ack", "done")]
        self.carry("b", written=ids)
        self.wire("a", rid, "ack")
        self.wire("a", rid, "done", text="read")
        self.now["a"] = 30
        self.carry("a", taken=ids)
        result = self.status("a", rid)
        self.assertEqual((result["state"], result["result"]), ("done", "read"))
        self.assertEqual([(e["kind"], e["bot"]) for e in self.events("a", rid)[2:]],
                         [("acknowledged", "X@b"), ("done", "X@b")])
        self.idle("b")
        self.idle("a")
        self.assertEqual((self.mail / "b" / (key + ".json")).read_bytes(), data)

    def test_command_decline(self):
        """Catch a skipped/duplicate command or decline failing to reach the next local bot."""
        record = self.recorder("b")
        self.listen("a", "Y")
        rid = self.issue("X@b,Y")
        self.ok("a", "peer", "remove", "b")
        self.carry("a")
        self.assertEqual(self.files(), {})
        self.ok("a", "peer", "add", "b")
        copy = self.exchange(rid)
        self.ok("b", "tick")
        self.block(record.read_text(encoding="utf8"), copy)
        self.assertEqual(self.status("b", copy)["state"], "delivered")
        before = record.read_bytes()
        self.carry("b")
        self.ok("b", "tick")
        self.assertEqual(record.read_bytes(), before)
        self.reply("b", "decline", copy)
        self.ok("b", "peer", "remove", "a")
        self.carry("b")
        self.assertFalse(any(p.parts[0] == "a" for p in self.files()))
        self.ok("b", "peer", "add", "a")
        answer = f"b.{rid}.1.decline"
        self.carry("b", written=[answer])
        self.wire("a", rid, "decline", text="busy")
        self.now["a"] = 25
        self.carry("a", taken=[answer])
        row = self.status("a", rid)
        self.assertEqual((row["to"], self.instant(row["ack_by"])), ("Y", at(85)))
        decline, hand = self.events("a", rid)[2:]
        self.assertEqual((decline["kind"], decline["bot"], decline["detail"]),
                         ("declined", "X@b", "busy"))
        self.assertEqual((hand["kind"], hand["bot"]), ("handed-on", "Y"))

    def test_unordered(self):
        """Catch dropping, refusing or applying done before ack."""
        self.listen("b")
        rid = self.issue()
        copy = self.exchange(rid)
        self.reply("b", "ack", copy)
        self.reply("b", "done", copy)
        ack, done = [f"b.{rid}.1.{k}" for k in ("ack", "done")]
        self.carry("b", written=[ack, done])
        # Simulate a second share seeing only done, then both, without editing originals.
        source = self.mail / "a"
        self.mail = self.home / "replica"
        inbox = self.mail / "a"
        inbox.mkdir(parents=True)
        for name in (done, ack):
            path = name + ".json"
            (inbox / path).write_bytes((source / path).read_bytes())
            if name == done:
                self.idle("a")
                self.assertEqual(self.status("a", rid)["state"], "sent")
        self.carry("a", taken=[ack, done])
        self.assertEqual(self.status("a", rid)["result"], "read")

    def test_ack_sticks(self):
        """Catch an on-time ack failing to stop the sender's hand-over."""
        self.listen("b")
        rid = self.issue()
        copy = self.exchange(rid)
        self.reply("b", "ack", copy)
        key = f"b.{rid}.1.ack"
        self.carry("b", written=[key])
        self.now["a"] = 59
        self.carry("a", taken=[key])
        self.now["a"] = 100
        self.assertEqual(self.status("a", rid)["state"], "acknowledged")

    def test_late(self):
        """Catch using the receiver's ack time or applying mail before due hand-overs."""
        self.listen("b")
        self.listen("a")
        rid = self.issue("X@b,X")
        copy = self.exchange(rid)
        self.now["b"] = 5
        self.reply("b", "ack", copy)
        self.reply("b", "done", copy)
        ids = [f"b.{rid}.1.{k}" for k in ("ack", "done")]
        self.carry("b", written=ids)
        self.now["a"] = 61
        self.carry("a", taken=ids)
        row = self.status("a", rid)
        self.assertEqual((row["state"], row["to"], row["result"], self.instant(row["ack_by"])),
                         ("sent", "X", None, at(121)))
        events = self.events("a", rid)[2:]
        self.assertEqual([(e["kind"], e["bot"]) for e in events], [
            ("timed-out", "X@b"), ("handed-on", "X"),
            ("late-answer", "X@b"), ("late-answer", "X@b")])
        for e, kind in zip(events[2:], ("ack", "done")):
            self.assertTrue(e["detail"].startswith(kind))
        self.idle("a")

    def test_uncarried(self):
        """Catch restarting a limit at carry or writing stale turn one instead of turn two."""
        self.listen("b")
        rid = self.issue("Y@b,X@b")
        self.now["a"] = 61
        self.now["b"] = 122
        key = f"a.{rid}.2.request"
        self.carry("a", written=[key])
        path = self.mail / "b" / (key + ".json")
        self.assertEqual(list(self.files()), [path.relative_to(self.mail)])
        self.assertEqual(self.instant(json.loads(path.read_bytes())["ack_by"]), at(121))
        self.carry("b", taken=[key])
        self.assertEqual(self.ok("b", "status")["needs_person"], [])
        self.assertEqual(self.ok("b", "status")["open"], [])
        # Closed copies leave both queues. Find the only local request via its log.
        copy, = {e["request"] for e in self.events("b") if e["request"] is not None}
        expired = self.status("b", copy)
        self.assertEqual(expired["origin"], dict(request=rid, node="a"))
        self.assertEqual(expired["state"], "unclaimed")
        self.assertEqual(self.raw("b", "wait", "X", "--timeout", "0.1", code=3), "")
        self.carry("b")
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.status("a", rid)["state"], "sent")
        self.now["a"] = 122
        pending, = self.ok("a", "status")["needs_person"]
        self.assertEqual((pending["id"], pending["state"], pending["escalate"]),
                         (rid, "unclaimed", "Pat"))

    def test_second_turn(self):
        """Catch an imported request answering as turn one after a local hand-over."""
        self.listen("a", "Y")
        self.listen("b")
        rid = self.issue("Y,X@b")
        self.ok("a", "decline", rid, "--bot", "Y", "--reason", "away")
        copy = self.exchange(rid, turn=2)
        self.reply("b", "ack", copy)
        key = f"b.{rid}.2.ack"
        self.carry("b", written=[key])
        obj = json.loads((self.mail / "a" / (key + ".json")).read_bytes())
        self.assertEqual((obj["request"], obj["turn"], obj["bot"]), (rid, 2, "X"))
        self.carry("a", taken=[key])
        row = self.status("a", rid)
        self.assertEqual((row["state"], row["to"]), ("acknowledged", "X@b"))

    def test_receiver_timeout(self):
        """Catch a receiver escalating imported work or sending a fabricated answer."""
        self.listen("b")
        rid = self.issue()
        copy = self.exchange(rid)
        self.now["b"] = 61
        self.carry("b")
        self.assertEqual(self.status("b", copy)["state"], "unclaimed")
        self.assertEqual(self.ok("b", "status")["needs_person"], [])
        self.assertEqual(len(self.files()), 1)

    def test_loop(self):
        """Catch a one-shot loop, swallowed pass errors, noisy idle passes or abrupt SIGTERM."""
        missing = self.home / "later"
        args = ("carry", "--mail", missing)
        self.assertEqual(self.cli("a", *args, code=1)["error"], "mail")
        for interval in ("0", "86401", "NaN"):
            self.cli("a", "carry", "--mail", self.mail, "--every", interval, code=2)
        rid = self.issue()
        key = f"a.{rid}.1.request"
        with subprocess.Popen(**self.launch("a", *args, "--every", "0.1")) as p:
            try:
                self.assertEqual(self.read_line(p.stderr)["error"], "mail")
                # Install the broken destination atomically so the loop cannot
                # observe a healthy share before the unwritten-only pass.
                (self.mail / "b").write_bytes(b"blocked")
                self.mail.rename(missing)
                self.assertEqual(self.read_line(p.stdout), dict(
                    ok=True, written=[], taken=[], refused=[],
                    unwritten=[dict(node="b", reason="not-a-directory")]))
                (missing / "b").unlink()
                self.assertEqual(self.read_line(p.stdout),
                                 dict(ok=True, written=[key], taken=[], refused=[], unwritten=[]))
                self.assertTrue((missing / "b" / (key + ".json")).is_file())
                p.terminate()
                out, _ = p.communicate(timeout=5)
                self.assertEqual((p.returncode, out), (0, b""))
            finally:
                if p.poll() is None:
                    p.kill()

    def read_line(self, pipe):
        deadline = time.monotonic() + 10
        line = bytearray()
        while not line.endswith(b"\n"):
            self.assertTrue(select.select([pipe], [], [], max(0, deadline-time.monotonic()))[0],
                            f"no complete loop line: {line!r}")
            chunk = os.read(pipe.fileno(), 1)
            self.assertTrue(chunk, line)
            line.extend(chunk)
        return json.loads(line)

    def test_oversize_answer(self):
        """Amendment 3: catch closing an imported request with an undeliverable answer."""
        self.listen("b")
        rid = self.issue()
        copy = self.exchange(rid)
        for verb, option in (("decline", "--reason"), ("done", "--result")):
            if verb == "done":
                self.reply("b", "ack", copy)
            before = self.snapshot("b"), self.status("b", copy), self.files()
            try:
                answer = self.cli("b", verb, copy, "--bot", "X", option, "é" * 150000)
            except OSError as exc:
                # Some POSIX kernels cap a single argv entry below the wire limit.
                if exc.errno == errno.E2BIG:
                    self.skipTest("kernel cannot pass a 300000-byte answer argument")
                raise
            self.assertEqual(answer, dict(ok=False, reason="too-large"))
            self.assertEqual((self.snapshot("b"), self.status("b", copy), self.files()), before)
        self.reply("b", "done", copy)
        answers = [f"b.{rid}.1.{kind}" for kind in ("ack", "done")]
        self.carry("b", written=answers)
        self.carry("a", taken=answers)
        self.assertEqual(self.status("a", rid)["result"], "read")
