"""Check adjacent audit windows against a ledger of local listener actions."""
import io
import json
import os
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from wake import audit, cli, clock, envelope, exchange, lifecycle

SENT = "2032-05-31T23:59:59Z"
MIDNIGHT = "2032-06-01T00:00:00"
END = "2032-06-01T00:00:02Z"


def seconds(stamp):
    """Seconds relative to midnight for this fixture, independent of wake.clock."""
    return Decimal(-1) if stamp == SENT else Decimal(stamp[17:-1])


class FractionalWindows(unittest.TestCase):
    def wake(self, stamp, *args):
        out = io.StringIO()
        with patch.dict(os.environ, BIANOR_WAKE_NOW=stamp), redirect_stdout(out):
            self.assertEqual(cli.main(["--root", str(self.root), *args]), 0)
        reply = json.loads(out.getvalue())
        self.assertTrue(reply["ok"], reply)
        return reply

    def query(self, *args):
        out = io.StringIO()
        code = audit.main(["--settings", str(self.settings), *args], out=out)
        self.assertEqual(code, 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def check_windows(self, ledger, split):
        for start, end in ((SENT, split), (split, END)):
            expected = [(at, kind, message) for at, kind, message in ledger
                        if seconds(start) <= seconds(at) < seconds(end)]
            rows = self.query("feed", start, end)
            with self.subTest(start=start, end=end):
                for kind in ("acknowledged", "sent", "done"):
                    count = sum(event[1] == kind for event in expected)
                    self.assertEqual(self.query("count", kind, start, end), [count])
                self.assertCountEqual(
                    [(row["at"], row["kind"], row["message"]) for row in rows], expected)

    def trace(self, home, seed, split):
        self.root = home / "state"
        self.settings = home / "audit.json"
        self.settings.write_text(json.dumps({
            "schema": "bianor-audit/1", "roots": {"desk": str(self.root)},
            "admins": [audit.account()], "readers": [], "runs_as": None,
            "looks": str(home / "looks.jsonl"),
        }))
        self.settings.chmod(0o600)
        for bot in ("Finch", "Lark"):
            self.wake(SENT, "register", bot, "--wake", "listener")

        ledger = []
        requests = []
        rng = random.Random(seed)
        for item in (["map"] if seed == 0 else ["map", "compass"]):
            reply = self.wake(SENT, "send", "--from", "Finch", "--to", "Lark",
                              "--subject", "Borrow " + item, "--body", "May I borrow it?")
            rid = reply["request"]
            requests.append(rid)
            ledger.append((SENT, "sent", "desk/" + rid))

        rng.shuffle(requests)
        for rid in requests:
            self.wake(split, "ack", rid, "--bot", "Lark")
            ledger.append((split, "acknowledged", "desk/" + rid))
        self.check_windows(ledger, split)

        if seed:
            later = "2032-06-01T00:00:01.120000003Z"
            for rid in requests:
                for _ in range(rng.randint(1, 3)):
                    self.wake(later, "ack", rid, "--bot", "Lark")
                self.wake(later, "done", rid, "--bot", "Lark", "--result", "Yes")
                ledger.append((later, "done", "desk/" + rid))
            self.check_windows(ledger, split)
            self.check_windows(ledger, later)

    def test_adjacent_windows(self):
        fractions = (".0000001", "", ".000001", ".0000001", ".123456",
                     ".1000001", ".000000001", ".123456789", ".9999999", ".5")
        for seed, fraction in enumerate(fractions):
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as home:
                self.trace(Path(home), seed, MIDNIGHT + fraction + "Z")

    def test_fractional_request_at_wire_limit(self):
        data = {"node": "east", "peers": ["west"], "requests": []}
        to = ["Lark@west"]
        rid = "r-0123456789"
        stamp = MIDNIGHT + ".1234567Z"
        empty = envelope.request("east", "west", rid, 1, "Lark", envelope.LONGEST_TIME,
                                 "Finch", "Borrow map", "", envelope.LONGEST_TIME)
        body = "x" * (envelope.MAX_BYTES - len(envelope.encode(empty)))
        self.assertTrue(exchange.request_fits(data, to, "Finch", "Borrow map", body))
        self.assertFalse(exchange.request_fits(data, to, "Finch", "Borrow map", body + "x"))

        with patch.dict(os.environ, BIANOR_WAKE_NOW=stamp):
            now = clock.now()
            req, events = lifecycle.new_request(
                rid, None, "Finch", to, "Borrow map", body, 60, None, now)
            data["requests"].append(req)
            outgoing, = exchange.due(data, now)
        self.assertEqual(events[0]["at"], stamp)
        self.assertEqual(len(envelope.encode(outgoing)), envelope.MAX_BYTES)
        self.assertEqual(outgoing["at"], MIDNIGHT + ".123456Z")

    def test_wire_ack_keeps_local_event_precise(self):
        origin = {"node": "east", "request": "r-0123456789", "turn": 1}
        req, _ = lifecycle.received("r-9876543210", "Finch@east", "Lark", "Borrow map",
                                    "May I borrow it?", END, origin, clock.parse(SENT))
        data = {"node": "west", "peers": ["east"], "requests": [req]}
        stamp = MIDNIGHT + ".0000001Z"
        now = clock.parse(stamp)
        for attempt in range(2):
            reply, events = lifecycle.ack(req, "Lark", now)
            self.assertTrue(reply["ok"])
            self.assertEqual([event["at"] for event in events], [stamp] if not attempt else [])
            exchange.note_answer(data, req, envelope.ACK, "Lark", None, events, now)
        answer, = exchange.due(data, now)
        self.assertEqual(answer["at"], MIDNIGHT + "Z")
        self.assertEqual(clock.format(now), stamp)
