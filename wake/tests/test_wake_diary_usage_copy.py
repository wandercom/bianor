"""Diary metadata and the usage message survive either order of copying and formatting."""

import copy
from itertools import product
import random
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
