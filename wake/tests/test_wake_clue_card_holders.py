"""Restored field pairs must behave like ordinary holder dictionaries."""
import io
import json
import os
import random
import unittest
from contextlib import contextmanager
from datetime import timedelta
from itertools import product
from unittest.mock import patch

from wake import clock, commands, lifecycle, text
from wake.errors import StoreError
from wake.store import Store, peek_node


START = clock.parse("2044-06-01T12:00:00Z")
CASES = list(product(("", "x" * 168), (False, True)))


def card(number, route, limit, body):
    return lifecycle.new_request(f"r-{number:010d}", None, "desk", route,
                                 f"Clue {number}", body, limit, None, START)[0]


def pairs(turn):
    return [list(field) for field in turn.items()]


@contextmanager
def restored(*cards):
    """Exercise Store's real decoder and transaction, keeping all I/O in memory."""
    original = json.dumps(dict(node="clues", bots={}, requests=cards, events=[]))
    writes = []

    def read(*args, **kwargs):
        return io.StringIO(writes[-1] if writes else original)

    with patch("wake.store.os", path=os.path), patch("wake.store.fcntl"), \
            patch("wake.store.open", read, create=True):
        store = Store("/clues")
        store._save = lambda data: writes.append(json.dumps(data))
        yield store, writes


def status(store, row, second):
    with patch.object(clock, "now", return_value=START + timedelta(seconds=second)):
        return commands.status(store, row["id"])["request"]


class ClueCardHolders(unittest.TestCase):
    def check_second_card(self, seconds, rng=None):
        for body, paired in CASES:
            with self.subTest(length=len(body), paired=paired):
                first = card(1, ["rack", "tray"], 2, body)
                second = card(2, ["shelf"], 12, body)
                if paired:
                    first["holders"][0] = pairs(first["holders"][0])
                    if rng is not None:
                        rng.shuffle(first["holders"][0])
                with restored(first, second) as (store, writes):
                    for tick in seconds:
                        self.assertEqual(status(store, second, tick), lifecycle.view(second))
                        self.assertEqual(len(writes), int(tick > 2))

                    saved = json.loads(writes[0])
                    moved, untouched = saved["requests"]
                    self.assertEqual(untouched, second)
                    self.assertEqual(moved["id"], first["id"])
                    self.assertEqual(moved["ack_by"], "2044-06-01T12:00:05Z")
                    self.assertEqual(moved["holders"], [
                        {"bot": "rack", "from": "2044-06-01T12:00:00Z",
                         "until": "2044-06-01T12:00:03Z", "outcome": "timed-out"},
                        {"bot": "tray", "from": "2044-06-01T12:00:03Z",
                         "until": None, "outcome": None},
                    ])
                    self.assertEqual([(e["request"], e["kind"]) for e in saved["events"]],
                                     [(first["id"], "timed-out"), (first["id"], "handed-on")])

                    reply = status(store, first, 3)
                    self.assertEqual(reply, lifecycle.view(moved))
                    self.assertEqual((reply["state"], reply["to"], reply["then"]),
                                     ("sent", "tray", []))
                    block = text.render(reply, "tray", START + timedelta(seconds=3),
                                        "/wake", "/clues")
                    self.assertIn("Acknowledge within: 2 seconds\nHanded on from: rack\n", block)
                    self.assertEqual(len(writes), 1)

    def test_second_card_on_fresh_overdue_snapshot(self):
        self.check_second_card([3])

    def test_repeated_reads_across_deadline(self):
        self.check_second_card([1, 1, 2, 2, 3, 3])
        for seed in range(10):
            rng = random.Random(seed)
            seconds = [s for s in (1, 2, 3) for _ in range(rng.randint(2, 5))]
            with self.subTest(seed=seed):
                self.check_second_card(seconds, rng)

    def test_current_holder_status_at_deadline(self):
        for body, paired in CASES:
            with self.subTest(length=len(body), paired=paired):
                row = card(1, ["rack"], 2, body)
                expected = lifecycle.view(row)
                if paired:
                    row["holders"][0] = pairs(row["holders"][0])
                with restored(row) as (store, writes):
                    for _ in range(2):
                        self.assertEqual(status(store, row, 2), expected)
                    with store.transaction() as data:
                        self.assertEqual(data["requests"][0]["holders"], expected["holders"])
                    self.assertFalse(writes)

    def test_render_previous_holders_before_status(self):
        now = START + timedelta(seconds=1.5)

        def render(row):
            return text.render(row, "shelf", now, "/wake", "/clues")

        for body, paired in CASES:
            with self.subTest(length=len(body), paired=paired):
                row = card(1, ["rack", "tray", "shelf"], 2, body)
                lifecycle.decline(row, "rack", "busy", START)
                lifecycle.decline(row, "tray", "busy", START + timedelta(seconds=1))
                expected = lifecycle.view(row)
                if paired:
                    row["holders"][:-1] = [pairs(h) for h in row["holders"][:-1]]
                with restored(row) as (store, writes):
                    with store.transaction() as data:
                        loaded = data["requests"][0]
                        block = render(loaded)
                        self.assertEqual(loaded["holders"], expected["holders"])
                    self.assertIn("Acknowledge within: 1 seconds\nHanded on from: rack, tray\n",
                                  block)
                    for _ in range(2):
                        reply = status(store, row, 1.5)
                        self.assertEqual(reply, expected)
                        self.assertEqual(render(reply), block)
                    self.assertFalse(writes)

    def test_invalid_holder_pairs(self):
        row = card(1, ["rack"], 2, "")
        turn = pairs(row["holders"][0])
        for bad in (turn + [["extra"]], turn + ["xy"], turn + [[7, "value"]],
                    turn + [["bot", "rack"]], turn[1:], [["bot", 7]] + turn[1:],
                    [["bot", "ra\nck"]] + turn[1:]):
            with self.subTest(turn=bad):
                row["holders"][0] = bad
                with restored(row) as (store, writes):
                    self.assertIsNone(peek_node(store.root))
                    with self.assertRaises(StoreError):
                        status(store, row, 1)
                    self.assertFalse(writes)
