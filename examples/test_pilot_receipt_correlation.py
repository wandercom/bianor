from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from pilot_receipt_correlation import correlate
from validate_pr_envelope import validate


class TestPilotCorrelation(unittest.TestCase):
    def fixture(self):
        envelope = json.loads(
            (Path(__file__).parent / "validate_pr_envelope.json").read_text()
        )
        receipt = validate(envelope)["receipt"]
        return {
            "fixture_only": True,
            "event_id": "fixture-event-1",
            "envelope": envelope,
            "provider_observation": {
                "kind": "caller-supplied-pilot-observation",
                "project": "wander-factory",
                "region": "us-central1",
                "job": "bianor-worker-launch-pilot",
                "execution": "bianor-worker-launch-pilot-fixture",
                "event_id": "fixture-event-1",
                "request_id": receipt["request_id"],
                "request_digest": receipt["request_digest"],
                "started_at": "2026-01-01T00:00:00Z",
                "finished_at": "2026-01-01T00:00:01Z",
                "terminal": "succeeded",
            },
        }

    def test_matching_declared_receipt_not_live_validation(self):
        value = self.fixture()
        original = copy.deepcopy(value)
        result = correlate(value)
        self.assertEqual(value, original)
        self.assertEqual(result["provider_observation"], value["provider_observation"])
        self.assertFalse(result["provider_verified"])
        self.assertFalse(result["actual_validation_started"])
        self.assertIsNone(result["validation_result"])
        self.assertEqual(result["effects"], 0)
        value["provider_observation"]["terminal"] = "failed"
        self.assertNotEqual(
            correlate(value)["observation_digest"], result["observation_digest"]
        )

    def test_scope_identity_and_ambiguous_observation(self):
        for field, changed in (
            ("kind", "mock"),
            ("project", "fixture-other"),
            ("region", "fixture-other"),
            ("job", "fixture-other"),
            ("execution", "fixture-other"),
            ("event_id", "fixture-other"),
            ("request_id", "fixture-other"),
            ("request_digest", "b" * 64),
            ("started_at", None),
            ("terminal", "unknown"),
            ("finished_at", "2025-12-31T23:59:59Z"),
        ):
            value = self.fixture()
            value["provider_observation"][field] = changed
            with self.subTest(field=field), self.assertRaises(ValueError):
                correlate(value)
        value = self.fixture()
        value["provider_observation"]["extra"] = "fixture-extra"
        with self.assertRaises(ValueError):
            correlate(value)

    def test_stale_head_refused(self):
        value = self.fixture()
        value["envelope"]["rules"]["current_head"] = "b" * 40
        with self.assertRaises(ValueError):
            correlate(value)


if __name__ == "__main__":
    unittest.main()
