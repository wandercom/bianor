"""A woken session runs the line it was given: `sh -c`, from elsewhere, system PATH only.

Authority: normative, task `wake-command-path.md` item 1 and Acceptance, plus the interface
decisions ("Each of the three commands between the backquotes, run unchanged with `sh -c` ...
acts on that root"). The commands are cut out of the rendered last line between the pinned
markers; the test rebuilds nothing it runs. The effect is judged by separate ordinary
`status` / `log` calls on the root.

Clock: every run, the tool's and the `sh -c` ones, gets the same frozen BIANOR_WAKE_NOW, so
the exact block bytes are known and no request is overdue by real time (see Case.sh).
"""

import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_wake_replypath_support import Case, CLI, REPO, system_python_problem  # noqa: E402

HOSTILE = [
    "it's",                            # single quote
    'say "hi"',                        # double quote
    "cash $HOME here",                 # $HOME must stay literal, not become the session's HOME
    "semi;touch pwned-semi;x",         # a second command if unquoted
    "bq`touch pwned-bq`x",             # command substitution if unquoted or double quoted
    "sub$(touch pwned-sub)x",
    "glob*?[a]",
    "back\\slash",
]


class ShellCase(Case):
    def setUp(self):
        problem = system_python_problem()
        if problem:
            self.skipTest(problem)
        super().setUp()


class RunUnchanged(ShellCase):
    def test_listener_block_with_spaced_root(self):
        """Falsifier: the printed commands name a bare `bianor-wake`, a relative path, or an
        unquoted root with a space, so `sh -c` from elsewhere with only system folders on PATH
        does not find the tool or acts on another root (ack/done/decline not applied)."""
        self.scenario_wait(self.root)

    def test_wake_command_stdin_with_spaced_root(self):
        """Falsifier: the block a wake command receives on stdin ends with the old bare line
        (only `wait` fixed), or any of the three commands fails as given."""
        self.scenario_command(self.root)


class Quoting(ShellCase):
    def test_hostile_root_names_listener(self):
        """Falsifier: wrong quoting of ROOT (double quotes, backslash escapes, none) runs a
        planted `touch`, expands $HOME or a glob, or lands in another directory: the state must
        change in that exact directory and nothing may appear in the run's cwd or $HOME."""
        for name in HOSTILE:
            with self.subTest(root=name):
                self.scenario_wait(self.roots / name)

    def test_hostile_root_names_wake_command(self):
        """Falsifier: as above, for the block handed to a wake command on stdin."""
        for name in HOSTILE:
            with self.subTest(root=name):
                self.scenario_command(self.roots / name)


class ToolCopy(ShellCase):
    def copy_of_tool(self):
        folder = self.tmp / "my tool"
        shutil.copytree(REPO / "bin", folder / "bin")
        shutil.copytree(REPO / "wake", folder / "wake",
                        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
        program = folder / "bin" / CLI.name
        self.assertTrue(os.access(program, os.X_OK), "copy lost the executable bit")
        return program

    def test_tool_under_folder_with_space_listener(self):
        """Falsifier: BIN is not quoted (or is taken from the repository, not from the copy
        that is running): the line breaks at the space in `my tool` or runs the wrong copy."""
        self.scenario_wait(self.root, program=self.copy_of_tool())

    def test_tool_under_folder_with_space_wake_command(self):
        """Falsifier: as above, for the block on a wake command's stdin."""
        self.scenario_command(self.root, program=self.copy_of_tool())


if __name__ == "__main__":
    unittest.main()
