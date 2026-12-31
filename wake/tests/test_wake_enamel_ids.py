"""Restored IDs must identify the same request in a block, status and log."""
import fcntl
import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from wake import clock, commands, lifecycle, text
from wake.errors import StoreError
from wake.store import Store, peek_node


NOW = clock.parse("2031-04-05T12:00:00Z")
BLUE = ("B2", "Clear blue")
RUST = ("7. Rust", "Opaque red")


class EnamelIds(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "state.json"
        self.path.touch(mode=0o600)
        self.store = Store(self.root)
        frozen = patch.object(clock, "now", return_value=NOW)
        frozen.start()
        self.addCleanup(frozen.stop)

    def check_preserved(self):
        self.assertEqual(self.path.read_bytes(), self.original)
        with (self.root / "lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def label(self, request):
        block = text.render(request, "reader", NOW, "/bin/wake", str(self.root))
        return block.splitlines()[1].removeprefix("Request: ")

    def check_rejected(self, requests):
        # Probe both the Python IDs and the labels a reader could copy.
        queries = [None] + [r["id"] for r in requests] + [self.label(r) for r in requests]
        for read in (commands.status, commands.log):
            for query in queries:
                with self.assertRaises(StoreError):
                    read(self.store, query)
                self.check_preserved()
        with self.assertRaises(StoreError):
            with self.store.transaction():
                self.fail("invalid request IDs reached the transaction body")
        self.check_preserved()
        self.assertIsNone(peek_node(self.root))
        self.check_preserved()

    def check_valid(self, rows, events):
        listed = commands.status(self.store, None)["open"]
        self.assertEqual([(r["id"], r["subject"], r["body"]) for r in listed], rows)
        self.check_preserved()
        self.assertEqual(peek_node(self.root), "east")
        self.assertEqual(commands.log(self.store, None)["events"], events)
        self.check_preserved()
        for item in listed:
            rid = self.label(item)
            self.assertEqual(rid, item["id"])
            self.assertEqual(commands.status(self.store, rid)["request"], item)
            self.check_preserved()
            expected = [e for e in events if e["request"] == rid]
            self.assertEqual(commands.log(self.store, rid)["events"], expected)
            self.check_preserved()

    def check_restore(self, rows, with_events=True):
        requests, events = [], []
        for rid, subject, body in rows:
            req, sent = lifecycle.new_request(
                rid, None, "author", ["reader"], subject, body, 60, None, NOW)
            reply, acknowledged = lifecycle.ack(req, "reader", NOW)
            self.assertTrue(reply["ok"])
            requests.append(req)
            if with_events:
                events.extend(sent + acknowledged)
        data = dict(node="east", bots={}, requests=requests, events=events)
        self.original = json.dumps(data, indent=2).encode()
        self.path.write_bytes(self.original)
        ids = [rid for rid, _, _ in rows]
        if all(isinstance(rid, str) for rid in ids) and len(set(ids)) == len(ids):
            self.check_valid(rows, events)
        else:
            self.check_rejected(requests)

    def test_printed_seven_with_empty_history(self):
        blue, rust = ("7", *BLUE), (7, *RUST)
        for rows in ([blue, rust], [rust, blue], [rust]):
            with self.subTest(rows=rows):
                self.check_restore(rows, with_events=False)

    def test_staged_and_batch_restores(self):
        pairs = (("7", 7), (1, True), (0, False), ("True", True), ("7", 7.5),
                 ("7", None), ("7", []), ("7", {}), ("7", "7"), ("7", "07"),
                 ("7", "8"), ("1", "True"), ("True", "true"))
        start = time.monotonic()
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                left, right = rng.choice(pairs)
                rows = [(left, *BLUE), (right, *RUST)]
                rng.shuffle(rows)
                staged = rng.choice((False, True))
                with self.subTest(seed=seed, step=step, rows=rows, staged=staged):
                    if staged:
                        self.check_restore(rows[:1])
                    self.check_restore(rows)
        self.assertLess(time.monotonic() - start, 30)
