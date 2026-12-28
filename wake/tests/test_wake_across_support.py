"""CLI fixtures for across-machines §§1–9. Each root has its own clock."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_wake_contract import CLI, action, at, send

BODY = "Review café\nline two"


class Across(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.mail = self.home / "shared mail"
        self.mail.mkdir()
        self.now = {"a": 0, "b": 0}
        self.environment = dict(HOME=str(self.home), PATH=os.pathsep.join(
            [str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
            PYTHONUTF8="1", PYTHONNOUSERSITE="1", GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")

    def root(self, node):
        return self.home / ("wake root " + node)

    def launch(self, node, *args):
        return dict(args=[sys.executable, CLI, "--root", self.root(node), *args],
                    cwd=self.home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=dict(self.environment,
                    BIANOR_WAKE_NOW=at(self.now[node]).isoformat()))

    def raw(self, node, *args, code=0):
        p = subprocess.run(**self.launch(node, *args), timeout=20)
        self.assertEqual(p.returncode, code, (args, p.stdout, p.stderr))
        if code:
            self.assertEqual(p.stdout, b"")
            return p.stderr.decode()
        return p.stdout.decode()

    def cli(self, node, *args, code=0):
        output = self.raw(node, *args, code=code)
        self.assertNotIn("\n", output.removesuffix("\n"))
        obj = json.loads(output)
        if code:
            self.assertIsInstance(obj["message"], str)
            if code == 2:
                self.assertEqual(obj["error"], "usage")
        return obj

    def ok(self, node, *args):
        obj = self.cli(node, *args)
        self.assertIs(obj["ok"], True, obj)
        return obj

    def pair(self):
        for node, peer in (("a", "b"), ("b", "a")):
            self.ok(node, "node", node)
            self.ok(node, "peer", "add", peer)

    def listen(self, node, bot="X"):
        self.ok(node, "register", bot, "--wake", "listener")

    def recorder(self, node):
        # Capture real command delivery without contacting a session.
        record = self.home / ("delivery-" + node)
        argv = [sys.executable, "-c",
                "import sys; open(sys.argv[1], 'ab').write(sys.stdin.buffer.read())",
                str(record)]
        self.ok(node, "register", "X", "--wake", "command", "--argv", json.dumps(argv))
        return record

    def issue(self, to="X@b", node="a", subject="review"):
        reply = self.ok(node, *send(to, subject=subject, body=BODY),
                        "--ack-within", "60", "--escalate", "Pat")
        self.assertIs(reply["duplicate"], False)
        self.assertRegex(reply["request"], r"^[A-Za-z0-9_-]{1,64}\Z")
        return reply["request"]

    def status(self, node, rid):
        return self.ok(node, "status", rid)["request"]

    def events(self, node, *rid):
        return self.ok(node, "log", *rid)["events"]

    def snapshot(self, node):
        return self.ok(node, "status"), self.events(node), self.ok(node, "peers")

    def reply(self, node, verb, rid):
        return self.ok(node, *action(verb, rid, "X"))

    def carry(self, node, written=(), taken=(), refused=(), unwritten=(), repo=None):
        mode = () if repo is None else ("--git",)
        result = self.ok(node, "carry", "--mail", repo or self.mail, *mode)
        for key, expected in (("written", written), ("taken", taken),
                              ("refused", refused), ("unwritten", unwritten)):
            self.assertCountEqual(result[key], expected, result)

    def idle(self, node):
        before = self.snapshot(node)
        files = self.files()
        self.carry(node)
        self.assertEqual(self.snapshot(node), before)
        self.assertEqual(self.files(), files)

    def files(self):
        return {p.relative_to(self.mail): p.read_bytes()
                for p in self.mail.rglob("*") if p.is_file()}

    def instant(self, value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
