"""Offline daybook reads across a whole-second acknowledgement boundary."""
import random
import unittest
from datetime import timedelta

from wake import clock, text


class DaybookPrecision(unittest.TestCase):
    def test_daybook(self):
        for seed in range(10):
            rng = random.Random(seed)
            for day, tomorrow in (("2030-12-31", "2031-01-01"),
                                  ("2032-02-29", "2032-03-01")):
                deadline = tomorrow + "T00:00:00Z"
                prefix = day + "T23:59:59."
                offset = tomorrow + "T05:29:59."
                records = [offset + "0000001+05:30", prefix + "0000001Z",
                           prefix + "000001Z"]
                fractions = ["0000001", "0000001", "000001"]
                moments = list(map(clock.parse, records))
                operations = ["read", "read", "update", "reopen"] * 3
                rng.shuffle(operations)
                for step, action in enumerate(["read"] + operations + ["reopen"]):
                    with self.subTest(seed=seed, day=day, step=step, action=action):
                        if action == "update":
                            i = rng.randrange(2)
                            fractions[i] = "000000" + str(rng.randrange(2, 10))
                            moments[i] = clock.parse(prefix + fractions[i] + "Z")
                        elif action == "reopen":
                            moments = list(map(clock.parse, records))
                        for i, original in enumerate(moments):
                            moment = original - timedelta(0)
                            records[i] = clock.format(moment)
                            self.assertEqual(records[i], prefix + fractions[i] + "Z")
                            self.assertEqual(clock.order_key(moment),
                                             clock.order_key(original + timedelta(0)))
                            self.check_countdown(moment, deadline, 0)
                            moments[i] = moment

    def check_countdown(self, moment, deadline, seconds):
        self.assertEqual(clock.whole_seconds(moment, clock.parse(deadline)), seconds)
        request = {
            "id": "daybook", "from": "writer", "subject": "Draft",
            "body": "Review", "holders": [], "ack_by": deadline,
        }
        block = text.render(request, "editor", moment, "wake", ".")
        self.assertIn(f"Acknowledge within: {seconds} seconds", block.splitlines())

    def test_interval_and_nonzero_adjustments(self):
        start = clock.parse("2030-12-31T19:59:59.000001123456-04:00")
        end = clock.parse("2031-01-01T00:00:00.000001Z")
        second = timedelta(seconds=1)
        self.assertEqual(end - start, second)
        self.assertEqual(start - end, -second)
        self.assertEqual(clock.whole_seconds(end, start - timedelta(0)), -1)
        self.assertEqual(clock.format(start - second), "2030-12-31T23:59:58.000001Z")
        self.assertEqual(clock.format(start - -second), clock.format(end))
        self.check_countdown(start - timedelta(0), clock.format(end), 0)
        self.check_countdown(clock.parse("2030-12-31T23:59:59.000001Z")
                             - timedelta(0), clock.format(end), 1)
