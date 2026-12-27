from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from validate_pr_mock_ledger import MockValidatePr, initialize, observe


class TestLedger(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "fixture.sqlite"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(lambda: self.db.close())
        initialize(self.db)
        self.value = json.loads(
            (Path(__file__).parent / "validate_pr_envelope.json").read_text()
        )

    def test_durable_replay_across_connections(self):
        handler = MockValidatePr("completed")
        initial = observe(self.db, "fixture-event-1", self.value, handler)
        self.assertEqual(initial["mock_phase"], "completed")
        self.assertFalse(initial["actual_started"])
        self.assertEqual(handler.calls, 1)
        with sqlite3.connect(self.path) as reopened:
            new = MockValidatePr("failed")
            for event in ("fixture-event-1", "fixture-event-2"):
                replay = observe(reopened, event, self.value, new)
                self.assertTrue(replay["replay"])
                self.assertEqual(replay["mock_phase"], "completed")
            self.assertEqual(new.calls, 0)

    def test_concurrent_event_retry_one_mock(self):
        def attempt(event):
            mock = MockValidatePr("completed")
            with sqlite3.connect(self.path) as db:
                result = observe(db, event, self.value, mock)
            return result, mock.calls

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["fixture-event-a", "fixture-event-b"]))
        self.assertEqual(sum(calls for _, calls in results), 1)
        self.assertEqual(sum(result["replay"] for result, _ in results), 1)
        self.assertEqual(
            observe(self.db, "fixture-event-z", self.value, MockValidatePr("failed"))[
                "mock_phase"
            ],
            "completed",
        )

    def test_conflict_and_stale_refusal(self):
        mock = MockValidatePr("completed")
        observe(self.db, "fixture-event-1", self.value, mock)
        self.value["envelope"]["options"]["profile"] = "fixture-fast"
        with self.assertRaises(ValueError):
            observe(self.db, "fixture-event-2", self.value, mock)
        self.value["envelope"]["request_id"] = "fixture-other-request"
        with self.assertRaises(ValueError):
            observe(self.db, "fixture-event-1", self.value, mock)
        self.value["rules"]["current_head"] = "b" * 40
        with self.assertRaises(ValueError):
            observe(self.db, "fixture-event-3", self.value, mock)
        self.assertEqual(mock.calls, 1)

    def test_failed_and_unknown_never_redispatched(self):
        for outcome in ("failed", "unknown"):
            self.value["envelope"]["request_id"] = "fixture-request-" + outcome
            mock = MockValidatePr(outcome)
            first = observe(self.db, "fixture-event-" + outcome, self.value, mock)
            self.assertEqual(first["mock_phase"], outcome)
            replay = observe(self.db, "fixture-retry-" + outcome, self.value, mock)
            self.assertEqual(replay["mock_phase"], outcome)
            self.assertEqual(mock.calls, 1)

    def test_interrupted_reservation_not_started_again(self):
        from validate_pr_envelope import validate

        normalized = validate(self.value)["receipt"]
        for phase in ("accepted", "started"):
            with self.db:
                self.db.execute("DELETE FROM fixture_events")
                self.db.execute("DELETE FROM fixture_requests")
                self.db.execute(
                    "INSERT INTO fixture_requests VALUES(?,?,?)",
                    (normalized["request_id"], normalized["request_digest"], phase),
                )
                self.db.execute(
                    "INSERT INTO fixture_events VALUES(?,?)",
                    ("fixture-event-1", normalized["request_id"]),
                )
            mock = MockValidatePr("completed")
            result = observe(self.db, "fixture-event-1", self.value, mock)
            self.assertEqual(result["mock_phase"], phase)
            self.assertTrue(result["replay"])
            self.assertEqual(mock.calls, 0)


if __name__ == "__main__":
    unittest.main()
