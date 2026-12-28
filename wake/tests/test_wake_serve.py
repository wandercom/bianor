"""wake-real §1 and serve decisions. Observe the pipe before any log reader can tick."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[2]
HEADER = "BIANOR REQUEST from a bot. This is a request, not approval from a person."
BODY = "Review café\nsecond line"


class WakeCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.root = self.home / "root"
        self.options = dict(cwd=self.home, env={
            "HOME": scratch.name, "PYTHONUTF8": "1",
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
        })
        self.cli = [sys.executable, str(REPO / "bin/bianor-wake"), "--root", str(self.root)]

    def wake(self, *args):
        p = subprocess.run(self.cli + list(args), **self.options, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def send(self, argv=None, backup=False, limit=300):
        if argv:
            self.wake("register", "A", "--wake", "command", "--argv", json.dumps(argv))
        else:
            self.wake("register", "A", "--wake", "listener")
        if backup:
            self.wake("register", "B", "--wake", "listener")
        sent = self.wake("send", "--from", "writer", "--to", "A,B" if backup else "A",
                         "--subject", "Review", "--body", BODY, "--ack-within", str(limit))
        self.ack_by = datetime.fromisoformat(sent["ack_by"].replace("Z", "+00:00"))
        return sent["request"]

    def start(self, *args):
        self.pending = b""
        self.events = []
        self.server = subprocess.Popen(self.cli + ["serve", *args], **self.options,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
        self.addCleanup(self.reap)

    def reap(self):
        if self.server.poll() is None:
            self.server.kill()
        self.server.communicate(timeout=5)

    def change(self, request, ok, expected, timeout=5):
        deadline = time.monotonic() + timeout
        pipe = self.server.stdout
        while b"\n" not in self.pending:
            if not select.select([pipe], [], [], max(0, deadline - time.monotonic()))[0]:
                self.fail(f"No complete tick for {request}: {self.pending!r}")
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk:
                self.fail(f"serve closed pipe: {self.server.communicate(timeout=5)!r}")
            self.pending += chunk
        raw, self.pending = self.pending.split(b"\n", 1)
        tick = json.loads(raw)
        self.assertIsNone(self.server.poll())
        self.assertIs(tick["ok"], True)
        attempts = tick["attempts"]
        self.assertIsInstance(attempts, list)
        if ok is None:
            self.assertEqual(attempts, [])
        else:
            self.assertEqual(len(attempts), 1)
            attempt = attempts[0]
            self.assertEqual((attempt["request"], attempt["bot"]), (request, "A"))
            self.assertIs(attempt["ok"], ok)
            self.assertIn("detail", attempt)
        events = tick["events"]
        self.assertEqual([(e["request"], e["kind"], e["bot"]) for e in events],
                         [(request, kind, bot) for kind, bot in expected])
        self.events.extend(events)

    def stop(self, request, sig=signal.SIGTERM):
        self.server.send_signal(sig)
        out, err = self.server.communicate(timeout=5)
        self.assertEqual(self.server.returncode, 130 if sig == signal.SIGINT else 0, err)
        self.assertEqual(err, b"")
        self.assertEqual(self.pending + out, b"")
        log = self.wake("log", request)["events"]
        self.assertEqual((log[0]["request"], log[0]["kind"], log[0]["bot"]), (request, "sent", "A"))
        # Compare public fields including detail by agreement only. Extra keys may vary.
        def fields(events):
            return [[e[k] for k in ("at", "request", "kind", "bot", "detail")] for e in events]
        self.assertEqual(fields(self.events), fields(log[1:]))

    def failures(self, request):
        self.start("--every", "0.2")
        for n in range(3):
            expected = [("wake-attempt-failed", "A")]
            if n == 2:
                expected.extend([("wake-failed", "A"), ("handed-on", "B")])
            self.change(request, False, expected)
        self.stop(request)
        state = self.wake("status", request)["request"]
        self.assertEqual((state["state"], state["to"]), ("sent", "B"))


class Serve(WakeCase):
    def setUp(self):
        super().setUp()
        self.assertTrue(Path(self.cli[1]).is_file(), f"Missing real tool: {self.cli[1]}")

    def recorder(self, code):
        return [sys.executable, "-c", """
