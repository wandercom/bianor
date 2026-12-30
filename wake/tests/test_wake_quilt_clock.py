"""Check copied archive labels against fixed UTC instants."""
import random
import unittest
from copy import copy, deepcopy
from io import StringIO

from wake import clock


UTC = "2040-02-29T00:00:00"
FRACTIONS = ("", ".0000001", ".000001", ".123456000001")
LABELS = [UTC + fraction + "Z" for fraction in FRACTIONS]
OFFSETS = (
    (UTC, "Z"),
    ("2040-02-28T19:00:00", "-05:00"),
    ("2040-02-29T05:30:00", "+05:30"),
)


def reopen(offset):
    local, zone = offset
    with StringIO("\n".join(local + f + zone for f in FRACTIONS)) as archive:
        return [clock.parse(line.strip()) for line in archive]


class QuiltClock(unittest.TestCase):
    def check_labels(self, moments):
        self.assertEqual(list(map(clock.format, moments)), LABELS)
        for earlier, later in zip(moments, moments[1:]):
            self.assertLess(clock.order_key(earlier), clock.order_key(later))
            self.assertEqual(clock.whole_seconds(earlier, later), 0)
            self.assertEqual(clock.whole_seconds(later, earlier), -1)

    def test_deepcopy(self):
        self.check_labels(deepcopy(reopen(OFFSETS[0])))

    def test_archive_actions(self):
        for seed in range(10):
            rng = random.Random(seed)
            offset = 0
            moments = reopen(OFFSETS[offset])
            actions = ["copy", "deepcopy", "read", "offset", "reopen"] * 10
            rng.shuffle(actions)
            for step, action in enumerate(actions):
                with self.subTest(seed=seed, step=step, action=action):
                    if action == "copy":
                        moments = list(map(copy, moments))
                    elif action == "deepcopy":
                        moments = deepcopy(moments)
                    elif action == "read":
                        self.check_labels(moments)
                    else:
                        if action == "offset":
                            offset = (offset + rng.choice((1, 2))) % len(OFFSETS)
                        moments = reopen(OFFSETS[offset])
                    self.check_labels(moments)
