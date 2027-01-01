"""A copied Request label must reopen the same calendar deadline."""
import fcntl
import json
import random
import tempfile
import time
import unittest
from pathlib import Path

from wake import clock, commands, text
from wake.errors import StoreError
from wake.store import Store, peek_node


NOW = clock.parse("2040-02-29T23:59:59.0000002Z")
BEET = {"id": "7", "from": "bed", "subject": "beet", "body": "winter",
        "ack_by": "2040-03-01T00:00:00.0000002Z"}
LEEK = {"id": "72", "from": "bed", "subject": "leek", "body": "spring",
        "ack_by": "2040-03-01T00:00:01.0000002Z"}
PEA = {"id": "723", "from": "bed", "subject": "pea", "body": "summer",
       "ack_by": "2040-03-01T00:00:02.0000002Z"}
SECONDS = {"beet": 1, "leek": 2, "pea": 3}
BREAKS = ("\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


class CalendarLabelReads(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "state.json"
        self.path.touch(mode=0o600)
        self.store = Store(self.root)

    def check_locked(self, rows, valid):
        if not valid:
            with self.assertRaises(StoreError):
                with self.store.transaction():
                    self.fail("a multiline request ID reached the transaction body")
            return

        with self.store.transaction() as data:
            for expected in reversed(rows):
                row = commands.find(data, expected["id"])
                self.assertEqual(row, expected)
                lines = text.render(row, "tray", NOW, "/preview", "/bed").splitlines()
                self.assertEqual(lines[1], "Request: " + expected["id"])
                label = lines[1].removeprefix("Request: ")
                self.assertEqual(commands.find(data, label), expected)
                seconds = SECONDS[expected["subject"]]
                self.assertEqual(lines[4], f"Acknowledge within: {seconds} seconds")

    def check_restore(self, rows, *, valid, peek_first=False):
        state = dict(node="late", bots={}, events=[], requests=rows)
        original = json.dumps(state, indent=2).encode()
        self.path.write_bytes(original)
        readers = ("peek", "locked") if peek_first else ("locked", "peek")
        for reader in readers:
            if reader == "peek":
                self.assertEqual(peek_node(self.root), "late" if valid else None)
            else:
                self.check_locked(rows, valid)
                with (self.root / "lock").open("rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.path.read_bytes(), original)

    def test_split_label_and_neighbors(self):
        self.check_restore([BEET, LEEK], valid=True)
        self.check_restore([BEET, dict(LEEK, id="7\n2")], valid=False)
        self.check_restore([LEEK, BEET], valid=True, peek_first=True)

    def test_line_breaks_without_a_matching_prefix(self):
        for br in BREAKS:
            for rid in (br + "72", "7" + br + "2", "72" + br):
                with self.subTest(rid=rid):
                    self.check_restore([dict(LEEK, id=rid)], valid=False, peek_first=True)

    def test_overlapping_restores(self):
        groups = ([BEET, LEEK], [LEEK, PEA], [BEET, LEEK, PEA])
        start = time.monotonic()
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                rows = rng.choice(groups).copy()
                valid = rng.choice((True, False))
                separator = rng.choice(("", " ", "\t", r"\n")) if valid else rng.choice(BREAKS)
                rid = rows[-1]["id"]
                rows[-1] = dict(rows[-1], id=rid[:-1] + separator + rid[-1])
                rng.shuffle(rows)
                with self.subTest(seed=seed, step=step, ids=[row["id"] for row in rows]):
                    self.check_restore(rows, valid=valid, peek_first=rng.choice((True, False)))
        self.assertLess(time.monotonic() - start, 30)
