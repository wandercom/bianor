"""Check serve and carry exit statuses after a real pipe loses its reader."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.offline_deadline_sequences import BrokenOutput
from wake import cli


class ServeClosedOutput(unittest.TestCase):
    def test_one_shot_carry_broken_output_without_fileno(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as mail:
            args = ["--root", root]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(args + ["node", "alpha"]), 0)
            err = io.StringIO()
            out = io.TextIOWrapper(BrokenOutput(), encoding="utf-8")
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(args + ["carry", "--mail", mail]), 1)
            self.assertEqual(err.getvalue(), "")

    def test_one_shot_carry_closed_reader(self):
        program = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as mail:
            cli = [sys.executable, "-B", str(program), "--root", root]
            subprocess.run(cli + ["node", "alpha"], capture_output=True, check=True, timeout=10)
            carry = cli + ["carry", "--mail", mail]
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as pipe:
                result = subprocess.run(carry, stdout=pipe, stderr=subprocess.PIPE, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr, b"")

            retry = subprocess.run(carry, capture_output=True, timeout=10)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(retry.stdout.count(b"\n"), 1)
            self.assertTrue(retry.stdout.endswith(b"\n"))
            self.assertEqual(json.loads(retry.stdout), {
                "ok": True, "written": [], "taken": [], "refused": [], "unwritten": []
            })

    def test_closed_reader_after_delivery(self):
        program = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
        with tempfile.TemporaryDirectory() as root:
            cli = [sys.executable, "-B", str(program), "--root", root]

            def wake(*args):
                result = subprocess.run(cli + list(args), capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            wake("register", "a", "--wake", "command", "--argv", '["/usr/bin/true"]')
            request = wake("send", "--from", "b", "--to", "a",
                           "--subject", "hello", "--body", "world")["request"]
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as pipe:
                result = subprocess.run(cli + ["serve"], stdout=pipe, stderr=subprocess.PIPE,
                                        timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr, b"")
            self.assertEqual(wake("tick")["attempts"], [])
            events = wake("log", request)["events"]
            self.assertEqual([event["kind"] for event in events], ["sent", "delivered"])


if __name__ == "__main__":
    unittest.main()
