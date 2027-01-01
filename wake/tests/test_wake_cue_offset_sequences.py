"""Fixed-offset conversions must preserve each cue's UTC instant."""
import random
import unittest
from datetime import timedelta, timezone

from wake import clock


WEST = timezone(timedelta(hours=-5))
EAST = timezone(timedelta(hours=5, minutes=30))
LABELS = {
    "new_year": "2044-01-01T00:00:00",
    "leap_day": "2044-02-29T23:59:59",
}
FRACTIONS = {"early": "000001", "later": "0000011", "next": "000002"}


class CueOffsetSequences(unittest.TestCase):
    def check_pair(self, earlier, later):
        self.assertLess(clock.order_key(earlier), clock.order_key(later))
        self.assertEqual(clock.whole_seconds(earlier, later), 0)
        self.assertEqual(clock.whole_seconds(later, earlier), -1)

    def test_only_later_moves_west(self):
        earlier = clock.parse("2044-01-01T00:00:00.000001Z")
        later = clock.parse("2044-01-01T00:00:00.0000011Z").astimezone(WEST)
        self.assertEqual(clock.format(earlier), "2044-01-01T00:00:00.000001Z")
        self.assertEqual(clock.format(later), "2044-01-01T00:00:00.0000011Z")
        self.check_pair(earlier, later)

    def test_offset_sequences(self):
        labels = {(group, cue): stamp + "." + fraction + "Z"
                  for group, stamp in LABELS.items()
                  for cue, fraction in FRACTIONS.items()}
        for seed in range(10):
            cues = {key: clock.parse(label) for key, label in labels.items()}
            zones = dict.fromkeys(cues, timezone.utc)
            actions = [(key, zone) for key in cues for zone in (WEST, EAST)]
            random.Random(seed).shuffle(actions)
            for key, offset in actions:
                for zone in (offset, timezone.utc):
                    with self.subTest(seed=seed, key=key, zone=zone):
                        cues[key] = cues[key].astimezone(zone)
                        zones[key] = zone
                        for other, moment in cues.items():
                            self.assertEqual(moment.tzinfo, zones[other])
                            self.assertEqual(clock.format(moment), labels[other])
                        for group in LABELS:
                            early, later, following = (cues[group, cue] for cue in FRACTIONS)
                            self.check_pair(early, later)
                            self.check_pair(later, following)
