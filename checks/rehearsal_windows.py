"""Offline rehearsal. Run with python3 -m checks.rehearsal_windows."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import random
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wake import audit, commands
from wake.store import Store

NOON = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)


def stamp(microseconds):
    moment = NOON + timedelta(microseconds=microseconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + (
        (".%06d" % moment.microsecond).rstrip("0") if moment.microsecond else "") + "Z"


class RehearsalWindows(unittest.TestCase):
    def reset_roots(self, home):
        self.roots = {place: Path(home) / place for place in ("east", "west")}
        for root in self.roots.values():
            commands.register(Store(root), "listener", "manual", [])
        self.schedule = {}
        self.history = []

    def announce(self, place, tick, subject, concurrent=False, retry=None):
        gate = Barrier(2, timeout=5) if concurrent else None

        def send():
            store = Store(self.roots[place])
            if gate:
                gate.wait()
            return commands.send(store, "stage", ["listener"], subject, "cue", 60, "desk")

        with patch("wake.clock.now", return_value=NOON + timedelta(microseconds=tick)):
            if concurrent:
                with ThreadPoolExecutor(2) as pool:
                    futures = [pool.submit(send) for _ in range(2)]
                    results = [future.result() for future in futures]
                self.assertCountEqual([r["duplicate"] for r in results], [True, False])
                self.assertEqual(results[0]["request"], results[1]["request"])
                result = results[0]
            else:
                result = send()
                self.assertEqual(result["duplicate"], retry is not None)
        mid = place + "/" + result["request"]
        if retry:
            self.assertEqual(mid, retry)
            return
        self.assertNotIn(mid, self.schedule)
        self.schedule[mid] = (subject, stamp(tick), "sent", stamp(tick + 60000000))
        self.history.append((tick, mid, "sent", "listener@" + place))

    def check_record(self):
        record = audit.Record(self.roots)
        self.assertEqual({
            mid: tuple(message["req"][key] for key in ("subject", "created", "state", "ack_by"))
            for mid, message in record.messages.items()
        }, self.schedule)
        self.assertEqual([(e["at"], e["message"], e["kind"], e["bot"]) for e in record.events],
                         [(stamp(t), mid, kind, bot) for t, mid, kind, bot in self.history])
        return record

    def check_windows(self, record, boundary, tenths):
        # Integer tenths of a microsecond, independent of the RFC 3339 parser.
        edges = [("2030-01-01T11:59:59Z", -10000000), (boundary, tenths),
                 ("2030-01-01T12:00:01Z", 10000000)]
        for (start, low), (end, high) in zip(edges, edges[1:]):
            expected = [(mid, kind) for t, mid, kind, _ in self.history if low <= t * 10 < high]
            events = record.between(audit._moment(start), audit._moment(end))
            self.assertEqual([(e["message"], e["kind"]) for e in events], expected, (start, end))

    def test_adjacent_windows(self):
        with tempfile.TemporaryDirectory() as home:
            self.reset_roots(home)
            self.announce("east", 0, "opening")
            record = self.check_record()
            self.check_windows(record, "2030-01-01T12:00:00.000001Z", 10)
            self.check_windows(record, "2030-01-01T12:00:00.0000001Z", 1)

    def test_since_matches_feed(self):
        with tempfile.TemporaryDirectory() as home:
            self.reset_roots(home)
            self.announce("east", 0, "opening", concurrent=True)
            self.announce("east", 1, "opening", retry=self.history[0][1])
            record = self.check_record()
            for fraction, expected in (("0000000", 1), ("0000001", 0),
                                       ("0000001" + "0" * 5000, 0), ("000001", 0)):
                with self.subTest(digits=len(fraction), prefix=fraction[:7]):
                    since = audit._moment("2030-01-01t13:00:00." + fraction + "+01:00")
                    feed = record.between(since, NOON + timedelta(seconds=1))
                    rows = record.rows(NOON, since)
                    bots = record.bots(NOON, since)
                    self.assertEqual((len(feed), len(rows), sum(b["sent"] for b in bots),
                                      sum(b["asked"] for b in bots)), (expected,) * 4)

    def test_feed_shorter_than_a_microsecond(self):
        with tempfile.TemporaryDirectory() as home:
            self.reset_roots(home)
            self.announce("west", 0, "opening")
            self.announce("east", 1, "next")
            settings = dict(roots=self.roots, admins=["reader"], runs_as=None)
            out, err = io.StringIO(), io.StringIO()
            with patch.object(audit, "settings", return_value=settings), \
                    patch.object(audit, "account", return_value="reader"):
                code = audit.main(["--settings", "fixture", "feed", stamp(0),
                                   "2030-01-01T13:00:00.0000000100+01:00"], out, err)
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual([json.loads(line)["message"] for line in out.getvalue().splitlines()],
                             [self.history[0][1]])

    def test_seeded_rehearsals(self):
        for seed in range(10):
            rng = random.Random(seed)
            with tempfile.TemporaryDirectory() as home:
                self.reset_roots(home)
                for tick in range(50):
                    place = rng.choice(list(self.roots))
                    active = [mid for mid, row in self.schedule.items()
                              if mid.startswith(place + "/") and row[2] == "sent"]
                    action = rng.choices(["send", "correct", "cancel", "retry", "interrupt", "race"],
                                         [4, 2, 2, 3, 1, 2])[0]
                    if not active and action in ("correct", "cancel", "retry"):
                        action = "send"
                    with self.subTest(seed=seed, tick=tick, place=place, action=action):
                        self.act(rng, place, tick, action, active)
                        record = self.check_record()
                        self.check_windows(record, "2030-01-01T12:00:00.%06dZ" % tick, tick * 10)
                        self.check_windows(record, "2030-01-01T12:00:00.%06d1Z" % tick, tick * 10 + 1)

    def act(self, rng, place, tick, action, active):
        store = Store(self.roots[place])
        if action == "interrupt":
            with self.assertRaises(InterruptedError):
                with store.transaction() as data:
                    data["requests"].clear()
                    data["events"].clear()
                    raise InterruptedError()
        elif action in ("send", "race"):
            self.announce(place, tick, "cue %d" % tick, concurrent=action == "race")
        else:
            mid = rng.choice(active)
            subject, created, _, _ = self.schedule[mid]
            if action == "retry":
                self.announce(place, tick, subject, retry=mid)
                return
            # A cancellation closes the only listener's turn. A correction replaces it.
            with patch("wake.clock.now", return_value=NOON + timedelta(microseconds=tick)):
                result = commands.decline(store, mid.split("/")[1], "listener", action)
            self.assertTrue(result["ok"])
            self.schedule[mid] = (subject, created, "unclaimed", None)
            self.history.extend([(tick, mid, "declined", "listener@" + place),
                                 (tick, mid, "unclaimed", None)])
            if action == "correct":
                self.announce(place, tick, subject + " revised")


if __name__ == "__main__":
    unittest.main()
