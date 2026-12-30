"""Offline listener countdown checks at tenths of a microsecond."""
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
SECOND = 10_000_000
SEEDS = (1, 2, 3, 4, 8, 9, 10, 13, 14, 15)


def stamp(ticks):
    seconds, fraction = divmod(ticks, SECOND)
    return f"2032-01-01T00:00:{seconds:02d}.{fraction:07d}".rstrip("0").rstrip(".") + "Z"


class CatalogWindows(unittest.TestCase):
    def wake(self, root, now, *args):
        # Each invocation reopens the temporary store in a fresh process.
        result = subprocess.run(
            [sys.executable, str(CLI), "--root", root, *args],
            env=dict(os.environ, BIANOR_WAKE_NOW=now),
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result.stdout

    def check_window(self, root, ticks, start=0):
        deadline = start + 2 * SECOND
        now = stamp(ticks)
        self.wake(root, stamp(start), "register", "lens", "--wake", "listener")
        sent = json.loads(self.wake(
            root, stamp(start), "send", "--from", "studio", "--to", "lens",
            "--subject", "Catalog", "--body", "Check the blue vase.", "--ack-within", "2",
        ))
        rid = sent["request"]
        self.assertEqual(sent["ack_by"], stamp(deadline))
        block = self.wake(root, now, "wait", "lens", "--timeout", "0").splitlines()
        self.assertEqual(block[1:4], [f"Request: {rid}", "From: studio", "Subject: Catalog"])
        self.assertEqual(block[5:7], ["", "Check the blue vase."])

        def read(command):
            return json.loads(self.wake(root, now, command, rid))

        events = read("log")
        self.assertEqual([e["kind"] for e in events["events"]], ["sent", "delivered"])
        status = read("status")
        request = status["request"]
        self.assertEqual(request["state"], "delivered")
        self.assertEqual(request["to"], "lens")
        self.assertEqual(request["ack_by"], stamp(deadline))
        self.assertEqual(request["subject"], "Catalog")
        self.assertEqual(request["body"], "Check the blue vase.")
        self.assertEqual(read("status"), status)
        self.assertEqual(read("log"), events)

        remaining = (deadline - ticks) // SECOND
        self.assertEqual(block[4], f"Acknowledge within: {remaining} seconds")

    def test_boundaries(self):
        for ticks in (0, SECOND - 1, SECOND, SECOND + 1, 2 * SECOND - 1):
            with self.subTest(now=stamp(ticks)), tempfile.TemporaryDirectory() as root:
                self.check_window(root, ticks)

    def test_fractional_deadline(self):
        start = 1_234_565
        for offset in (-1, 0, 1):
            ticks = start + SECOND + offset
            with self.subTest(now=stamp(ticks)), tempfile.TemporaryDirectory() as root:
                self.check_window(root, ticks, start)

    def test_seeded_offsets(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            original = rng.choice((-1, 1)) * rng.randint(1, 20)
            for offset in (original, rng.randint(1, 9)):
                ticks = SECOND + offset
                with self.subTest(seed=seed, now=stamp(ticks)), tempfile.TemporaryDirectory() as root:
                    self.check_window(root, ticks)


if __name__ == "__main__":
    unittest.main()
