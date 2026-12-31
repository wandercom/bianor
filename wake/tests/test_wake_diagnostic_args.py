"""Copying a diagnostic preserves edits to its argument tuple."""

import copy
from pathlib import Path
import random
import subprocess
import sys
from textwrap import dedent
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

    def test_deep_metadata(self):
        # Run at module scope so unittest's stack frames don't consume the
        # recursion budget needed to copy all 496 dictionaries.
        script = dedent("""
            import copy
            import json
            import unittest
            from wake.errors import GitError, shown

            exc = GitError("pull", "x")
            exc.args = ("edited",)
            depth = 496
            exc.details = json.loads('{"a":' * depth + '0' + '}' * depth)
            snapshot = copy.deepcopy(exc)

            check = unittest.TestCase()
            check.assertEqual(snapshot.args, ("edited",))
            check.assertEqual(shown(snapshot), {
                "error": "git", "step": "pull", "message": "edited"})
            check.assertEqual(shown(snapshot), copy.deepcopy(shown(exc)))
            original, copied = exc.details, snapshot.details
            for _ in range(depth):
                check.assertIsNot(copied, original)
                original, copied = original["a"], copied["a"]
            check.assertEqual(copied, 0)

            # A direct argument fits one level deeper than a value in __dict__.
            edited = GitError("pull", "x")
            edited.args = ({"a": exc.details},)
            snapshot = copy.deepcopy(edited)
            check.assertIsNot(snapshot.args[0], edited.args[0])
            check.assertEqual(shown(snapshot), copy.deepcopy(shown(edited)))
        """)
        result = subprocess.run([sys.executable, "-B", "-c", script],
                                cwd=Path(__file__).resolve().parents[2],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])

    def test_deepcopy_preserves_shared_references(self):
        exc = GitError("pull", "x")
        exc.details = {"notes": ["edited"], "source": exc}
        exc.args = ("failure", exc.details["notes"])
        exc.details["saved"] = exc.args
        exc.details["notes"].append(exc.details["saved"])
        snapshot = copy.deepcopy(exc)
        self.assertIs(snapshot.details["source"], snapshot)
        self.assertIs(snapshot.args[1], snapshot.details["notes"])
        self.assertIs(snapshot.args[1][-1], snapshot.details["saved"])
        self.assertIs(snapshot.details["saved"][1], snapshot.args[1])
        # Preserve tuple identity wherever the runtime exposes it through args.
        self.assertEqual(snapshot.args is snapshot.details["saved"],
                         exc.args is exc.details["saved"])
        self.assertIsNot(snapshot.args[1], exc.args[1])
        self.assertEqual(shown(snapshot), shown(exc))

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


class RelatedDiagnosticCopies(unittest.TestCase):
    def test_replacing_arguments_between_copies(self):
        pull = GitError("pull", "git pull: exit status 1")
        push = GitError("push", "git push: exit status 1")
        pull.details = push.details = {}
        memo = {}
        first = copy.deepcopy(pull, memo)

        # A freshly built tuple can reuse the address of the old pull args.
        pull.args = ()
        message = "rejected"
        push.args = (message,)
        second = copy.deepcopy(push, memo)

        self.assertIs(first.details, second.details)
        self.assertIsNot(first.details, pull.details)
        self.assertEqual(first.args, ("git pull: exit status 1",))
        self.assertEqual(second.args, ("rejected",))
        self.assertEqual(shown(second), copy.deepcopy(shown(push), memo))

    def test_metadata_shares_immutable_arguments(self):
        pull = GitError("pull", "failed")
        push = GitError("push", "rejected")
        pull.saved = push.saved = push.args

        first, second = copy.deepcopy((pull, push))

        self.assertIs(first.saved, second.saved)
        self.assertEqual(first.saved, ("rejected",))
        self.assertEqual(second.args is second.saved, push.args is push.saved)
