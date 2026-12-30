"""Command input encoding and retry behavior."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from wake import runner


class CommandEncoding(unittest.TestCase):
    def test_invalid_input_never_starts_child(self):
        with patch.object(subprocess, "Popen") as start:
            ok, detail = runner.run(["/usr/bin/true"], "bad\udcff", "test",
                                    sys.executable, os.getcwd())
        start.assert_not_called()
        self.assertFalse(ok)
        self.assertIn("UTF-8", detail)

    def test_unicode_stdin(self):
        block = "café 東京\n"
        argv = [sys.executable, "-c",
                "import sys; sys.exit(sys.stdin.buffer.read() != %r)" % block.encode("utf-8")]
        self.assertEqual(runner.run(argv, block, "test", sys.executable, os.getcwd()),
                         (True, None))

    def test_tick_settles_each_encoding_failure(self):
        cli = Path(__file__).resolve().parents[2] / "bin" / "bianor-wake"
        with tempfile.TemporaryDirectory() as root:
            def run(*args):
                result = subprocess.run(
                    [sys.executable, "-B", str(cli), "--root", root, *args],
                    env=dict(os.environ, BIANOR_WAKE_NOW="2030-01-01T00:00:00Z"),
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            run("register", "a", "--wake", "listener")
            run("register", "c", "--wake", "command", "--argv", '["/usr/bin/true"]')
            run("send", "--from", "a", "--to", "c", "--subject", "hello",
                "--body", b"bad\xff")
            for count in (1, 2):
                attempt, = json.loads(run("tick"))["attempts"]
                self.assertFalse(attempt["ok"])
                self.assertIn("UTF-8", attempt["detail"])
                state = json.loads((Path(root) / "state.json").read_bytes())
                request, = state["requests"]
                self.assertIsNone(request["claim"])
                self.assertEqual(request["attempts"], count)
                self.assertEqual(state["events"][-1]["kind"], "wake-attempt-failed")
