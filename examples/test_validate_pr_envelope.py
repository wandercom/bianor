from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from validate_pr_envelope import validate


class TestEnvelope(unittest.TestCase):
    def fixture(self):
        return json.loads(
            (Path(__file__).parent / "validate_pr_envelope.json").read_text()
        )

    def test_normalizes_without_execution(self):
        value = self.fixture()
        original = copy.deepcopy(value)
        result = validate(value)
        self.assertEqual(value, original)
        self.assertEqual(
            result["normalized"]["options"], {"profile": "fixture-standard"}
        )
        self.assertFalse(result["started"])
        self.assertEqual(result["authority"], "none")
        self.assertEqual(result["effects"], 0)

    def test_same_receipt_and_changed_request(self):
        value = self.fixture()
        receipt = validate(value)["receipt"]
        value["prior_receipt"] = receipt
        value["envelope"]["options"]["ignored"] = "another-fixture"
        self.assertEqual(validate(value)["receipt"], receipt)
        self.assertEqual(validate(value)["status"], "same-receipt-preview")
        value["envelope"]["options"]["profile"] = "fixture-fast"
        with self.assertRaises(ValueError):
            validate(value)

    def test_stale_and_invalid_required(self):
        for key, altered in (
            ("repo", "fixture-other"),
            ("pr", True),
            ("head", "b" * 40),
            ("kind", "other"),
            ("request_id", ""),
        ):
            value = self.fixture()
            value["envelope"][key] = altered
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate(value)
        value = self.fixture()
        value["prior_receipt"] = validate(value)["receipt"]
        value["rules"]["current_head"] = "b" * 40
        with self.assertRaises(ValueError):
            validate(value)

    def test_unknown_options_dropped_and_invalid_profile_refused(self):
        value = self.fixture()
        value["envelope"]["options"]["command"] = "fixture-not-executed"
        result = validate(value)
        self.assertNotIn("command", result["normalized"]["options"])
        value["envelope"]["options"]["profile"] = "unknown"
        with self.assertRaises(ValueError):
            validate(value)


if __name__ == "__main__":
    unittest.main()
