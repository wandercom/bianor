"""Check serve's exit status after a real pipe stops accepting reports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ServeClosedOutput(unittest.TestCase):
    def test_closed_reader_after_delivery(self):
        self.check_delivery(full=False)

    def test_full_nonblocking_pipe_after_delivery(self):
        self.check_delivery(full=True)

    def check_delivery(self, full):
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
            with os.fdopen(writer, "wb") as pipe:
                if full:
                    self.addCleanup(os.close, reader)
                    os.set_blocking(writer, False)
                    # Fill the actual pipe capacity, including any remaining tail.
                    for chunk in (b"x" * 65536, b"x"):
                        with self.assertRaises(BlockingIOError):
                            while True:
                                os.write(writer, chunk)
                    cli.insert(2, "-u")
                else:
                    os.close(reader)
                result = subprocess.run(cli + ["serve"], stdout=pipe, stderr=subprocess.PIPE,
                                        timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr, b"")
            self.assertEqual(wake("tick")["attempts"], [])
            events = wake("log", request)["events"]
            self.assertEqual([event["kind"] for event in events], ["sent", "delivered"])


if __name__ == "__main__":
    unittest.main()
