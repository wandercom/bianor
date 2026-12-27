"""Static closed-shape qualification; no cloud client or deployment."""

from __future__ import annotations

import json
import unittest
from pathlib import Path


class TestStaticReference(unittest.TestCase):
    def test_exact_fixed_sample_and_bounds(self):
        reference = json.loads(
            (Path(__file__).parent / "cloud_pilot_reference.json").read_text()
        )
        expected = {
            "schema": "herald-cloud-job-reference/1",
            "reference_only": True,
            "resource": {
                "project": "<owner-approved-project>",
                "region": "<owner-approved-region>",
                "runtime_identity": "<dedicated-no-data-workload-identity>",
                "job": "bianor-worker-launch-pilot",
            },
            "taskCount": 1,
            "parallelism": 1,
            "maxRetries": 0,
            "timeoutSeconds": 60,
            "container": {
                "image": "us-docker.pkg.dev/cloudrun/container/job@sha256:d07c0448d1580a80a0b01595f94e0d9ffba674c2baef19d34c3c47506e32f6b5",
                "cpu": "1",
                "memory": "512Mi",
                "env": [],
                "args": [],
                "command": [],
                "secrets": [],
            },
            "public_ingress": False,
            "additional_network_configuration": None,
            "purpose": "synthetic-sample-no-data",
        }
        # Canonical JSON equality retains JSON types and disallows additions.
        self.assertEqual(
            json.dumps(reference, sort_keys=True), json.dumps(expected, sort_keys=True)
        )


if __name__ == "__main__":
    unittest.main()
