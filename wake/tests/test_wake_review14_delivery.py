"""Review 14 #5, #10 and #11. Observe the command boundary and public history."""

import json
import signal
import subprocess
import sys
import tempfile

import test_wake_serve as serve
from test_wake_serve import BODY, WakeCase
from test_wake_tmux import until


# Record the actual delivery before allowing the CLI to settle it. A bounded
# release gate keeps the command alive across wait's timeout or serve's signal.
GATED = """
import json, os, sys, threading, time
from pathlib import Path
home = Path(sys.argv[1])
with (home / 'starts').open('a') as out:
    print(json.dumps([os.environ['BIANOR_WAKE_REQUEST'], sys.stdin.read()]), file=out)
(home / 'started').touch()
deadline = time.monotonic() + 12
while not (home / 'release').exists():
    if time.monotonic() >= deadline:
        sys.exit(9)
    threading.Event().wait(.01)
(home / 'finished').touch()
"""


class Delivery(WakeCase):
    def queue(self):
        return self.send([sys.executable, "-c", GATED, str(self.home)])

    def starts(self):
        return [json.loads(line) for line in (self.home / "starts").read_text().splitlines()]

    def running(self, operation):
        self.process = subprocess.Popen(self.cli + [operation], **self.options,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
        self.addCleanup(self.cleanup_process)
        until((self.home / "started").exists, "command to receive stdin")
        self.assertFalse((self.home / "finished").exists())
        self.assertIsNone(self.process.poll())

    def cleanup_process(self):
        (self.home / "release").touch()
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate(timeout=5)
            raise

    def finish(self, code):
        (self.home / "release").touch()
        out, err = self.process.communicate(timeout=5)
        self.assertEqual(self.process.returncode, code, err)
        self.assertTrue((self.home / "finished").exists())
        return out

    def delivered_once(self, request):
        events = self.wake("log", request)["events"]
        self.assertEqual([(e["request"], e["kind"], e["bot"]) for e in events],
                         [(request, "sent", "A"), (request, "delivered", "A")])

    def test_wait_during_tick(self):
        """Printing a claimed job twice or disabling wait for all command bots fails."""
        request = self.queue()
        self.running("tick")
        result = subprocess.run(self.cli + ["wait", "A", "--timeout", "1"], **self.options,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        self.assertFalse((self.home / "finished").exists())
        self.assertIsNone(self.process.poll())
        self.finish(0)
        [(rid, block)] = self.starts()
        self.assertEqual(rid, request)
        self.assertIn("Request: " + request, block.splitlines())
        self.assertIn(BODY, block)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.delivered_once(request)

        other = self.wake("send", "--from", "writer", "--to", "A", "--subject", "Next",
                          "--body", BODY)["request"]
        free = subprocess.run(self.cli + ["wait", "A", "--timeout", "1"], **self.options,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        self.assertEqual(free.returncode, 0, free.stderr)
        self.assertEqual([s for s in free.stdout.decode().splitlines() if s.startswith("Request:")],
                         ["Request: " + other])
        self.delivered_once(other)
        self.assertEqual(len(self.starts()), 1)

    def stop_in_batch(self, sig, code):
        due = {self.queue()}
        for subject in ("Second", "Third"):
            due.add(self.wake("send", "--from", "writer", "--to", "A", "--subject", subject,
                              "--body", BODY)["request"])
        self.assertEqual(len(due), 3)
        self.running("serve")
        self.process.send_signal(sig)
        out = self.finish(code)
        [(first, block)] = self.starts()
        self.assertIn(first, due)
        self.assertIn("Request: " + first, block.splitlines())
        [line] = out.splitlines()
        tick = json.loads(line)
        self.assertIs(tick["ok"], True)
        [attempt] = tick["attempts"]
        self.assertEqual((attempt["request"], attempt["bot"]), (first, "A"))
        self.assertIs(attempt["ok"], True)
        self.assertEqual([(e["request"], e["kind"], e["bot"]) for e in tick["events"]],
                         [(first, "delivered", "A")])
        self.delivered_once(first)
        for rid in due:
            expected = "delivered" if rid == first else "sent"
            self.assertEqual(self.wake("status", rid)["request"]["state"], expected)

    def test_term_during_batch(self):
        """Starting another command or losing the in-flight result after TERM fails."""
        self.stop_in_batch(signal.SIGTERM, 0)

    def test_interrupt_during_batch(self):
        """INT must finish just the active delivery and return 130."""
        self.stop_in_batch(signal.SIGINT, 130)

    def test_unread_stdin(self):
        """Waiting for a descendant to drain stdin stalls a successful delivery."""
        marker = self.home / "child.pid"
        body = self.home / "large"
        body.write_text("x" * 500_000)
        # BACKGROUND forks without reading fd 0. Its child retains the read end.
        argv = [sys.executable, "-c", serve.BACKGROUND, str(marker)]
        self.wake("register", "A", "--wake", "command", "--argv", json.dumps(argv))
        rid = self.wake("send", "--from", "writer", "--to", "A", "--subject", "Large",
                        "--body", "@" + str(body))["request"]
        self.addCleanup(serve.Tick.end_child, self, marker)
        # Files keep inherited output descriptors out of the timing measurement.
        # Five seconds distinguishes prompt exit from the 30-second command limit.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            tick = subprocess.run(self.cli + ["tick"], **self.options, timeout=5,
                                  stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            err.seek(0)
            self.assertEqual(tick.returncode, 0, err.read())
        self.assertTrue(marker.is_file())
        self.delivered_once(rid)
