"""Offline checks for unchanged datetime replacements at a countdown boundary."""
import copy
import random
import unittest
from datetime import timedelta, timezone

from wake import clock, text


EARLY = "2048-02-29T00:00:00.0000010Z"
LATER = "2048-02-29T00:00:00.0000011Z"
DEADLINE = "2048-02-29T00:00:01.000001Z"


class SketchbookPrecision(unittest.TestCase):
    def check_later(self, moment):
        self.assertEqual(clock.format(moment), LATER)
        self.assertGreater(clock.order_key(moment), clock.order_key(clock.parse(EARLY)))
        self.assertEqual(clock.whole_seconds(moment, clock.parse(DEADLINE)), 0)
        request = {
            "id": "sketch", "from": "artist", "subject": "Draft",
            "body": "Review", "holders": [], "ack_by": DEADLINE,
        }
        block = text.render(request, "editor", moment, "/fake/wake", "/fake/root")
        self.assertIn("Acknowledge within: 0 seconds", block.splitlines())

    def test_unchanged_replacement(self):
        self.check_later(clock.parse(LATER).replace())

    def test_adjacent_microsecond_and_copy(self):
        earlier = clock.parse(EARLY).replace()
        self.assertEqual(clock.format(earlier), "2048-02-29T00:00:00.000001Z")
        self.assertEqual(clock.whole_seconds(earlier, clock.parse(DEADLINE)), 1)
        original = clock.parse(LATER)
        self.check_later(original)
        self.check_later(copy.copy(original))

    def test_repeated_operations(self):
        for seed in range(10):
            rng = random.Random(seed)
            moment = clock.parse(LATER)
            operations = ["read", "copy", "deepcopy", "offset", "replace"] * 4
            rng.shuffle(operations)
            for step, operation in enumerate(operations):
                with self.subTest(seed=seed, step=step, operation=operation):
                    if operation == "copy":
                        moment = copy.copy(moment)
                    elif operation == "deepcopy":
                        moment = copy.deepcopy(moment)
                    elif operation == "offset":
                        minutes = rng.choice((-420, -210, 330, 345))
                        moment = moment.astimezone(timezone(timedelta(minutes=minutes)))
                    elif operation == "replace":
                        moment = moment.replace()
                    self.check_later(moment)
