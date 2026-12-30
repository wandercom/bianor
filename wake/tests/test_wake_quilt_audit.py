"""Local audit snapshots of copies that arrive at or after their deadline."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from wake import audit, clock, lifecycle


def stamp(second):
    return "2030-02-01T00:00:%02dZ" % second


START, END = clock.parse(stamp(3)), clock.parse(stamp(6))


class QuiltAudit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.roots = {}

    def write(self, node, entries):
        root = self.base / node
        root.mkdir(exist_ok=True)
        self.roots[node] = str(root)
        data = dict(node=node, bots={}, requests=[req for req, _ in entries],
                    events=[event for _, events in entries for event in events])
        (root / "state.json").write_text(json.dumps(data), encoding="utf-8")

    def copy(self, number, deadline=2, turn=1):
        origin = dict(node="bolt", request="r-%010d" % number, turn=turn)
        return lifecycle.received("r-%010d" % (100 + number), "ask@bolt", "read",
                                  "Subject %d" % number, "Body %d" % number,
                                  stamp(deadline), origin, START)

    def check_snapshot(self, numbers, sender=False, confirmed=False):
        record = audit.Record(self.roots)
        feed = [audit.feed_row(e) for e in record.between(START, END)]
        expected = [("bolt/r-%010d" % n, "leaf", True) for n in numbers if n != 10]
        if confirmed:
            expected.append(("bolt/r-0000000009", "bolt", False))
        for kind in ("timed-out", "unclaimed"):
            outcomes = [(e["thread"], e["place"], e["repeat"]) for e in feed
                        if e["kind"] == kind]
            self.assertCountEqual(outcomes, expected, kind)
            self.assertEqual(audit.count(record, kind, START, END), int(confirmed), kind)
        rows = record.rows(END)
        self.assertCountEqual([r["thread"] for r in rows], ["bolt/r-%010d" % n for n in numbers])
        for row in rows:
            n = int(row["thread"].split("-")[-1])
            mid = row["thread"] if sender and n == 9 else "leaf/r-%010d" % (100 + n)
            self.assertEqual(row["message"], mid)
            given = SimpleNamespace(command="words", message=mid, why="Check summary")
            found = dict(roots=self.roots, looks=str(self.base / "looks"))
            words = audit._admin(given, found, "reviewer")
            self.assertEqual((row["subject"], words["thread"], words["body"]),
                             ("Subject %d" % n, row["thread"], "Body %d" % n))

    def test_sender_decision(self):
        self.write("leaf", [self.copy(9)])
        self.check_snapshot([9])
        req, events = lifecycle.new_request("r-0000000009", None, "ask", ["read@leaf"],
                                            "Subject 9", "Body 9", 2, None, clock.parse(stamp(0)))
        self.write("bolt", [(req, events)])
        self.check_snapshot([9], sender=True)
        events.extend(lifecycle.apply_due(req, clock.parse(stamp(5))))
        self.write("bolt", [(req, events)])
        self.check_snapshot([9], sender=True, confirmed=True)

    def test_staged_and_batch(self):
        for seed in range(10):
            numbers = [9, 10, 11, 12]
            random.Random(seed).shuffle(numbers)
            for staged in (True, False):
                with self.subTest(seed=seed, staged=staged):
                    entries = []
                    for n in numbers:
                        entries.append(self.copy(n, deadline=3 if n == 10 else 2))
                        if staged:
                            self.write("leaf", entries)
                            self.check_snapshot(numbers[:len(entries)])
                    if not staged:
                        self.write("leaf", entries)
                        self.check_snapshot(numbers)

    def test_latest_turn_supplies_summary(self):
        self.write("leaf", [self.copy(9)])
        self.write("twig", [self.copy(9, deadline=5, turn=2)])
        rows = audit.Record(self.roots).rows(END)
        self.assertEqual([r["message"] for r in rows], ["twig/r-0000000109"])
