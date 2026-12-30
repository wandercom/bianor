"""Regression tests for the standalone catalog countdown checks."""
import json
import runpy
import subprocess
import unittest
from unittest.mock import ANY, call, patch

from checks import catalog_windows
from checks.catalog_windows import SECOND
from wake.text import HEADER


class CatalogWindowGuards(unittest.TestCase):
    def setUp(self):
        self.checks = catalog_windows.CatalogWindows()

    def check_responses(self, countdown=0, exit_code=0, second_state="delivered"):
        deadline = "2032-01-01T00:00:02Z"
        request = {
            "state": "delivered", "to": "lens", "ack_by": deadline,
            "subject": "Catalog", "body": "Check the blue vase.",
        }
        statuses = iter([request, dict(request, state=second_state)])
        outputs = {
            "register": "{}",
            "send": json.dumps({"request": "r1", "ack_by": deadline}),
            "wait": "\n".join([
                HEADER, "Request: r1", "From: studio", "Subject: Catalog",
                f"Acknowledge within: {countdown} seconds", "", "Check the blue vase.",
            ]),
            "log": json.dumps({"events": [{"kind": "sent"}, {"kind": "delivered"}]}),
        }

        def run(args, **kwargs):
            command = args[4]
            if command == "status":
                stdout = json.dumps({"request": next(statuses)})
            else:
                stdout = outputs[command]
            code = exit_code if command == "wait" else 0
            return subprocess.CompletedProcess(args, code, stdout, "")

        with patch.object(catalog_windows.subprocess, "run", side_effect=run):
            self.checks.check_window("store", SECOND + 1)

    def test_accepts_valid_responses(self):
        self.check_responses()

    def test_rejects_rounded_up_countdown(self):
        with self.assertRaises(AssertionError):
            self.check_responses(countdown=1)

    def test_rejects_failed_command_with_valid_output(self):
        with self.assertRaises(AssertionError):
            self.check_responses(exit_code=1)

    def test_rejects_changed_second_status(self):
        with self.assertRaises(AssertionError):
            self.check_responses(second_state="sent")

    def test_whole_second_ticks(self):
        with patch.object(self.checks, "check_window") as check:
            self.checks.test_boundaries()
        self.assertEqual(check.call_args_list, [
            call(ANY, 0), call(ANY, SECOND - 1), call(ANY, SECOND),
            call(ANY, SECOND + 1), call(ANY, 2 * SECOND - 1),
        ])

    def test_fractional_ticks(self):
        start = 1_234_565
        boundary = start + SECOND
        with patch.object(self.checks, "check_window") as check:
            self.checks.test_fractional_deadline()
        self.assertEqual(check.call_args_list, [
            call(ANY, boundary - 1, start),
            call(ANY, boundary, start),
            call(ANY, boundary + 1, start),
        ])

    def test_script_starts_runner(self):
        with patch("unittest.main") as main:
            runpy.run_path(catalog_windows.__file__, run_name="__main__")
        main.assert_called_once_with()
