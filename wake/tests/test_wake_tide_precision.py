"""Zero elapsed time must preserve fractional UTC ordering."""
import random
import unittest
from datetime import timedelta

from wake import clock


class TidePrecision(unittest.TestCase):
    def test_boundary(self):
        label = "2040-02-29T23:59:59.0000002Z"
        start = clock.parse(label)
        shifted = start - timedelta(0)
        for digit, expected in ((1, 0), (2, 1), (3, 1)):
            end = clock.parse(f"2040-03-01T00:00:00.000000{digit}Z")
            with self.subTest(digit=digit):
                self.assertEqual(clock.whole_seconds(shifted, end), expected)
                self.assertEqual(end - shifted, timedelta(seconds=1))
        self.assertEqual(clock.format(shifted), label)
        self.assertEqual(clock.order_key(shifted), clock.order_key(start))

    def test_isolated_updates(self):
        end = clock.parse("2041-01-01T00:00:01.1234566Z")
        labels = [f"2041-01-01T00:00:00.123456{i}Z" for i in (5, 6, 7)]
        for seed in range(10):
            rng = random.Random(seed)
            values = [clock.parse(f"2041-01-01T01:00:00.123456{i}+01:00")
                      for i in (5, 6, 7)]
            keys = list(map(clock.order_key, values))
            for step in rng.sample(range(3), 3):
                with self.subTest(seed=seed, index=step):
                    for _ in range(rng.randint(1, 5)):
                        values[step] = values[step] - timedelta(0)
                    for i, value in enumerate(values):
                        for read in (value, value, clock.parse(clock.format(value))):
                            self.assertEqual(clock.format(read), labels[i])
                            self.assertEqual(clock.order_key(read), keys[i])
                            self.assertEqual(clock.whole_seconds(read, end), (1, 1, 0)[i])
                    values[step] = clock.parse(clock.format(values[step]))

    def test_long_tail_and_nonzero_delta(self):
        label = "2030-01-01T00:00:00.000000000009Z"
        start = clock.parse(label)
        self.assertEqual(clock.format(start - timedelta(0)), label)
        earlier = start - timedelta(microseconds=1)
        self.assertEqual(clock.format(earlier), "2029-12-31T23:59:59.999999Z")
        self.assertEqual(clock.whole_seconds(start, clock.parse(label[:19] + "Z")), -1)