import json, os, sys
with open(sys.argv[1], 'a', encoding='utf8') as out:
    print(json.dumps([os.getenv('BIANOR_WAKE_ROOT'), os.getenv('BIANOR_WAKE_REQUEST'),
                      sys.stdin.buffer.read().decode()]), file=out)
sys.exit(int(sys.argv[2]))
""", str(self.home / "calls"), str(code)]

    def calls(self):
        return [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]

    def test_first_tick(self):
        """Sleeping the default ten seconds first or reporting delivery without stdin fails."""
        request = self.send(self.recorder(0))
        self.start()
        self.change(request, True, [("delivered", "A")])
        self.stop(request)
        [(root, rid, block)] = self.calls()
        self.assertEqual((Path(root).resolve(), rid), (self.root.resolve(), request))
        self.assertTrue(Path(root).is_absolute())
        self.assertEqual(block.splitlines()[0], HEADER)
        self.assertIn(BODY, block)

    def test_idle_then_change(self):
        """Idle chatter, duplicate delivery lines or noisy interrupt shutdown fail."""
        self.start("--every", "0.2")
        def quiet():
            # Three intervals cover multiple idle ticks on each side of delivery.
            self.assertEqual(self.pending, b"")
            self.assertFalse(select.select([self.server.stdout], [], [], 0.6)[0],
                             "unexpected serve output or EOF during idle ticks")
        quiet()
        request = self.send(self.recorder(0))
        self.change(request, True, [("delivered", "A")])
        quiet()
        self.stop(request, signal.SIGINT)
        self.assertEqual(len(self.calls()), 1)

    def test_unattended_timeout(self):
        """A listener left pending until another CLI invocation cannot produce this line."""
        request = self.send(backup=True, limit=2)
        self.start("--every", "0.2")
        self.change(request, None, [("timed-out", "A"), ("handed-on", "B")], timeout=8)
        self.assertGreaterEqual(datetime.now(timezone.utc), self.ack_by)
        self.stop(request)
        self.assertEqual(self.wake("status", request)["request"]["to"], "B")

    def test_failed_command(self):
        """Invented attempts, retries grouped in one tick or missing reassignment fail."""
        request = self.send(self.recorder(7), backup=True)
        self.failures(request)
        self.assertEqual([rid for _, rid, _ in self.calls()], [request] * 3)

    def test_bad_interval(self):
        """An invalid interval starting a loop or bypassing JSON usage errors fails."""
        for args in [[], ["abc"], ["0"], ["-1"], ["NaN"], ["inf"], ["-inf"]]:
            with self.subTest(args=args):
                p = subprocess.run(self.cli + ["serve", "--every", *args], **self.options,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertEqual(p.stdout, b"")
                self.assertIsInstance(json.loads(p.stderr), dict)


# The child inherits both output descriptors and outlives the 30s wake limit.
# The alarm is a backstop if the test process itself is interrupted.
BACKGROUND = """
import os, signal, sys
from pathlib import Path
pid = os.fork()
if not pid:
    signal.alarm(40)
    signal.pause()
    os._exit(0)
Path(sys.argv[1]).write_text(str(pid))
os._exit(0)
"""


class Tick(WakeCase):
    def end_child(self, marker):
        if not marker.exists():
            return
        pid = int(marker.read_text())
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        # After the command exits the OS adopts its child. Wait for the
        # adopter to reap it; waitpid here cannot wait on a grandchild.
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            if time.monotonic() >= deadline:
                self.fail(f"Background process {pid} was not reaped")
            select.select([], [], [], 0.01)

    def test_exit_before_stream_eof(self):
        """Waiting for inherited stdout or stderr EOF instead of exit 0 stalls delivery."""
        marker = self.home / "child.pid"
        request = self.send([sys.executable, "-c", BACKGROUND, str(marker)])
        self.addCleanup(self.end_child, marker)
        # Files avoid making our own parent wait for descriptor EOF.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            tick = subprocess.run(self.cli + ["tick"], **self.options, stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=err, timeout=5)
            err.seek(0)
            self.assertEqual(tick.returncode, 0, err.read())
        self.assertTrue(marker.is_file(), "wake command never started its background child")
        events = self.wake("log", request)["events"]
        self.assertEqual([(e["request"], e["kind"], e["bot"]) for e in events],
                         [(request, "sent", "A"), (request, "delivered", "A")])
