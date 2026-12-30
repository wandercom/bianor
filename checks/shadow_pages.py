"""Offline audit regression. Run with python3 -m checks.shadow_pages."""
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from wake import audit, commands
from wake.store import Store


def stamp(tick):
    """Integer tenths of a microsecond within the first minute of 2032."""
    seconds, fraction = divmod(tick, 10_000_000)
    return f"2032-01-01T00:00:{seconds:02}.{fraction:07}".rstrip("0").rstrip(".") + "Z"


class ShadowPages(unittest.TestCase):
    def check_pages(self, split):
        for rid, expected in self.states.items():
            req = commands.status(self.store, rid)["request"]
            self.assertEqual((req["id"], req["state"], req["to"]), (rid, *expected))

        record = audit.Record({"desk": self.store.root})
        counts, expected_counts = [], []
        pages, expected_pages = [], []
        for low, high in ((0, split), (split, 30_000_000)):
            start, end = map(audit._moment, (stamp(low), stamp(high)))
            expected = [(stamp(t), "desk/" + rid, kind, bot + "@desk", False)
                        for t, rid, kind, bot in self.ledger if low <= t < high]
            expected_pages.append(sorted(expected))
            expected_counts.append(sum(row[2] == "acknowledged" for row in expected))
            rows = map(audit.feed_row, record.between(start, end))
            pages.append(sorted((r["at"], r["message"], r["kind"], r["bot"], r["repeat"])
                                for r in rows))
            counts.append(audit.count(record, "acknowledged", start, end))
        with self.subTest(action=self.action, split=stamp(split), view="count"):
            self.assertEqual(counts, expected_counts)
        with self.subTest(action=self.action, split=stamp(split), view="feed"):
            self.assertEqual(pages, expected_pages)

    def replay(self, root, order, split):
        self.store = Store(root)
        self.states = {}
        self.ledger = []
        ids = {}
        with patch.dict(os.environ, BIANOR_WAKE_NOW=stamp(0)):
            for bot in ("first", "second"):
                commands.register(self.store, bot, "manual", [])
            for name in order:
                route = ["first", "second"] if name == "relay" else ["first"]
                rid = commands.send(self.store, "sender", route, name, "note", 60, "desk")["request"]
                ids[name] = rid
                self.states[rid] = ("sent", "first")
                self.ledger.append((0, rid, "sent", "first"))
                self.action = "send " + name
                self.check_pages(split)

            if "relay" in ids:
                rid = ids["relay"]
                os.environ["BIANOR_WAKE_NOW"] = stamp(5_000_000)
                self.assertTrue(commands.decline(self.store, rid, "first", "busy")["ok"])
                self.states[rid] = ("sent", "second")
                self.ledger.extend([(5_000_000, rid, "declined", "first"),
                                    (5_000_000, rid, "handed-on", "second")])
                self.action = "handoff"
                self.check_pages(split)

            for name in order:
                rid = ids[name]
                bot = self.states[rid][1]
                os.environ["BIANOR_WAKE_NOW"] = stamp(split)
                self.assertTrue(commands.ack(self.store, rid, bot)["ok"])
                self.states[rid] = ("acknowledged", bot)
                self.ledger.append((split, rid, "acknowledged", bot))
                self.action = "ack " + name
                self.check_pages(split)
            if "relay" in ids:
                os.environ["BIANOR_WAKE_NOW"] = stamp(20_000_000)
                self.assertTrue(commands.ack(self.store, ids["relay"], "second")["ok"])
                self.action = "duplicate"
                self.check_pages(split)

    def test_seeded_windows(self):
        for seed in range(10):
            rng = random.Random(seed)
            split = {0: 10_000_000, 1: 11_234_560, 5: 10_000_001}.get(
                seed, 10_000_000 + rng.randrange(1, 1_000_000) * 10 + rng.randrange(1, 10))
            orders = [("direct",)] if seed == 5 else [("direct", "relay"), ("relay", "direct")]
            for order in orders:
                with self.subTest(seed=seed, order=order), tempfile.TemporaryDirectory() as home:
                    self.replay(Path(home) / "desk", order, split)


if __name__ == "__main__":
    unittest.main()
