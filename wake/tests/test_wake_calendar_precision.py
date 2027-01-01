"""Calendar replacements at a fractional acknowledgement boundary."""
import random
import unittest
from datetime import timedelta, timezone

from wake import clock, text


EARLY = "2040-06-01T00:00:00.123456Z"
LATER = "2040-06-01T00:00:00.1234567Z"
REQUEST = {
    "id": "01a", "subject": "Crane", "from": "builder", "body": "Review",
    "holders": [], "ack_by": "2040-06-01T00:00:01.123456Z",
}


class CalendarPrecision(unittest.TestCase):
    def test_staged_and_batch_replacements(self):
        earlier = clock.parse(EARLY)
        for seed in range(10):
            fields = ["month", "year", "microsecond", "fold", "tzinfo"]
            random.Random(seed).shuffle(fields)
            for stamp, seconds in ((LATER, 0), (EARLY, 1)):
                original = staged = clock.parse(stamp)
                changes = {}
                for field in ["day", *fields]:
                    with self.subTest(seed=seed, stamp=stamp, field=field):
                        changes[field] = getattr(staged, field)
                        staged = staged.replace(**{field: changes[field]})
                        batch = original.replace(**changes)
                        for moment in (staged, batch):
                            self.assertEqual(clock.format(moment), stamp)
                            self.assertEqual(clock.order_key(moment), clock.order_key(original))
                            if stamp == LATER:
                                self.assertGreater(clock.order_key(moment), clock.order_key(earlier))
                            lines = text.render(
                                REQUEST, "editor", moment, "/fake/wake", "/fake/root"
                            ).splitlines()
                            self.assertIn("Request: 01a", lines)
                            self.assertIn("Subject: Crane", lines)
                            self.assertIn("Acknowledge within: %d seconds" % seconds, lines)

    def test_changed_fields_discard_tail(self):
        moment = clock.parse(LATER)
        for change in ({"day": 2}, {"fold": 1}, {"tzinfo": timezone(timedelta(hours=1))}):
            with self.subTest(change=change):
                changed = moment.replace(**change)
                expected = clock.parse(EARLY).replace(**change)
                self.assertEqual(clock.order_key(changed), clock.order_key(expected))
