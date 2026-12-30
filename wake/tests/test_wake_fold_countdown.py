"""Zero-duration additions at the acknowledgement boundary."""
import random
import unittest
from datetime import timedelta, timezone

from wake import clock, text


MIDNIGHT = "2032-03-01T00:00:00"
UTC_BASE = "2032-02-29T18:30:00"
REQUEST = {
    "id": "01a", "from": "writer", "subject": "Review", "holders": [],
    "body": "Résumé\n確認 🕰\n", "ack_by": "2032-02-29T18:30:01Z",
}


class FoldCountdown(unittest.TestCase):
    def preview(self, moment, fraction, seconds):
        block = text.render(REQUEST, "reader", moment, "/wake", "/root")
        self.assertIn("Acknowledge within: %d seconds" % seconds, block.splitlines())
        self.assertIn(REQUEST["body"], block)
        self.assertEqual(clock.format(moment), UTC_BASE + fraction + "Z")
        return block

    def test_fractional_second(self):
        now = clock.parse(MIDNIGHT + ".0000001+05:30")
        self.assertEqual(self.preview(now, ".0000001", 0),
                         self.preview(now + timedelta(0), ".0000001", 0))

    def test_exact_second(self):
        now = clock.parse(MIDNIGHT + "+05:30")
        self.preview(now + timedelta(0), "", 1)

    def test_staged_and_batch_offsets(self):
        east = timezone(timedelta(minutes=330))
        for seed in range(10):
            rng = random.Random(seed)
            fraction = ".000000%d" % rng.randint(1, 999)
            offsets = [timedelta(0)] * rng.randint(2, 10)
            with self.subTest(seed=seed):
                staged = clock.parse(MIDNIGHT + fraction + "+05:30")
                batch = clock.parse(UTC_BASE + fraction + "Z") + sum(offsets, timedelta())
                expected = self.preview(batch, fraction, 0)
                for offset in offsets:
                    local = staged.astimezone(east) + offset
                    self.assertEqual(local.strftime("%Y-%m-%dT%H:%M:%S"), MIDNIGHT)
                    staged = local.astimezone(timezone.utc)
                    self.assertEqual(self.preview(staged, fraction, 0), expected)
