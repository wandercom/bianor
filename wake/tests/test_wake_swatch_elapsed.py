"""Elapsed seconds across offset changes for Wake's unittest discovery step."""
import random
import unittest
from datetime import datetime, timedelta, tzinfo

from wake import clock


EPOCH = datetime(1970, 1, 1)
ZERO = timedelta(0)
BEFORE = "1969-12-31T23:59:59"
AFTER = "1970-01-01T00:00:00"


class EpochZone(tzinfo):
    """Offset zero before the UTC epoch, then a fixed signed jump."""

    def __init__(self, seconds):
        self.jump = timedelta(seconds=seconds)

    def fromutc(self, value):
        utc = value.replace(tzinfo=None)
        if utc < EPOCH:
            return value
        return (value + self.jump).replace(fold=int(utc < EPOCH - self.jump))

    def utcoffset(self, value):
        if value is None:
            return None
        wall = value.replace(tzinfo=None)
        boundary = EPOCH + self.jump
        low, high = sorted((EPOCH, boundary))
        if low <= wall < high:
            return self.jump if value.fold else ZERO
        return self.jump if wall >= high else ZERO

    def dst(self, value):
        return ZERO


class SwatchElapsed(unittest.TestCase):
    def check_pair(self, first, last, jump, forward, reverse):
        start, end = clock.parse(first + "Z"), clock.parse(last + "Z")
        zone = EpochZone(jump)
        a, b = start.astimezone(zone), end.astimezone(zone)
        self.assertEqual(clock.format(a), clock.format(start))
        self.assertEqual(clock.format(b), clock.format(end))
        for left, right in ((start, end), (a, b), (a, end)):
            self.assertEqual(clock.whole_seconds(left, right), forward)
            self.assertEqual(clock.whole_seconds(right, left), reverse)

    def test_epoch_step(self):
        self.check_pair(BEFORE, AFTER, 3600, 1, -1)

    def test_adjacent_seconds(self):
        self.check_pair("1969-12-31T23:59:58", BEFORE, 3600, 1, -1)
        self.check_pair(AFTER, "1970-01-01T00:00:01", 3600, 1, -1)

    def test_repeated_wall_time(self):
        self.check_pair(BEFORE, AFTER, -1, 1, -1)

    def test_seeded_groups(self):
        for seed in range(10):
            rng = random.Random(seed)
            jump = rng.randint(2, 7200)
            micro = rng.randrange(1000000)
            for step in (jump, -jump, 0):
                with self.subTest(seed=seed, step=step):
                    # Equal microseconds force the remaining digits to decide.
                    x, y = sorted(rng.sample(range(1, 1000), 2))
                    first = BEFORE + ".%06d%03d" % (micro, y)
                    last = AFTER + ".%06d%03d" % (micro, x)
                    self.check_pair(first, last, step, 0, -1)
