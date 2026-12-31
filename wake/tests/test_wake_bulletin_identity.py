"""A restored request ID must identify exactly one bulletin."""
import fcntl
import io
import json
import random
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wake import cli, clock, commands, lifecycle
from wake.errors import StoreError
from wake.store import Store


NOW = clock.parse("2031-04-05T12:00:00Z")
FIRST, SECOND = "r-0000000001", "r-0000000002"
BULLETINS = (
    ("Bronze shades the path.", "Bronze shades the path.\n\nMoss rims the base."),
    ("Slate catches light.", "Slate catches\nlight.\n\nWater beads on the edge."),
)


class BulletinIdentity(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "state.json"
        self.store = Store(self.root)
        frozen = patch.object(clock, "now", return_value=NOW)
        frozen.start()
        self.addCleanup(frozen.stop)

    def restore(self, rows, with_events=False, node=None):
        requests, events = [], []
        for rid, subject, body in rows:
            req, sent = lifecycle.new_request(
                rid, None, "author", ["reader"], subject, body, 60, None, NOW)
            requests.append(req)
            if with_events:
                events.extend(sent)
                events.extend(lifecycle.mark_delivered(req, NOW))
        state = dict(bots={}, requests=requests, events=events)
        if node is not None:
            state["node"] = node
        self.original = json.dumps(state, indent=2).encode()
        self.path.write_bytes(self.original)
        return events

    def check_preserved(self):
        self.assertEqual(self.path.read_bytes(), self.original)
        with (self.root / "lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def check_rejected(self, rid):
        for query in (None, rid):
            with self.assertRaises(StoreError):
                commands.status(self.store, query)
            self.check_preserved()
        with self.assertRaises(StoreError):
            with self.store.transaction():
                self.fail("duplicate request IDs reached the transaction body")
        self.check_preserved()

    def check_status(self, rows):
        listed = commands.status(self.store, None)["open"]
        self.assertEqual([(r["id"], r["subject"], r["body"]) for r in listed], rows)
        self.check_preserved()
        for row in reversed(listed):
            detail = commands.status(self.store, row["id"])["request"]
            self.assertEqual(detail, row)
            self.check_preserved()

    def test_staged_and_batch_restores(self):
        for first, second in (BULLETINS, BULLETINS[::-1]):
            for staged in (False, True):
                for rid in (FIRST, SECOND):
                    with self.subTest(first=first[0], staged=staged, second_id=rid):
                        rows = [(FIRST, *first)]
                        if staged:
                            self.restore(rows)
                            self.check_status(rows)
                        rows.append((rid, *second))
                        self.restore(rows)
                        if rid == FIRST:
                            self.check_rejected(rid)
                        else:
                            self.check_status(rows)

    def test_open_and_completed_requests_cannot_share_an_id(self):
        opened = (FIRST, *BULLETINS[0])
        completed = (SECOND, *BULLETINS[1])
        for rows in ([opened, completed], [completed, opened]):
            with self.subTest(first_id=rows[0][0]):
                self.restore(rows, with_events=True)
                self.assertTrue(commands.ack(self.store, SECOND, "reader")["ok"])
                self.assertTrue(commands.done(self.store, SECOND, "reader", "Read.")["ok"])
                self.original = self.path.read_bytes()
                self.check_status([opened])
                detail = commands.status(self.store, SECOND)["request"]
                self.assertEqual(detail["state"], lifecycle.DONE)
                self.assertEqual((detail["id"], detail["subject"], detail["body"]), completed)
                self.check_preserved()

                # Restore the completed request and its events under the open ID.
                self.original = self.original.replace(SECOND.encode(), FIRST.encode())
                self.path.write_bytes(self.original)
                self.check_rejected(FIRST)

    def test_where_and_peers_on_named_restore(self):
        node = commands.node(self.store, "east")["node"]
        for rid, expected in ((FIRST, None), (SECOND, "east")):
            with self.subTest(second_id=rid):
                rows = [(FIRST, *BULLETINS[0]), (rid, *BULLETINS[1])]
                self.restore(rows, node=node)
                out = io.StringIO()
                with redirect_stdout(out), patch("wake.store.fcntl.flock") as lock:
                    self.assertEqual(cli.main(["--root", str(self.root), "where"]), 0)
                lock.assert_not_called()
                reply = json.loads(out.getvalue())
                self.assertIs(reply["ok"], True)
                self.assertEqual(reply["node"], expected)
                self.check_preserved()

                if rid == FIRST:
                    with self.assertRaises(StoreError):
                        commands.peers(self.store)
                    self.check_preserved()
                    self.check_rejected(rid)
                else:
                    self.assertEqual(commands.peers(self.store)["node"], "east")
                    self.check_preserved()
                    self.check_status(rows)

    def test_restore_sequences(self):
        start = time.monotonic()
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                ids = rng.sample(range(1, 10), rng.randint(2, 6))
                duplicate = rng.choice((True, False))
                if duplicate:
                    source, target = rng.sample(range(len(ids)), 2)
                    ids[target] = ids[source]
                rows = [(f"r-{n:010d}", *rng.choice(BULLETINS)) for n in ids]
                with self.subTest(seed=seed, step=step, ids=ids):
                    events = self.restore(rows, with_events=True)
                    if duplicate:
                        self.check_rejected(rows[target][0])
                    else:
                        self.check_status(rows)
                        self.assertEqual(commands.log(self.store, None)["events"], events)
                        self.check_preserved()
        self.assertLess(time.monotonic() - start, 30)
