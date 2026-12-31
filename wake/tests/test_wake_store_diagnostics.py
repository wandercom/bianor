"""Offline storage diagnostics preserve each message independently."""

import random
import unittest

from wake.errors import GitError, MailError, StoreError, UsageError, shown


class StoreDiagnostics(unittest.TestCase):
    def test_overlapping_groups(self):
        for seed in range(10):
            rng = random.Random(seed)
            groups = (("fold.json", "trim.json"), ("trim.json", "fold-1.json"))
            cases = []
            for group, names in enumerate(groups):
                for name in names:
                    for separator in (" ", "\n  "):
                        message = f"cannot read {name}:{separator}torn edge"
                        cases.append((group, StoreError(message), message))

            for index in (None, rng.randrange(len(cases))):
                if index is not None:
                    group, exc, message = cases[index]
                    edited = message.replace("torn edge", "torn seam")
                    exc.args = (edited,)
                    cases[index] = (group, exc, edited)
                for _ in range(2):
                    rng.shuffle(cases)
                    for group, exc, message in cases:
                        with self.subTest(seed=seed, group=group, message=message):
                            self.assertEqual(
                                shown(exc), {"error": "internal", "message": message}
                            )
                            self.assertEqual(
                                shown(ValueError(message)),
                                {"error": "internal", "message": "ValueError: " + message},
                            )

    def test_literal_prefix_and_whitespace(self):
        message = "StoreError: cannot read café.json:\r\n\tbad field  "
        self.assertEqual(shown(StoreError(message)), {
            "error": "internal", "message": message,
        })

    def test_other_categories(self):
        self.assertEqual(shown(UsageError("x")), {"error": "usage", "message": "x"})
        self.assertEqual(shown(MailError("x")), {"error": "mail", "message": "x"})
        self.assertEqual(shown(GitError("pull", "x")), {
            "error": "git", "step": "pull", "message": "x",
        })
