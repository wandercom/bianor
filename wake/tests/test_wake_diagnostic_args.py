"""Copying a diagnostic preserves edits to its argument tuple."""

import copy
import random
import unittest

from wake.errors import GitError, StoreError, shown


class DiagnosticArgs(unittest.TestCase):
    def check_copy(self, clone, exc, args, expected):
        exc.args = args
        exc.details = {"notes": ["original"]}

        snapshot = clone(exc)
        record = clone(shown(exc))
        self.assertEqual(record, expected)
        self.assertEqual(shown(snapshot), record)
        self.assertEqual(str(snapshot), expected["message"])
        self.assertIs(type(snapshot), type(exc))
        self.assertIsNot(snapshot, exc)
        self.assertEqual(snapshot.args, args)
        self.assertEqual(vars(snapshot), vars(exc))
        if clone is copy.deepcopy:
            self.assertIsNot(snapshot.details, exc.details)
            self.assertIsNot(snapshot.details["notes"], exc.details["notes"])
        else:
            self.assertIs(snapshot.details, exc.details)

        snapshot.args = ("changed copy",)
        self.assertEqual(exc.args, args)
        self.assertEqual(shown(exc), expected)

    def test_arguments_are_separate_from_metadata(self):
        exc = GitError("pull", "original")
        # Command metadata can have its own "args" key in the instance dictionary.
        vars(exc)["args"] = ["--ff-only"]
        for clone in (copy.copy, copy.deepcopy):
            with self.subTest(clone=clone.__name__):
                self.check_copy(clone, exc, ("edited",),
                                {"error": "git", "step": "pull", "message": "edited"})

    def test_previous_dictionary_state(self):
        for message, state in (("saved", {"step": "push"}),
                               ("", {"step": "push", "args": ("saved",)})):
            with self.subTest(state=state):
                exc = GitError("push", message)
                exc.__setstate__(state)
                self.assertEqual(exc.args, ("saved",))
                self.assertEqual(vars(exc), {"step": "push"})

    def test_edited_arguments(self):
        edits = (
            ((), ""),
            (("",), ""),
            (("edited",), "edited"),
            (("left", "right"), "('left', 'right')"),
            (("left", "", "right"), "('left', '', 'right')"),
        )
        for seed in range(10):
            rng = random.Random(seed)
            actions = [(clone, args, message) for clone in (copy.copy, copy.deepcopy)
                       for args, message in edits] * 5
            rng.shuffle(actions)
            git = GitError("pull", "original")
            store = StoreError("original")
            for action, (clone, args, message) in enumerate(actions):
                step = rng.choice(("pull", "commit", "push"))
                git.step = step
                with self.subTest(seed=seed, action=action, clone=clone.__name__, args=args):
                    self.check_copy(clone, store, args,
                                    {"error": "internal", "message": message})
                    self.check_copy(clone, git, args,
                                    {"error": "git", "step": step, "message": message})
