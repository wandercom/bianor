"""Copying a diagnostic before or after formatting preserves each failure."""

import copy
import random
import unittest

from wake.errors import GitError, StoreError, shown


def git_cases():
    yield GitError("pull", ""), {"error": "git", "step": "pull", "message": ""}
    groups = (("Oar", "Oar-1"), ("Oar", "Oar-10"))
    for group, labels in enumerate(groups):
        for label in labels:
            for step in ("pull", "commit", "push"):
                for footer in ("", "\nProof"):
                    message = label + "\nPlane blade" + footer
                    exc = GitError(step, message)
                    exc.details = {"group": group, "footer": footer}
                    yield exc, {"error": "git", "step": step, "message": message}


class DiagnosticSnapshots(unittest.TestCase):
    def check_diagnostic(self, exc, expected, state):
        self.assertEqual(shown(exc), expected)
        self.assertEqual(str(exc), expected["message"])
        self.assertEqual(exc.args, (expected["message"],))
        self.assertEqual(vars(exc), state)

    def check_copy(self, clone, exc, expected, state):
        record = clone(shown(exc))
        self.assertEqual(record, expected)
        snapshot = clone(exc)
        rendered = shown(snapshot)
        self.assertEqual(rendered, record)
        self.assertIs(type(snapshot), type(exc))
        self.assertIsNot(snapshot, exc)
        self.check_diagnostic(snapshot, expected, state)

        record["message"] = "edited record"
        self.assertEqual(rendered, expected)
        snapshot.args = ("edited copy",)
        edited = dict(expected, message="edited copy")
        if isinstance(snapshot, GitError):
            snapshot.step = "push" if snapshot.step == "pull" else "pull"
            edited["step"] = snapshot.step
        if "details" in state:
            if clone is copy.deepcopy:
                self.assertIsNot(snapshot.details, exc.details)
                snapshot.details["footer"] = "edited footer"
            else:
                self.assertIs(snapshot.details, exc.details)
                snapshot.details = {}
        self.assertEqual(shown(snapshot), edited)
        self.check_diagnostic(exc, expected, state)

    def test_pull_snapshots(self):
        for clone in (copy.copy, copy.deepcopy):
            for message in ("", "Oar\nPlane blade\nProof"):
                with self.subTest(clone=clone.__name__, message=message):
                    exc = GitError("pull", message)
                    expected = {"error": "git", "step": "pull", "message": message}
                    self.check_copy(clone, exc, expected, vars(exc).copy())

    def test_overlapping_groups(self):
        for seed in range(10):
            cases = [(exc, expected, copy.deepcopy(vars(exc)))
                     for exc, expected in git_cases()]
            actions = [(clone, case) for clone in (copy.copy, copy.deepcopy)
                       for case in cases]
            random.Random(seed).shuffle(actions)
            with self.subTest(seed=seed):
                self.assertEqual(len(actions), 50)
                for clone, (exc, expected, state) in actions:
                    self.check_copy(clone, exc, expected, state)
                    message = expected["message"]
                    self.check_copy(clone, StoreError(message),
                                    {"error": "internal", "message": message}, {})
                    for original in cases:
                        self.check_diagnostic(*original)
