"""Reapplying the same timezone at a whole-second countdown boundary."""
import random
import unittest

from wake import clock, text


class MosaicPrecision(unittest.TestCase):
    def test_timezone_with_unchanged_fields(self):
        label = "2044-03-01T00:00:00.0000011Z"
        original = clock.parse(label)
        earlier = clock.parse("2044-03-01T00:00:00.0000010Z")
        deadline = clock.parse("2044-03-01T00:00:01.000001Z")
        for field in ("second", "microsecond"):
            with self.subTest(field=field):
                moment = original.replace(
                    tzinfo=original.tzinfo, **{field: getattr(original, field)}
                )
                self.assertEqual(clock.format(moment), label)
                self.assertGreater(clock.order_key(moment), clock.order_key(earlier))
                self.assertEqual(clock.whole_seconds(moment, deadline), 0)

    def test_repeated_timezone_replacement(self):
        utc = "2044-03-01T00:00:00."
        deadline = "2044-03-01T00:00:01.000001Z"
        end = clock.parse(deadline)
        request = {
            "id": "mosaic", "from": "artist", "subject": "Tiles",
            "body": "Review", "holders": [], "ack_by": deadline,
        }
        for seed in range(10):
            rng = random.Random(seed)
            for prefix, zone in ((utc, "Z"), ("2044-02-29T19:00:00.", "-05:00")):
                moments = [clock.parse(prefix + fraction + zone)
                           for fraction in ("0000010", "0000011", "0000012")]
                for step in range(4):
                    for index in range(3):
                        moment = moments[index]
                        for _ in range(rng.randint(1, 5)):
                            moment = moment.replace(tzinfo=moment.tzinfo)
                        moments[index] = moment
                    with self.subTest(seed=seed, zone=zone, step=step):
                        first, second, third = map(clock.order_key, moments)
                        self.assertLess(first, second)
                        self.assertLess(second, third)
                        for moment, fraction, left in zip(
                            moments, ("000001", "0000011", "0000012"), (1, 0, 0)
                        ):
                            self.assertEqual(clock.format(moment), utc + fraction + "Z")
                            self.assertEqual(clock.whole_seconds(moment, end), left)
                            block = text.render(request, "editor", moment, "/fake/wake", "/fake/root")
                            self.assertIn("Acknowledge within: %d seconds" % left, block.splitlines())
