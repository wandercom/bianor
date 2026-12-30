"""Check serve's exit status after a real pipe stops accepting reports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]


class ServeClosedOutput(unittest.TestCase):
    def test_closed_reader_after_delivery(self):
        self.check_delivery(full=False)

    def test_full_nonblocking_pipe_after_delivery(self):
        self.check_delivery(full=True)

    def test_full_pipe_on_buffered_flush(self):
        self.check_delivery(full=True, buffered=True)

    def test_short_unbuffered_write(self):
        # A batch larger than the empty pipe can write a prefix before blocking.
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.set_blocking(writer, False)
        with os.fdopen(writer, "wb") as pipe:
            result = subprocess.run(
                [sys.executable, "-B", "-u", "-c", """
import signal, sys
from wake.serve import loop

def step(stop):
    signal.raise_signal(signal.SIGTERM)  # no second write can mask a short first one
    return {"events": ["delivered"] * 100000}

sys.exit(loop(0, sys.stdout, step))
"""], cwd=REPO, stdout=pipe, stderr=subprocess.PIPE, timeout=10)
        with os.fdopen(reader, "rb", closefd=False) as source:
            prefix = source.read()
        self.assertTrue(prefix.startswith(b'{"events": ['))
        self.assertFalse(prefix.endswith(b"\n"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, b"")

    def test_encoder_state_across_reports(self):
        result = subprocess.run(
            [sys.executable, "-B", "-u", "-c", """
import signal, sys
from wake.serve import loop

reports = iter([1, 2])
def step(stop):
    number = next(reports)
    if number == 2:
        signal.raise_signal(signal.SIGTERM)
    return {"number": number}

sys.exit(loop(0, sys.stdout, step))
"""], cwd=REPO, env=dict(os.environ, PYTHONIOENCODING="utf-8-sig"),
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"number": 1}\n{"number": 2}\n'.encode("utf-8-sig"))

    def check_delivery(self, full, buffered=False):
        program = REPO / "bin" / "bianor-wake"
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
                    # Ignore inherited PYTHONUNBUFFERED for the flush case.
                    cli.insert(2, "-E" if buffered else "-u")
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
