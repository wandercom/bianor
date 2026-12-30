"""Fixed-offset replacement at the acknowledgement boundary."""
import random
import unittest
from datetime import timedelta, timezone

from wake import clock, text


EAST = timedelta(minutes=330)
YEAR_END = "2032-12-31T23:59:59"
NEXT_YEAR = "2033-01-01T00:00:00Z"
TAIL = ".0000001"


class PaperOffset(unittest.TestCase):
    def check_time(self, moment, base, fraction, deadline, body):
        whole = clock.parse(base + "Z")
        self.assertEqual(clock.format(moment), base + fraction + "Z")
        if fraction:
            self.assertGreater(clock.order_key(moment), clock.order_key(whole))
        else:
            self.assertEqual(clock.order_key(moment), clock.order_key(whole))
        seconds = 0 if fraction else 1
        self.assertEqual(clock.whole_seconds(moment, clock.parse(deadline)), seconds)
        request = dict(id="01a", subject="Paper", body=body, holders=[], ack_by=deadline)
        request["from"] = "builder"
        block = text.render(request, "editor", moment, "/wake", "/root")
        self.assertIn("Acknowledge within: %d seconds" % seconds, block.splitlines())

    def test_two_actions(self):
        local = clock.parse(YEAR_END + TAIL + "Z").astimezone(timezone(EAST))
        rebuilt = local.replace(tzinfo=timezone(EAST))
        self.assertIsNot(local.tzinfo, rebuilt.tzinfo)
        self.check_time(rebuilt, YEAR_END, TAIL, NEXT_YEAR, "")

    def test_sequences(self):
        dates = [
            (YEAR_END, "2033-01-01T05:29:59", NEXT_YEAR),
            ("2032-02-29T23:59:59", "2032-03-01T05:29:59", "2032-03-01T00:00:00Z"),
        ]
        for seed in range(10):
            rng = random.Random(seed)
            for base, east, deadline in dates:
                for fraction in (TAIL, ""):
                    for stamp in (base + fraction + "Z", east + fraction + "+05:30"):
                        moment = clock.parse(stamp)
                        for action in range(50):
                            with self.subTest(seed=seed, stamp=stamp, action=action):
                                if action == 0 or rng.randrange(3) == 0:
                                    offset = rng.choice([EAST, timedelta(minutes=-225)])
                                    moment = moment.astimezone(timezone(offset))
                                else:
                                    moment = moment.replace(tzinfo=timezone(offset))
                                body = "paper " * 512 if action % 2 else ""
                                self.check_time(moment, base, fraction, deadline, body)

    def test_changed_fields(self):
        local = clock.parse(YEAR_END + TAIL + "Z").astimezone(timezone(EAST))
        for fields in (
            dict(day=2, tzinfo=timezone(EAST)),
            dict(fold=1, tzinfo=timezone(EAST)),
            dict(tzinfo=timezone.utc),
            dict(hour=6, tzinfo=timezone(EAST + timedelta(hours=1))),
        ):
            with self.subTest(fields=fields):
                expected = clock.parse(YEAR_END + "Z").astimezone(timezone(EAST))
                self.assertEqual(
                    clock.order_key(local.replace(**fields)),
                    clock.order_key(expected.replace(**fields)),
                )
