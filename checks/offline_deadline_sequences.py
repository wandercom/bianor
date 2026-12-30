"""Offline CLI sequences. Run directly or through wake test discovery."""
import fcntl
import io
import json
import os
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wake import cli, delivery


def stamp(second):
    return (datetime(2030, 1, 1) + timedelta(seconds=second)).isoformat() + "Z"


class Elapsed:
    seconds = 0

    def monotonic(self):
        return self.seconds

    def sleep(self, duration):
        self.seconds += duration


class BrokenOutput(io.BytesIO):
    def write(self, data):
        raise BrokenPipeError


class DeadlineSequences(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state.json"
        self.now = 0
        self.elapsed = Elapsed()
        self.jobs = []
        self.deliveries = []
        for bot in "AB":
            self.run_cli("register", bot, "--wake", "listener")

    def run_cli(self, *args, code=0, broken=False, wall=None):
        stream = BrokenOutput() if broken else io.BytesIO()
        out = io.TextIOWrapper(stream, encoding="utf-8")
        err = io.StringIO()
        with patch.dict(os.environ, BIANOR_WAKE_NOW=wall or stamp(self.now)), \
                patch.object(delivery, "time", self.elapsed), \
                redirect_stdout(out), redirect_stderr(err):
            actual = cli.main(["--root", str(self.root), *args])
        with (self.root / "lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(actual, code, (args, err.getvalue()))
        output = stream.getvalue().decode()
        if code == 2:
            self.assertEqual(output, "")
            return json.loads(err.getvalue())
        self.assertEqual(err.getvalue(), "")
        return output if args[0] == "wait" else json.loads(output)

    def check_store(self):
        data = json.loads(self.state.read_text())
        self.assertEqual([
            (r["id"], r["subject"], r["body"], r["holders"][-1]["bot"],
             r["state"], r["ack_by"]) for r in data["requests"]
        ], [
            (j["id"], j["subject"], "paper moon", j["bot"], j["state"],
             stamp(j["due"]) if j["due"] is not None else None) for j in self.jobs
        ])
        self.assertEqual([(e["request"], e["bot"]) for e in data["events"]
                          if e["kind"] == "delivered"], self.deliveries)
        self.assertEqual(len(set(self.deliveries)), len(self.deliveries))

    def expire(self):
        for job in self.jobs:
            if job["due"] is not None and self.now > job["due"]:
                if job["bot"] == "A":
                    job.update(bot="B", state="sent", due=self.now + 2)
                else:
                    job.update(state="unclaimed", due=None)

    def send(self, subject):
        self.expire()
        previous = next((j for j in self.jobs if j["subject"] == subject
                         and j["due"] is not None), None)
        reply = self.run_cli("send", "--from", "artist", "--to", "A,B",
                             "--subject", subject, "--body", "paper moon",
                             "--ack-within", "2")
        self.assertIs(reply["duplicate"], previous is not None)
        if previous:
            self.assertEqual(reply["request"], previous["id"])
        else:
            self.assertNotIn(reply["request"], [j["id"] for j in self.jobs])
            self.jobs.append(dict(id=reply["request"], subject=subject, bot="A",
                                  state="sent", due=self.now + 2))
        self.check_store()

    def overflow(self, *args):
        self.send("sketch")
        before = self.state.read_bytes()
        error = self.run_cli(*args, wall="9999-12-31T23:59:59Z", code=2)
        self.assertEqual(error["error"], "usage")
        self.assertIn("deadline", error["message"])
        self.assertNotIn("OverflowError", error["message"])
        self.assertEqual(self.state.read_bytes(), before)
        self.check_store()

    def test_tick_overflow(self):
        self.overflow("tick")

    def test_wait_overflow(self):
        self.overflow("wait", "B", "--timeout", "0")

    def wait(self, bot, broken=False):
        self.expire()
        ready = [j for j in self.jobs if j["bot"] == bot and j["state"] == "sent"]
        start = self.elapsed.seconds
        code = 3 if not ready else (1 if broken else 0)
        output = self.run_cli("wait", bot, "--timeout", "1", code=code, broken=broken)
        self.assertEqual(self.elapsed.seconds - start, 0 if ready else 1)
        if code:
            self.assertEqual(output, "")
        else:
            self.assertEqual([line[9:] for line in output.splitlines()
                              if line.startswith("Request: ")], [j["id"] for j in ready])
        for job in ready:
            job["state"] = "delivered"
            self.deliveries.append((job["id"], bot))
        self.check_store()

    def test_boundaries(self):
        self.wait("B")
        for offset in (-1, 0, 1):
            self.send(str(offset))
            self.send(str(offset))
            self.now += 2 + offset
            self.wait("A")
            self.wait("B")
        self.send("interrupted")
        self.wait("A", broken=True)
        self.wait("A")

    def sequence(self, seed):
        rng = random.Random(seed)
        for step in range(50):
            action = rng.choices(["send", "wait", "break", "tick"], [4, 4, 2, 1])[0]
            self.now += rng.choices([0, 1, 2, 3], [5, 2, 2, 1])[0]
            with self.subTest(seed=seed, step=step, action=action):
                if action == "send":
                    self.send(rng.choice(["sky", "sea", "sand"]))
                elif action == "tick":
                    self.expire()
                    self.assertEqual(self.run_cli("tick"), {"ok": True, "attempts": []})
                    self.check_store()
                else:
                    self.wait(rng.choice("AB"), broken=action == "break")


for seed in range(10):
    setattr(DeadlineSequences, f"test_seed_{seed}",
            lambda self, seed=seed: self.sequence(seed))


if __name__ == "__main__":
    unittest.main()
