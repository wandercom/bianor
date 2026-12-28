"""Review 14 #6, #12 and #14. Deadlines, durable dates and bounded waits."""

from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import time

from test_wake_serve import WakeCase
from test_wake_tmux import until


def opened_lock(pid, lock, options):
    """Observe the documented lock at the OS boundary while we hold it exclusively."""
    descriptors = Path(f"/proc/{pid}/fd")
    if descriptors.is_dir():
        for fd in descriptors.iterdir():
            try:
                if fd.samefile(lock):
                    return True
            except FileNotFoundError:
                continue  # A transient descriptor closed during enumeration.
        return False
    lsof = shutil.which("lsof", path="/usr/sbin:/usr/bin")
    if not lsof:
        raise AssertionError("need procfs or lsof to observe the lock contender")
    result = subprocess.run([lsof, "-nP", "-a", "-p", str(pid), "-Fp", str(lock)],
                            **options, capture_output=True, timeout=2)
    return f"p{pid}".encode() in result.stdout.splitlines()


class Deadlines(WakeCase):
    def test_blocked_ack(self):
        """Accepting an ack based on its start time lets an expired holder take work."""
        rid = self.send(backup=True, limit=4)
        lock = self.root / "lock"
        deadline = self.ack_by.timestamp()
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with subprocess.Popen(self.cli + ["ack", rid, "--bot", "A"], **self.options,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as ack:
                try:
                    until(lambda: opened_lock(ack.pid, lock, self.options),
                          "ack to open the held lock")
                    self.assertLess(time.time(), deadline - 1, "ack reached lock too late")
                    # The CLI truncates to seconds. Cross the actual deadline by a full second.
                    self.assertIsNone(ack.poll())
                    with self.assertRaises(subprocess.TimeoutExpired):
                        ack.wait(timeout=deadline + 1 - time.time())
                    self.assertGreaterEqual(time.time(), deadline)
                    fcntl.flock(held, fcntl.LOCK_UN)
                    out, err = ack.communicate(timeout=5)
                finally:
                    if ack.poll() is None:
                        ack.kill()
        self.assertEqual(ack.returncode, 0, err)
        reply = json.loads(out)
        self.assertIs(reply["ok"], False)
        self.assertEqual(reply["reason"], "not-addressee")
        state = self.wake("status", rid)["request"]
        self.assertEqual((state["state"], state["to"]), ("sent", "B"))

    def test_four_digit_year(self):
        """Dropping the leading zero corrupts the deadline for the next reader."""
        self.options["env"]["BIANOR_WAKE_NOW"] = "0999-03-01T12:00:00Z"
        self.wake("register", "A", "--wake", "listener")
        sent = self.wake("send", "--from", "writer", "--to", "A", "--subject", "Review",
                         "--body", "Early", "--ack-within", "60")
        rid = sent["request"]
        expected = datetime(999, 3, 1, 12, 1, tzinfo=timezone.utc)  # Frozen time + 60s.
        for record in (sent, self.wake("status", rid)["request"]):
            stamp = record["ack_by"]
            self.assertTrue(stamp.startswith("0999-"), stamp)
            self.assertEqual(datetime.fromisoformat(stamp.replace("Z", "+00:00")), expected)
        self.assertIs(self.wake("ack", rid, "--bot", "A")["ok"], True)

    def test_nonfinite_timeout(self):
        """Infinite waits, including numeric overflow, must fail promptly as usage errors."""
        self.wake("register", "A", "--wake", "listener")
        for value in ("inf", "+inf", "infinity", "1e999", "nan"):
            with self.subTest(value=value):
                result = subprocess.run(self.cli + ["wait", "A", "--timeout", value],
                                        **self.options, stdin=subprocess.DEVNULL,
                                        capture_output=True, timeout=2)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(json.loads(result.stderr)["error"], "usage")
