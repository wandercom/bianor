"""Offline receipt at either side of a sender's acknowledgement deadline."""
import io
import json
import os
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wake import cli, clock, envelope, lifecycle


def stamp(ticks):
    """Each tick is a tenth of a microsecond after noon."""
    second = "11:59:59" if ticks < 0 else "12:00:00"
    return f"2030-01-01T{second}.{ticks % 10000000:07d}Z"


class CarryDeadlinePrecision(unittest.TestCase):
    def run_cli(self, *args):
        with io.TextIOWrapper(io.BytesIO(), encoding="utf-8") as out, redirect_stdout(out):
            self.assertEqual(cli.main(["--root", str(self.root), *args]), 0)
            out.flush()
            return json.loads(out.buffer.getvalue())

    def test_local_ack_window(self):
        start = clock.parse("2030-01-01T11:59:59.0000002Z")
        for tick in (1, 2, 3):
            with self.subTest(tick=tick):
                req, _ = lifecycle.new_request("r-0000000000", None, "pat", ["alto", "tenor"],
                                               "score", "review", 1, None, start)
                result, events = lifecycle.ack(req, "alto", clock.parse(stamp(tick)))
                self.assertEqual(result["ok"], tick <= 2)
                if tick > 2:
                    self.assertEqual(req["ack_by"], "2030-01-01T12:00:01.0000003Z")
                    self.assertEqual(req["holders"][1]["from"], stamp(tick))
                    self.assertEqual([e["at"] for e in events], [stamp(tick)] * 2)

    def test_receipt_and_replay(self):
        for seed in range(10):
            now = 2 if seed == 0 else random.Random(seed).randrange(10, 9999990)
            for offset in (-10, -1, 0, 1, 10):
                deadline = now + offset
                with self.subTest(seed=seed, now=now, deadline=deadline), \
                        tempfile.TemporaryDirectory() as tmp, \
                        patch.dict(os.environ, BIANOR_WAKE_NOW=stamp(now)):
                    self.check_receipt(Path(tmp), now, deadline)

    def check_receipt(self, home, now, deadline):
        self.root = home / "hall"
        self.run_cli("node", "hall")
        self.run_cli("peer", "add", "stage")
        self.run_cli("register", "alto", "--wake", "listener")
        mail = home / "mail"
        inbox = mail / "hall"
        inbox.mkdir(parents=True)
        identity = "stage.r-0000000000.1.request"
        env = envelope.request("stage", "hall", "r-0000000000", 1, "alto",
                               "2030-01-01T11:59:59Z", "pat", "score", "review",
                               stamp(deadline))
        (inbox / (identity + ".json")).write_bytes(envelope.encode(env))

        late = deadline < now
        kinds = ["envelope-taken", "sent"]
        if late:
            kinds.extend(["timed-out", "unclaimed"])
        for attempt in range(2):
            result = self.run_cli("carry", "--mail", str(mail))
            self.assertEqual(result["taken"], [] if attempt else [identity])
            data = json.loads((self.root / "state.json").read_text())
            self.assertEqual(data["mail"]["settled"], [identity])
            req, = data["requests"]
            self.assertEqual(req["state"], "unclaimed" if late else "sent")
            self.assertEqual([e["kind"] for e in data["events"]], kinds)
            if late:
                self.assertEqual(req["holders"][0]["until"], stamp(now))
                self.assertEqual([e["at"] for e in data["events"][-2:]], [stamp(now)] * 2)
            status = self.run_cli("status")
            self.assertEqual(status["needs_person"], [])
            self.assertEqual([r["id"] for r in status["open"]], [] if late else [req["id"]])
            if attempt:
                self.assertEqual(data, first)
            else:
                first = data
