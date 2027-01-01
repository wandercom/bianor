"""Diary metadata and the usage message survive either order of copying and formatting."""

import copy
from itertools import product
from pathlib import Path
import random
import subprocess
import sys
from textwrap import dedent
import unittest

from wake import clock, lifecycle
from wake.errors import UsageError, shown


class DiaryUsageCopy(unittest.TestCase):
    def deadline_error(self):
        req, _ = lifecycle.new_request(
            "r-0000000001", "a" * 64, "ask", ["first", "next"], "limit", "Check the limit", 1, None,
            clock.parse("9999-12-31T23:59:57Z"))
        with self.assertRaises(UsageError) as caught:
            lifecycle.apply_due(req, clock.parse("9999-12-31T23:59:59Z"))
        return caught.exception

    def check_copy(self, clone, exc, args, metadata):
        expected = {"error": "usage", "message": str(Exception(*args))}
        snapshot = clone(exc)
        record = clone(shown(exc))
        self.assertEqual(record, expected)
        self.assertEqual(shown(snapshot), record)
        self.assertIs(type(snapshot), UsageError)
        self.assertIsNot(snapshot, exc)
        self.assertEqual(str(snapshot), expected["message"])
        self.assertEqual(snapshot.args, args)
        self.assertIsNot(vars(snapshot), vars(exc))
        self.assertEqual(vars(snapshot), metadata)
        for name in metadata:
            if clone is copy.deepcopy:
                self.assertIsNot(vars(snapshot)[name], vars(exc)[name])
            else:
                self.assertIs(vars(snapshot)[name], vars(exc)[name])

        snapshot.args = ("edited copy",)
        self.assertEqual(shown(snapshot), {"error": "usage", "message": "edited copy"})
        self.assertEqual(vars(snapshot), metadata)
        self.assertEqual(exc.args, args)
        self.assertEqual(vars(exc), metadata)
        self.assertEqual(shown(exc), expected)

    def test_deepcopy_preserves_argument_cycle(self):
        for exc in (UsageError("limit"), self.deadline_error()):
            with self.subTest(message=str(exc)):
                vars(exc)["args"] = [""]
                exc.notes = ["edited"]
                exc.args += (exc.notes,)
                exc.notes.append(exc.args)

                record = copy.deepcopy(shown(exc))
                snapshot = copy.deepcopy(exc)
                self.assertEqual(shown(snapshot), record)
                self.assertIs(snapshot.args[1], snapshot.notes)
                self.assertIs(snapshot.notes[-1], snapshot.args)
                self.assertIsNot(snapshot.notes, exc.notes)
                self.assertEqual(vars(snapshot)["args"], [""])
                self.assertIsNot(vars(snapshot)["args"], vars(exc)["args"])

    def test_deepcopy_nested_argument(self):
        # Match the module-level recursion budget in test_wake_diagnostic_args.
        script = dedent("""
            import copy
            import unittest
            from wake.errors import UsageError, shown

            detail = "limit"
            for _ in range(497):
                detail = {"note": detail}
            exc = UsageError(detail)
            vars(exc)["args"] = [""]
            snapshot = copy.deepcopy(exc)

            check = unittest.TestCase()
            check.assertIsNot(snapshot.args[0], detail)
            check.assertEqual(shown(snapshot), copy.deepcopy(shown(exc)))
        """)
        result = subprocess.run([sys.executable, "-B", "-c", script],
                                cwd=Path(__file__).resolve().parents[2],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])

    def test_diary_snapshots(self):
        methods = (copy.copy, copy.deepcopy)
        orders = (("args",), ("notes",), ("args", "notes"), ("notes", "args"))
        for seed in (0, 1, 2, 3, 4, 5, 6, 7, 8, 11):
            rng = random.Random(seed)
            cases = list(product(methods, ("limit", "deadline", "edited"),
                                 orders, ("", "x" * 140)))
            cases.extend((clone, "limit", (), "") for clone in methods)
            rng.shuffle(cases)
            self.assertEqual(len(cases), 50)
            for action, (clone, source, names, description) in enumerate(cases):
                with self.subTest(seed=seed, action=action, clone=clone.__name__,
                                  source=source, names=names, length=len(description)):
                    if source == "deadline":
                        exc = self.deadline_error()
                        args = ("acknowledgement deadline exceeds the supported date range",)
                    else:
                        exc = UsageError("limit")
                        args = ("limit",)
                    for name in names:
                        vars(exc)[name] = [description if name == "args" or len(names) == 1
                                           else "separate note"]
                    if source == "edited":
                        args = rng.choice(((), ("",), ("edited",), ("left", "right")))
                        exc.args = args
                    self.check_copy(clone, exc, args, copy.deepcopy(vars(exc)))
