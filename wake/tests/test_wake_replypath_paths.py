"""Which root and which tool a rendered line names.

Authority: normative, task item 3 (relative root or root from the environment is made
absolute once, at start) and the interface decisions (BIANOR_WAKE_BIN is never an input;
non-canonical paths are compared by what they name, never by text).
"""

import os
import shlex
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_wake_replypath_support import (  # noqa: E402
    Case, CLI, block, commands, last_line, last_line_for, system_python_problem)

PLANTED_BIN = "/planted/bin/bianor-wake"


class Paths(Case):
    def setUp(self):
        problem = system_python_problem()
        if problem:
            self.skipTest(problem)
        super().setUp()

    def test_relative_root_and_relative_program(self):
        """Falsifier: a relative --root, a relative BIANOR_WAKE_ROOT or a relatively started
        program is rendered as given (or against the wrong directory), so the line, run from
        another directory, acts on a different root or cannot find the tool."""
        (self.cwd / "rel dir").mkdir()
        rel_cli = os.path.relpath(str(CLI), str(self.cwd))
        cases = [
            ("--root, absolute program", "rel dir/one", dict(), {}),
            ("environment root, absolute program", "rel dir/two", dict(root=None),
             {"BIANOR_WAKE_ROOT": "rel dir/two"}),
            ("--root, relative program", "rel dir/three", dict(program=rel_cli), {}),
        ]
        for label, rel, kw, env in cases:
            with self.subTest(case=label):
                if "root" not in kw:
                    kw["root"] = rel
                self.check_relative(self.cwd / rel, kw, env)

    def check_relative(self, target, kw, env):
        self.ok("register", "A", "--wake", "listener", **kw, **env)
        rid = self.send("A", **kw, **env)
        text = self.wait("A", **kw, **env)
        # Everything but the last line is as before, byte for byte.
        self.assertEqual(text.split("\n")[:-2], block(rid, "A", target).split("\n")[:-2])
        ack, decline, done = commands(last_line(text))
        for command, verb in ((ack, "ack"), (decline, "decline"), (done, "done")):
            words = shlex.split(command)
            self.assertEqual(words[1], "--root", command)
            self.assertEqual(words[3:6], [verb, rid, "--bot"], command)
            self.assertTrue(os.path.isabs(words[0]) and os.path.isabs(words[2]), command)
            self.assertTrue(os.path.samefile(words[0], CLI), command)
            self.assertTrue(os.path.samefile(words[2], target), command)
        r = self.sh(ack)
        self.assertEqual(r.code, 0, r)
        self.assertEqual(r.json()["state"], "acknowledged")
        # The root named by the original relative arguments, from the original directory.
        self.assertEqual(self.ok("status", rid, **kw, **env)["request"]["state"], "acknowledged")
        self.assertEqual(os.listdir(self.elsewhere), [])

    def test_planted_bin_and_root_are_not_rendered(self):
        """Falsifier: BIANOR_WAKE_BIN from the tool's own environment is rendered in place of the
        running program, or a BIANOR_WAKE_ROOT in the environment overrides an explicit --root."""
        planted_root = str(self.tmp / "planted root")
        self.ok("register", "A", "--wake", "listener")
        rid = self.send("A")
        text = self.wait("A", BIANOR_WAKE_BIN=PLANTED_BIN, BIANOR_WAKE_ROOT=planted_root)
        self.assertEqual(text, block(rid, "A", self.root))
        self.assertNotIn(PLANTED_BIN, text)
        self.assertNotIn("planted root", text)
        self.assertFalse((self.tmp / "planted root").exists())

    def test_environment_root_with_planted_bin(self):
        """Falsifier: with no --root the environment root is not used (usage error or default
        root), or BIANOR_WAKE_BIN leaks into the line."""
        env = {"BIANOR_WAKE_ROOT": str(self.root), "BIANOR_WAKE_BIN": PLANTED_BIN}
        self.ok("register", "A", "--wake", "listener", root=None, **env)
        rid = self.send("A", root=None, **env)
        text = self.wait("A", root=None, **env)
        self.assertEqual(text, block(rid, "A", self.root))
        self.assertEqual(self.sh(commands(last_line(text))[0]).json()["state"], "acknowledged")
        self.assertEqual(self.ok("status", rid)["request"]["state"], "acknowledged")


if __name__ == "__main__":
    unittest.main()
