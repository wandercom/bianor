"""`bianor-wake [--root DIR] where`.

Authority: normative, task item 4 and the interface decisions ("`where`": one line
{"ok": true, "bin": BIN, "root": ROOT}, exit 0; same BIN and ROOT as the rendered line for the
same program, root and working directory; no root, or any extra argument or option, is a usage
error: exit 2, one JSON line on stderr, stdout empty; it reads and writes nothing in the root).
Not tested: stderr wording, key order, extra keys.
"""

import json
import os
import shlex
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_wake_replypath_support import Case, CLI, commands, last_line  # noqa: E402


class Where(Case):
    def where(self, *extra, **kw):
        return self.tool("where", *extra, **kw)

    def usage(self, r):
        self.assertEqual((r.code, r.out), (2, b""), r)
        lines = r.err.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1, r)
        self.assertEqual(json.loads(lines[0])["error"], "usage", r)

    def test_shape_and_canonical_values(self):
        """Falsifier: `where` prints anything but one JSON line, exits nonzero, shell-quotes
        the paths, or names a program or root other than the running tool and the root given
        (the root here has a space, so quoting would show)."""
        r = self.where()
        self.assertEqual(r.code, 0, r)
        self.assertEqual(r.out.count(b"\n"), 1, r)
        self.assertTrue(r.out.endswith(b"\n"), r)
        obj = json.loads(r.out)
        self.assertIs(obj["ok"], True)
        self.assertEqual((obj["bin"], obj["root"]), (str(CLI), str(self.root)))

    def test_planted_bin_and_environment_root(self):
        """Falsifier: BIANOR_WAKE_BIN is taken as the program, an environment root beats
        --root, or the environment root is ignored when --root is absent."""
        planted = {"BIANOR_WAKE_BIN": "/planted/bin/bianor-wake",
                   "BIANOR_WAKE_ROOT": str(self.tmp / "planted")}
        obj = self.where(**planted).json()
        self.assertEqual((obj["bin"], obj["root"]), (str(CLI), str(self.root)))
        obj = self.where(root=None, **planted).json()
        self.assertEqual((obj["bin"], obj["root"]), (str(CLI), str(self.tmp / "planted")))

    def test_agrees_with_the_rendered_line(self):
        """Falsifier: `where` and the rendered line compute BIN or ROOT differently, for an
        absolute root and for a relative root with a relatively started program (same cwd)."""
        (self.cwd / "rel dir").mkdir()
        rel_cli = os.path.relpath(str(CLI), str(self.cwd))
        cases = (("absolute", {}, self.root),
                 ("relative", dict(root="rel dir/state", program=rel_cli),
                  self.cwd / "rel dir" / "state"))
        for label, kw, target in cases:
            with self.subTest(case=label):
                self.ok("register", "A", "--wake", "listener", **kw)
                self.send("A", **kw)
                words = shlex.split(commands(last_line(self.wait("A", **kw)))[0])
                obj = self.where(**kw).json()
                self.assertEqual((obj["bin"], obj["root"]), (words[0], words[2]))
                self.assertTrue(os.path.isabs(obj["bin"]) and os.path.isabs(obj["root"]), obj)
                self.assertTrue(os.path.samefile(obj["bin"], CLI))
                self.assertTrue(os.path.samefile(obj["root"], target))

    def test_no_root_is_a_usage_error(self):
        """Falsifier: `where` invents a root (default, cwd) or prints on stdout when none is
        given (--root absent, BIANOR_WAKE_ROOT unset or empty)."""
        self.usage(self.where(root=None))
        self.usage(self.where(root=None, BIANOR_WAKE_ROOT=""))
        self.assertEqual(os.listdir(self.cwd), [])

    def test_extra_arguments_are_usage_errors(self):
        """Falsifier: a positional argument or option after `where` is ignored."""
        for extra in (("extra",), ("--bad",), ("--root", str(self.tmp / "other")), ("x", "y")):
            with self.subTest(extra=extra):
                self.usage(self.where(*extra))
        self.assertFalse((self.tmp / "other").exists())

    def test_missing_root_is_reported_and_not_created(self):
        """Falsifier: `where` creates the root or its parents (or fails) when the root does not
        exist; it only reports."""
        missing = self.tmp / "no" / "such root"
        obj = self.where(root=missing).json()
        self.assertEqual((obj["ok"], obj["root"]), (True, str(missing)))
        self.assertFalse((self.tmp / "no").exists())
        obj = self.where(root=None, BIANOR_WAKE_ROOT=str(missing)).json()
        self.assertEqual(obj["root"], str(missing))
        relative = self.where(root="no such").json()
        self.assertTrue(os.path.isabs(relative["root"]), relative)
        self.assertEqual(os.path.realpath(relative["root"]),
                         os.path.realpath(str(self.cwd / "no such")))
        self.assertEqual(os.listdir(self.cwd), [])
        self.assertFalse(self.root.exists())


if __name__ == "__main__":
    unittest.main()
