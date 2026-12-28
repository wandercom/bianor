"""The environment of a wake command, and blocks for a handed-on request.

Authority: normative, task item 2 and the interface decisions ("Environment of a wake
command": BIANOR_WAKE_BIN = BIN and BIANOR_WAKE_ROOT = ROOT, plain, beside
BIANOR_WAKE_REQUEST, under tick and serve; whatever the tool's own environment held under
those names is replaced; the new addressee is named in a handed-on request's line).

Clock: the tests that only observe use the frozen clock; the ones in which a child acts
(the child acknowledges by itself) and `serve` use the real clock with the default 300 s limit, because
a child's environment need not carry the frozen clock and a request frozen in the past
would be overdue by real time.
"""

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_wake_replypath_support import (  # noqa: E402
    BODY, CLI, Case, FIRST, block, last_line_for, system_python_problem)

PLANTED_BIN = "/planted/bin/bianor-wake"


class Environment(Case):
    def test_tick_sets_bin_root_request_and_replaces_planted(self):
        """Falsifier: the wake command gets no BIANOR_WAKE_BIN, a relative/quoted/other path, the
        tool's own planted BIANOR_WAKE_BIN or BIANOR_WAKE_ROOT instead of the real ones, or the
        root with shell quoting."""
        root = self.roots / "it's a root"
        planted_root = str(self.tmp / "planted root")
        self.register_recorder("A", root=root)
        rid = self.send("A", root=root)
        self.ok("tick", root=root, BIANOR_WAKE_BIN=PLANTED_BIN, BIANOR_WAKE_ROOT=planted_root)
        got = self.recorded(rid)
        self.assertEqual(got["env"], {"BIANOR_WAKE_BIN": str(CLI), "BIANOR_WAKE_ROOT": str(root),
                                      "BIANOR_WAKE_REQUEST": rid})
        self.assertEqual(got["stdin"], block(rid, "A", root))
        self.assertFalse((self.tmp / "planted root").exists())

    def test_tick_with_root_from_environment(self):
        """Falsifier: with BIANOR_WAKE_ROOT as the only root input, the child's
        BIANOR_WAKE_ROOT or BIN is missing or the planted BIANOR_WAKE_BIN survives."""
        env = {"BIANOR_WAKE_ROOT": str(self.root), "BIANOR_WAKE_BIN": PLANTED_BIN}
        self.register_recorder("A", root=None, **env)
        rid = self.send("A", root=None, **env)
        self.ok("tick", root=None, **env)
        self.assertEqual(self.recorded(rid)["env"], {
            "BIANOR_WAKE_BIN": str(CLI), "BIANOR_WAKE_ROOT": str(self.root),
            "BIANOR_WAKE_REQUEST": rid})

    def test_serve_sets_the_same_environment_and_line(self):
        """Falsifier: `serve` renders the old bare line or leaves the child's BIN/ROOT unset
        or planted (only `tick` fixed)."""
        planted_root = str(self.tmp / "planted root")
        self.register_recorder("A", BIANOR_WAKE_NOW=None)
        rid = self.send("A", BIANOR_WAKE_NOW=None)
        # Real clock with the default 300 s limit: nothing here waits for time to pass.
        server = self.spawn(self.argv("serve", "--every", "0.2"), self.cwd,
                            self.env(BIANOR_WAKE_NOW=None, BIANOR_WAKE_BIN=PLANTED_BIN,
                                     BIANOR_WAKE_ROOT=planted_root))
        deadline = time.monotonic() + 20
        path = self.tmp / "rec" / (rid + ".json")
        while not path.is_file():  # bounded polling of the observable: the wake command ran
            self.assertIsNone(server.poll(), "serve exited early")
            self.assertLess(time.monotonic(), deadline, "serve never ran the wake command")
            time.sleep(0.05)
        got = self.recorded(rid)
        server.terminate()
        server.communicate(timeout=10)
        self.assertEqual(got["env"], {"BIANOR_WAKE_BIN": str(CLI),
                                      "BIANOR_WAKE_ROOT": str(self.root),
                                      "BIANOR_WAKE_REQUEST": rid})
        lines = got["stdin"].split("\n")
        self.assertEqual(lines[0], FIRST)
        self.assertEqual(lines[-2], last_line_for(rid, "A", self.root))
        self.assertEqual(lines[-1], "")
        self.assertNotIn(PLANTED_BIN, got["stdin"])


class ChildReplies(Case):
    def setUp(self):
        problem = system_python_problem()
        if problem:
            self.skipTest(problem)
        super().setUp()

    def test_child_acknowledges_with_only_the_three_variables(self):
        """Falsifier: BIANOR_WAKE_BIN or BIANOR_WAKE_ROOT missing, relative, quoted or not
        executable by itself, so a wake command that runs
        "$BIANOR_WAKE_BIN" --root "$BIANOR_WAKE_ROOT" ack "$BIANOR_WAKE_REQUEST" does not ack.
        Real clock (default 300 s limit): the child need not carry the frozen clock."""
        script = 'exec "$BIANOR_WAKE_BIN" --root "$BIANOR_WAKE_ROOT" ack "$BIANOR_WAKE_REQUEST" --bot A'
        kw = dict(root=self.root, BIANOR_WAKE_NOW=None)
        self.ok("register", "A", "--wake", "command", "--argv",
                json.dumps(["/bin/sh", "-c", script]), **kw)
        rid = self.send("A", **kw)  # default limit 300 s is far from over in real time
        self.ok("tick", **kw)
        self.assertEqual(self.ok("status", rid, **kw)["request"]["state"], "acknowledged")


class HandedOn(Case):
    def test_listener_names_the_new_addressee(self):
        """Falsifier: the handed-on block keeps the first bot in its commands, drops the
        'Handed on from' header, or changes the body bytes (multi-byte text, two lines)."""
        for bot in ("A", "B"):
            self.ok("register", bot, "--wake", "listener")
        rid = self.send("A,B", body=BODY)
        self.assertEqual(self.wait("A"), block(rid, "A", self.root, body=BODY))
        self.ok("decline", rid, "--bot", "A", "--reason", "busy")
        self.assertEqual(self.wait("B"), block(rid, "B", self.root, body=BODY, previous=("A",)))

    def test_wake_command_names_the_new_addressee(self):
        """Falsifier: as above for the block a wake command receives on stdin."""
        for bot in ("A", "B"):
            self.register_recorder(bot)
        rid = self.send("A,B", body=BODY)
        self.ok("tick")
        self.assertEqual(self.recorded(rid)["stdin"], block(rid, "A", self.root, body=BODY))
        self.ok("decline", rid, "--bot", "A", "--reason", "busy")
        self.ok("tick")
        got = self.recorded(rid)
        self.assertEqual(got["stdin"], block(rid, "B", self.root, body=BODY, previous=("A",)))
        self.assertEqual(got["env"]["BIANOR_WAKE_REQUEST"], rid)


if __name__ == "__main__":
    unittest.main()
