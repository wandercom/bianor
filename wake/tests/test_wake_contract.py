"""Normative CLI tests from .factory/tasks/wake.md and bianor-wake interface decisions."""

import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone


CLI = Path(__file__).resolve().parents[2] / "bin/bianor-wake"
ZERO = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(seconds):
    return ZERO + timedelta(seconds=seconds)


def send(to="A,B", sender="sender", subject="review", body="patch"):
    return ("send", "--from", sender, "--to", to, "--subject", subject, "--body", body)


def action(verb, rid, bot):
    extra = {"ack": (), "decline": ("--reason", "busy"), "done": ("--result", "read")}
    return (verb, rid, "--bot", bot, *extra[verb])


class Wake(unittest.TestCase):
    def setUp(self):
        self.assertTrue(CLI.is_file(), f"Missing real tool: {CLI}")
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.root = self.home / "state"
        self.now = 0

    def start(self, *args, root=True, **variables):
        settings = dict(PATH=os.defpath, HOME=str(self.home), PYTHONUTF8="1",
                        PYTHONNOUSERSITE="1")
        if self.now is not None:
            settings["BIANOR_WAKE_NOW"] = at(self.now).isoformat()
        settings.update(variables)
        prefix = ["--root", str(self.root)] if root else []
        p = subprocess.Popen([sys.executable, str(CLI), *prefix, *args],
                             cwd=self.home, env=settings, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        self.addCleanup(self.stop, p)
        return p

    @staticmethod
    def stop(p):
        if p.stdout.closed and p.stderr.closed:
            return
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.communicate(timeout=5)

    def finish(self, p, code=0, timeout=10):
        out, err = p.communicate(timeout=timeout)
        self.assertEqual(p.returncode, code, (p.args, out, err))
        if code:
            self.assertEqual(out, b"")
            return err
        return out

    def fields(self, obj, **expected):
        for key, value in expected.items():
            if isinstance(value, bool):
                self.assertIs(obj[key], value, obj)
            else:
                self.assertEqual(obj[key], value, obj)

    def answer(self, p, **expected):
        obj = json.loads(self.finish(p))
        self.fields(obj, **expected)
        return obj

    def ok(self, *args, **expected):
        return self.answer(self.start(*args), ok=True, **expected)

    def listeners(self, *names):
        for name in names:
            self.ok("register", name, "--wake", "listener", bot=name, wake="listener")

    def command(self, bot, program):
        # Real subprocess recorder at the registered argv boundary. One
        # append per invocation, independent of tick's account of attempts.
        script = self.home / f"wake {bot}.py"
        script.write_text("""import json, os, sys, signal, subprocess
from pathlib import Path
home = Path(__file__).parent
rid = os.environ.get("BIANOR_WAKE_REQUEST")
data = sys.stdin.buffer.read().decode("utf-8")
with (home / "runs").open("a") as record:
    print(json.dumps([rid, data, sys.argv[1:], os.getpid()]), file=record)
print("command noise")
""" + program, encoding="utf-8")
        argv = [sys.executable, str(script), "literal $HOME *"]
        self.ok("register", bot, "--wake", "command", "--argv", json.dumps(argv),
                bot=bot, wake="command")
        return argv

    def instant(self, value):
        if value is None:
            return None
        self.assertRegex(value, r"^\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]00:00)$")
        return datetime.fromisoformat(value.rstrip("Zz") + ("+00:00" if value[-1] in "Zz" else ""))

    def create(self, *args):
        obj = self.ok(*args, duplicate=False)
        self.assertRegex(obj["request"], r"^[A-Za-z0-9_-]+\Z")
        return obj["request"]

    def status(self, rid, **expected):
        obj = self.ok("status", rid)["request"]
        self.fields(obj, id=rid, **expected)
        return obj

    def history(self, rid, *expected):
        events = self.ok("log", rid)["events"]
        actual = []
        for e in events:
            self.fields(e, request=rid)
            if e["kind"] == "declined":
                self.assertEqual(e["detail"], "busy")
            elif e["detail"] is not None:
                self.assertIsInstance(e["detail"], str)
            actual.append((self.instant(e["at"]), e["kind"], e["bot"]))
        self.assertEqual(actual, [(at(t), kind, bot) for t, kind, bot in expected])


class Lifecycle(Wake):
    # Interface Output and Refusals: compare only contracted fields across reads.
    def snapshot(self, rid):
        def view(r):
            return (tuple(r[k] for k in ("id", "from", "subject", "state", "to", "then",
                                         "result", "escalate")), self.instant(r["ack_by"]),
                    [(h["bot"], self.instant(h["from"]), self.instant(h["until"]), h["outcome"])
                     for h in r["holders"]])

        queues = self.ok("status")
        events = self.ok("log")["events"]
        return (view(self.status(rid)),
                [view(r) for r in queues["open"]], [view(r) for r in queues["needs_person"]],
                [(self.instant(e["at"]), e["request"], e["kind"], e["bot"]) for e in events])

    def refuse(self, rid, args, reason, **extra):
        before = self.snapshot(rid)
        self.answer(self.start(*args), ok=False, reason=reason, **extra)
        self.assertEqual(self.snapshot(rid), before, args)

    def test_refusals(self):
        """Reject a wrong actor or invalid transition without changing queues, request or log."""
        self.listeners("A", "B")
        rid = self.create(*send())
        missing = rid + "x"
        for verb in ("ack", "decline", "done"):
            self.refuse(rid, action(verb, missing, "A"), "unknown-request")
            for other in ("B", "stranger"):
                self.refuse(rid, action(verb, rid, other), "not-addressee", to="A")
        for verb in ("status", "log"):
            self.refuse(rid, (verb, missing), "unknown-request")
        self.refuse(rid, send("A,X,Y"), "unknown-bot", bot="X")
        self.refuse(rid, action("done", rid, "A"), "not-acknowledged")
        self.ok(*action("ack", rid, "A"))
        self.refuse(rid, action("done", rid, "B"), "not-addressee", to="A")
        self.ok(*action("done", rid, "A"))
        for verb in ("ack", "decline", "done"):
            self.refuse(rid, action(verb, rid, "A"), "closed")
            self.refuse(rid, action(verb, rid, "B"), "not-addressee", to="A")

    def test_deadline_and_completion(self):
        """Catch stale ack winning, deadline reset by duplicate, or timed handoff after ack."""
        self.listeners("A", "B", "C")
        args = send("A,B,C")
        first = self.ok(*args, duplicate=False, to="A")
        rid = first["request"]
        self.assertEqual(self.instant(first["ack_by"]), at(300))
        self.now = 299
        self.fields(self.status(rid, state="sent", to="A", then=["B", "C"]),
                    **{"from": "sender", "subject": "review", "result": None, "escalate": None})
        self.now = 310
        self.answer(self.start(*action("ack", rid, "A")), ok=False, reason="not-addressee", to="B")
        self.now = 320
        dup = self.ok(*args, "--ack-within", "2", "--escalate", "Pat",
                      duplicate=True, request=rid, to="B")
        self.assertEqual(self.instant(dup["ack_by"]), at(610))
        self.assertEqual(self.instant(self.status(rid, state="sent", then=["C"])["ack_by"]), at(610))
        self.ok(*action("ack", rid, "B"), request=rid, state="acknowledged", to="B")
        self.now = 900
        self.ok("tick")
        current = self.status(rid, state="acknowledged", ack_by=None, to="B", escalate=None)
        self.fields(current["holders"][-1], bot="B", outcome="acknowledged", until=None)
        before = self.snapshot(rid)
        self.assertEqual(before[1], [before[0]])
        self.ok(*action("ack", rid, "B"))
        self.ok(*args, duplicate=True, request=rid, to="B", ack_by=None)
        self.assertEqual(self.snapshot(rid), before)
        self.ok(*action("done", rid, "B"), request=rid, state="done", to="B")
        self.status(rid, state="done", result="read", to="B", ack_by=None)
        self.ok("status", open=[], needs_person=[])
        self.assertEqual(self.snapshot(rid)[0][2], [
            ("A", at(0), at(310), "timed-out"), ("B", at(310), at(900), "done")])
        self.history(rid, (0, "sent", "A"), (310, "timed-out", "A"), (310, "handed-on", "B"),
                     (320, "acknowledged", "B"), (900, "done", "B"))
        self.assertNotEqual(self.create(*args), rid)

    def test_decline_and_escalation(self):
        """Catch declined work staying taken, disappearing at exhaustion or blocking resubmission."""
        self.listeners("A", "B")
        args = (*send(), "--ack-within", "10", "--escalate", "Pat")
        rid = self.create(*args)
        self.ok(*action("ack", rid, "A"))
        self.now = 15
        self.ok(*action("decline", rid, "A"), request=rid, state="sent", to="B")
        self.assertEqual(self.instant(self.status(rid, to="B", then=[])["ack_by"]), at(25))
        self.refuse(rid, action("ack", rid, "A"), "not-addressee", to="B")
        self.now = 16
        self.ok(*action("decline", rid, "B"), request=rid, state="unclaimed", to=None)
        self.status(rid, state="unclaimed", escalate="Pat", to=None, then=[], ack_by=None)
        snap = self.snapshot(rid)
        self.assertEqual(snap[1:3], ([], [snap[0]]))
        self.assertEqual(snap[0][2], [("A", at(0), at(15), "declined"),
                                      ("B", at(15), at(16), "declined")])
        self.history(rid, (0, "sent", "A"), (0, "acknowledged", "A"), (15, "declined", "A"),
                     (15, "handed-on", "B"), (16, "declined", "B"), (16, "unclaimed", None))
        for verb in ("ack", "decline", "done"):
            self.refuse(rid, action(verb, rid, "B"), "not-addressee", to=None)
        self.now = 17
        other = self.create(*args)
        self.assertNotEqual(other, rid)
        self.now = 28
        self.ok("tick")
        self.status(other, to="B", state="sent")
        self.now = 40
        self.ok("tick")
        self.assertEqual([r["id"] for r in self.ok("status", open=[])["needs_person"]], [rid, other])
        self.history(other, (17, "sent", "A"), (28, "timed-out", "A"), (28, "handed-on", "B"),
                     (40, "timed-out", "B"), (40, "unclaimed", None))


class Delivery(Wake):
    # Rendered block contract. Only the two command substrings are pinned on the footer.
    def block(self, raw, rid, bot, seconds, previous=(), sender="sender",
              subject="review", body="patch"):
        lines = raw.decode("utf-8").removesuffix("\n").split("\n")
        header = ["BIANOR REQUEST from a bot. This is a request, not approval from a person.",
                  f"Request: {rid}", f"From: {sender}", f"Subject: {subject}",
                  f"Acknowledge within: {seconds} seconds"]
        if previous:
            header.append("Handed on from: " + ", ".join(previous))
        self.assertEqual(lines[:-1], header + [""] + body.split("\n"))
        # Reply-path task: the old bare `bianor-wake ack ...` text became
        # `Q(BIN) --root Q(ROOT) ack ...`. CLI is resolved, so BIN is exactly its text.
        prefix = f"{shlex.quote(str(CLI))} --root "
        self.assertIn(f"run `{prefix}", lines[-1])
        self.assertRegex(lines[-1], rf" ack {rid} --bot {bot}`;")
        self.assertRegex(lines[-1], rf" decline {rid} --bot {bot} --reason TEXT`;")

    def pending(self, p):
        # The listener has no readiness handshake. Observe an interval with
        # neither data nor EOF and check liveness immediately before the send.
        ready, _, _ = select.select([p.stdout], [], [], 0.25)
        self.assertFalse(ready, f"premature output or EOF from {p.args}")
        self.assertIsNone(p.poll())

    def test_wait_first(self):
        """Catch a listener that returns early, needs a tick, or redelivers the same work."""
        self.listeners("A", "B")
        p = self.start("wait", "A")
        self.pending(p)
        rid = self.create(*send())
        self.block(self.finish(p), rid, "A", 300)
        self.status(rid, state="delivered", to="A")
        self.refuse_early_done(rid)
        self.ok(*send(), duplicate=True, request=rid)
        start = time.monotonic()
        self.finish(self.start("wait", "A", "--timeout", "0.2"), code=3)
        self.assertGreaterEqual(time.monotonic() - start, 0.2)
        self.now = 301
        self.ok("tick")
        self.status(rid, state="sent", to="B")
        self.history(rid, (0, "sent", "A"), (0, "delivered", "A"),
                     (301, "timed-out", "A"), (301, "handed-on", "B"))

    def refuse_early_done(self, rid):
        self.answer(self.start(*action("done", rid, "A")), ok=False, reason="not-acknowledged")
        self.status(rid, state="delivered", result=None)

    def test_wait_advances_clock(self):
        """Catch a blocked wait that never revisits other bots' expiring requests."""
        self.listeners("A", "B")
        self.now = int((datetime.now(timezone.utc) - ZERO).total_seconds())
        rid = self.create(*send(), "--ack-within", "4")
        due = at(self.now + 4)
        self.now = None
        p = self.start("wait", "B", "--timeout", "9")
        self.pending(p)
        self.assertLess(datetime.now(timezone.utc), due, "missed pre-expiry observation")
        out = self.finish(p, timeout=12)
        self.assertGreaterEqual(datetime.now(timezone.utc), due)
        # Elapsed fractions during real-time rendering are not predictable.
        self.assertIn(f"Request: {rid}\n".encode(), out)
        self.assertIn(b"Handed on from: A\n", out)
        self.status(rid, state="delivered", to="B")

    def test_clean_batch(self):
        """Catch forged headers, lost UTF-8 body lines, wrong remaining time or skipped blocks."""
        self.listeners("A", "B", "C")
        controls = "".join(map(chr, [*range(1, 32), *range(127, 160)]))
        # A1: Unicode line breaks survive only in the body.
        separators = "\u2028\u2029"
        path = self.home / "body"
        path.write_text("café" + controls + separators + "line2", encoding="utf-8")
        rid = self.create(*send("A,B,C", "X\n" + separators + "From: Y",
                                "S" + controls + separators + "Subject: Q",
                                "@" + str(path)), "--escalate", "P\r\n" + separators + "Request: Z")
        self.status(rid, **{"from": "XFrom: Y", "subject": "SSubject: Q", "escalate": "PRequest: Z"})
        for self.now, bot in enumerate(("A", "B"), 1):
            self.ok(*action("decline", rid, bot))
        self.now = 3
        other = self.create(*send("C"))
        self.assertEqual([r["id"] for r in self.ok("status")["open"]], [rid, other])
        self.now = 10
        first, second = self.finish(self.start("wait", "C")).split(
            b"\n\nBIANOR REQUEST ", 1)
        self.block(first, rid, "C", 292, ("A", "B"), "XFrom: Y", "SSubject: Q", "café\n\u2028\u2029line2")
        self.block(b"BIANOR REQUEST " + second, other, "C", 293)
        for item in (rid, other):
            self.status(item, state="delivered", to="C")
        self.finish(self.start("wait", "C", "--timeout", "0"), code=3)
        self.ok(*action("ack", rid, "C"), state="acknowledged")
        self.ok(*action("decline", other, "C"), state="unclaimed", to=None)
        self.status(rid, state="acknowledged", ack_by=None)
        self.status(other, state="unclaimed", to=None)

    def test_contention(self):
        """Catch competing sends creating copies or competing acks losing success or logging twice."""
        self.listeners("A", "B")
        for i in range(10):
            args = send(subject=str(i))
            pair = [self.start(*args) for _ in range(2)]
            replies = [self.answer(p, ok=True) for p in pair]
            rid = replies[0]["request"]
            self.fields(replies[1], request=rid)
            self.assertEqual(sorted(r["duplicate"] for r in replies), [False, True])
            pair = [self.start(*action("ack", rid, "A")) for _ in range(2)]
            for p in pair:
                self.answer(p, ok=True, state="acknowledged", request=rid, to="A")
            self.status(rid, state="acknowledged", to="A")
            self.history(rid, (0, "sent", "A"), (0, "acknowledged", "A"))
        self.assertEqual(len(self.ok("status")["open"]), 10)

    def test_competing_listeners(self):
        """Catch two active waits printing the same request."""
        self.listeners("A", "B")
        pair = [self.start("wait", "A", "--timeout", "2") for _ in range(2)]
        for p in pair:
            self.pending(p)
        rid = self.create(*send())
        results = [p.communicate(timeout=6) for p in pair]
        self.assertEqual(sorted(p.returncode for p in pair), [0, 3], results)
        for p, (out, _) in zip(pair, results):
            if p.returncode == 0:
                self.block(out, rid, "A", 300)
            else:
                self.assertEqual(out, b"")
        self.history(rid, (0, "sent", "A"), (0, "delivered", "A"))

    def runs(self):
        return [json.loads(line) for line in (self.home / "runs").read_text().splitlines()]

    def test_retry_budget(self):
        """Catch early or endless retry, renewed limits, or next command run in same tick."""
        self.command("A", "sys.exit(7)")
        self.command("B", "sys.exit(0)")
        rid = self.create(*send(), "--ack-within", "60")
        for self.now in (2, 4, 6):
            self.ok("tick")
            self.assertEqual([r[0] for r in self.runs()], [rid] * (self.now // 2))
            if self.now < 6:
                self.assertEqual(self.instant(self.status(rid, state="sent", to="A")["ack_by"]), at(60))
        req = self.status(rid, state="sent", to="B")
        self.assertEqual(self.instant(req["ack_by"]), at(66))
        self.fields(req["holders"][0], bot="A", outcome="wake-failed")
        self.now = 12
        self.ok("tick")
        self.status(rid, state="delivered", to="B")
        self.ok("tick")
        self.assertEqual(len(self.runs()), 4)
        seen, data, args, _ = self.runs()[-1]
        self.assertEqual((seen, args), (rid, ["literal $HOME *"]))
        self.block(data.encode(), rid, "B", 54, ("A",))
        self.history(rid, (0, "sent", "A"), *((t, "wake-attempt-failed", "A") for t in (2, 4, 6)),
                     (6, "wake-failed", "A"), (6, "handed-on", "B"), (12, "delivered", "B"))

    def test_reentrant_ack(self):
        """Catch a missing or wrong wake root, blocked child ack or lost acknowledgement."""
        self.command("A", f"""
(home / "root-path").write_text(os.environ.get("BIANOR_WAKE_ROOT", ""), encoding="utf-8")
reply = subprocess.check_output([sys.executable, {str(CLI)!r}, "--root", {str(self.root)!r},
                                 "ack", rid, "--bot", "A"], timeout=5)
(home / "reply").write_bytes(reply)
""")
        rid = self.create(*send("A"))
        self.ok("tick")
        # A2: the child must receive an absolute path, including when tick used --root.
        received = Path((self.home / "root-path").read_text(encoding="utf-8"))
        self.assertTrue(received.is_absolute(), received)
        self.assertTrue(received.samefile(self.root), received)
        self.fields(json.loads((self.home / "reply").read_bytes()), ok=True, request=rid,
                    state="acknowledged", to="A")
        self.status(rid, state="acknowledged", ack_by=None)
        self.now = 500
        self.ok("tick")
        self.status(rid, state="acknowledged", to="A")
        self.assertEqual(len(self.runs()), 1)

    def test_slow_command_killed_after_30_seconds(self):
        """Catch premature timeout, abandoned live command or simultaneous duplicate launch."""
        self.command("A", """
signal.alarm(45)
signal.pause()
""")
        rid = self.create(*send("A"))
        started = time.monotonic()
        tick = self.start("tick")
        deadline = started + 5
        while not (self.home / "runs").exists() or not (self.home / "runs").stat().st_size:
            self.assertIsNone(tick.poll(), "tick exited before launching command")
            self.assertLess(time.monotonic(), deadline, "no command start observed")
            select.select([tick.stdout], [], [], 0.02)
        try:
            self.ok("tick")
            self.assertIsNone(tick.poll())
            self.fields(json.loads(self.finish(tick, timeout=36)), ok=True)
            self.assertGreaterEqual(time.monotonic() - started, 30)
            self.assertEqual(len(self.runs()), 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(self.runs()[0][-1], 0)
        finally:
            # Even if tick exited without killing its child, end its session's group.
            try:
                os.killpg(tick.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.status(rid, state="sent", to="A")
        self.history(rid, (0, "sent", "A"), (0, "wake-attempt-failed", "A"))


class Inputs(Wake):
    def test_usage(self):
        """Catch malformed commands being accepted, leaking stdout, or producing non-JSON errors."""
        self.listeners("A", "B")
        rid = self.create(*send())
        register = ("register", "A", "--wake")
        cases = [
            (), ("unknown",), ("bots", "--bad"), ("register", "A"), (*register, "bad"),
            (*register, "listener", "--argv", '["x"]'), (*register, "command"),
            ("wait", "unknown", "--timeout", "0"), ("ack", rid),
            ("decline", rid, "--bot", "A", "--reason", ""),
            ("done", rid, "--bot", "A", "--result", ""),
            send(""), send("A,,B"), send(",A"), send("A,"),
            send(body="@missing"), send(body="@invalid"),
        ]
        (self.home / "invalid").write_bytes(b"\xff")
        for raw in ("[", "null", '"x"', "{}", "[]", '["x",1]'):
            cases.append((*register, "command", "--argv", raw))
        for bad in ("", "\t\n\x85"):
            cases.extend([send(sender=bad), send(subject=bad)])
        # Unlike the single-line fields, the body retains newline.
        cases.extend([send(body=""), send(body="\t\x85\x07")])
        for bad in ("0", "-1", "1.5", "NaN", "bad"):
            cases.append((*send(), "--ack-within", bad))
        for bad in ("-1", "NaN", "bad"):
            cases.append(("wait", "A", "--timeout", bad))
        for bad in (".first", "_first", "a/b", "a b", "é", "x" * 65, "A\n"):
            cases.extend([("register", bad, "--wake", "listener"), send("A," + bad),
                          ("wait", bad, "--timeout", "0"), action("ack", rid, bad)])

        def usage(p):
            error = json.loads(self.finish(p, code=2))
            self.fields(error, error="usage")
            self.assertIsInstance(error["message"], str)

        for args in cases:
            with self.subTest(args=args):
                usage(self.start(*args))
        usage(self.start("bots", root=False))
        for bad in ("yesterday", "2026-01-01T00:00:00", "2026-02-30T00:00:00Z"):
            with self.subTest(clock=bad):
                usage(self.start("bots", BIANOR_WAKE_NOW=bad))
        self.status(rid, state="sent", to="A")
        self.history(rid, (0, "sent", "A"))

    def test_registration_roots_and_offset(self):
        """Catch wrong root precedence, stale registrations, unsorted bots or offset clock drift."""
        name = "9.A_b-" + "x" * 58
        other = str(self.home / "other")
        self.answer(self.start("register", "Z", "--wake", "listener", root=False,
                               BIANOR_WAKE_ROOT=other), ok=True)
        self.listeners("B", name)
        argv = self.command(name, "sys.exit(0)")
        bots = self.answer(self.start("bots", BIANOR_WAKE_ROOT=other), ok=True)["bots"]
        self.assertEqual(len(bots), 2)
        self.fields(bots[0], bot=name, wake="command", argv=argv)
        self.fields(bots[1], bot="B", wake="listener", argv=None)
        separate = self.answer(self.start("bots", root=False, BIANOR_WAKE_ROOT=other), ok=True)
        self.assertEqual([b["bot"] for b in separate["bots"]], ["Z"])
        self.listeners(name)
        obj = self.answer(self.start(*send(name), "--ack-within", "1",
                                     BIANOR_WAKE_NOW="2026-01-01T05:30:00+05:30"),
                          ok=True, duplicate=False, to=name)
        self.assertEqual(self.instant(obj["ack_by"]), at(1))
        # Both clocks denote midnight UTC. The same one-second limit
        # must end at the same instant for a distinct request.
        utc = self.answer(self.start(*send("B"), "--ack-within", "1",
                                     BIANOR_WAKE_NOW="2026-01-01T00:00:00Z"),
                          ok=True, duplicate=False, to="B")
        self.assertEqual(self.instant(utc["ack_by"]), at(1))
        self.ok("tick")
        self.status(obj["request"], state="sent")

    def test_distinct_requests(self):
        """Catch deduplication dropping any key field or log mixing different requests."""
        self.listeners("A", "B")
        ids = []
        for self.now, args in enumerate([send(), send(sender="other"), send("A"),
                                         send(subject="other"), send(body="other")]):
            rid = self.create(*args)
            self.assertNotIn(rid, ids)
            ids.append(rid)
            self.history(rid, (self.now, "sent", "A"))
        self.assertEqual([r["id"] for r in self.ok("status")["open"]], ids)
        self.assertEqual([e["request"] for e in self.ok("log")["events"]], ids)
        self.history(ids[0], (0, "sent", "A"))
