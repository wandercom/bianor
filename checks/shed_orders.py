"""Offline audit regressions with integer ticks of one tenth of a microsecond."""
import json
import random
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wake import audit, clock


SECOND = 10_000_000
LIMIT = 10 * SECOND


def stamp(ticks):
    seconds, fraction = divmod(ticks, SECOND)
    suffix = (".%07d" % fraction).rstrip("0").rstrip(".")
    return "2030-01-01T00:00:%02d%sZ" % (seconds, suffix)


class ShedOrders(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "shed"
        root.mkdir()
        self.path = root / "state.json"
        self.settings = {"roots": {"shed": str(root)}, "looks": str(root.parent / "looks")}
        self.reset_fixture()

    def reset_fixture(self):
        self.data = {"bots": {}, "requests": [], "events": []}
        self.model = {}
        self.history = []
        self.now = LIMIT

    def save(self):
        self.path.write_text(json.dumps(self.data), encoding="utf-8")

    def add(self, *items):
        for number, created, deadline, state in items:
            rid = "r-%010d" % number
            mid = "shed/" + rid
            self.model[mid] = (created, deadline, state)
            self.data["requests"].append({
                "id": rid, "from": "author", "to": ["reader"], "holders": [{"bot": "reader"}],
                "subject": "Sample", "body": "Example", "state": state,
                "created": stamp(created), "ack_by": stamp(deadline)})
            for offset, kind in enumerate(("sent", "delivered", "acknowledged")):
                self.history.append((created + offset, mid, kind))
                self.data["events"].append({"at": stamp(created + offset), "kind": kind,
                                            "request": rid, "bot": "reader", "detail": None})
                if kind == state:
                    break
        self.save()

    def check_views(self):
        record = audit.Record(self.settings["roots"])
        now = clock.parse(stamp(self.now))
        newest = sorted(self.model, key=lambda mid: (self.model[mid][0], mid), reverse=True)
        expected = []
        for mid in newest:
            created, deadline, state = self.model[mid]
            expected.append((mid, stamp(created), state, state != "acknowledged" and self.now > deadline))

        def rows(messages):
            return [(m["message"], m["sent_at"], m["state"], m["late"]) for m in messages]

        def events(entries):
            return [(e["at"], e["message"], e["kind"]) for e in entries]

        chronological = [(stamp(t), mid, kind)
                         for t, mid, kind in sorted(self.history, key=lambda event: event[0])]
        self.assertEqual(events(record.events), chronological)
        self.assertEqual(rows(record.rows(now)), expected)
        self.assertEqual(rows(record.rows(now, bot="reader@shed")), expected)
        with patch.object(clock, "now", return_value=now):
            export = audit._admin(Namespace(command="export"), self.settings, "observer")
        self.assertEqual([thread["thread"] for thread in export["threads"]], newest)
        for item, thread in zip(expected, export["threads"]):
            mid = item[0]
            self.assertEqual(rows(thread["messages"]), [item])
            self.assertEqual(events(thread["steps"]), [e for e in chronological if e[1] == mid])
            self.assertEqual(thread, audit._thread(record, mid, now))

    def test_fractional_order(self):
        older = (2, 2 * SECOND + 1, LIMIT, "sent")
        newer = (1, 2 * SECOND + 2, LIMIT, "sent")
        for batch in (False, True):
            with self.subTest(batch=batch):
                self.reset_fixture()
                if batch:
                    self.add(older, newer)
                else:
                    self.add(older)
                    self.check_views()
                    self.add(newer)
                self.check_views()
                self.data["requests"].reverse()
                self.save()
                self.check_views()

    def test_waiting_deadline(self):
        self.add((1, 2 * SECOND, LIMIT, "delivered"))
        for delta in (-1, 0, 1, 10):
            with self.subTest(delta=delta):
                self.now = LIMIT + delta
                self.check_views()

    def test_microsecond_and_tie(self):
        self.add((3, SECOND, LIMIT, "sent"), (1, SECOND + 10, LIMIT, "sent"),
                 (2, SECOND + 10, LIMIT, "acknowledged"))
        self.now = LIMIT + 10
        self.check_views()

    def test_seeded_sequences(self):
        actions = ("single", "batch", "reverse", "reload", "read", "export")
        for seed in range(10):
            rng = random.Random(seed)
            self.reset_fixture()
            self.add((1, SECOND, LIMIT, "sent"))
            for step in range(50):
                action = rng.choices(actions, weights=(4, 2, 2, 1, 5, 1))[0]
                with self.subTest(seed=seed, step=step, action=action):
                    if action in ("single", "batch"):
                        first = len(self.model) + 1
                        count = 1 if action == "single" else 3
                        self.add(*[(n, 2 * SECOND + rng.randrange(21), LIMIT + rng.randrange(4),
                                    rng.choice(("sent", "delivered", "acknowledged")))
                                   for n in range(first, first + count)])
                    elif action == "reverse":
                        self.data["requests"].reverse()
                        self.save()
                    elif action == "reload":
                        self.data = json.loads(self.path.read_text(encoding="utf-8"))
                    elif action == "read":
                        deadline = rng.choice(list(self.model.values()))[1]
                        self.now = deadline + rng.choice((-10, -1, 0, 1, 10))
                    # Every action, including a standalone export, checks all views.
                    self.check_views()


if __name__ == "__main__":
    unittest.main()
