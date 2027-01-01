"""Check serve and carry exit statuses when a pipe stops accepting reports."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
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
        self.check_one_shot([str(REPO / "bin" / "bianor-wake")])

    def test_one_shot_carry_buffered_stdout_without_fileno(self):
        self.check_one_shot(["-c", """
import io, os, sys
from wake.cli import main

class Forward(io.RawIOBase):
    def writable(self):
        return True

    def write(self, data):
        return os.write(1, data)

sys.stdout = io.TextIOWrapper(io.BufferedWriter(Forward()), encoding="utf8")
sys.exit(main())
"""])

    def test_one_shot_carry_replaced_stdout(self):
        self.check_one_shot(["-c", """
import sys
from wake.cli import main
sys.stdout = open(1, "w", encoding="utf8", closefd=False)
sys.exit(main())
"""])

    def check_one_shot(self, launcher):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as mail:
            cli = [sys.executable, "-B", *launcher, "--root", root]
            subprocess.run(cli + ["node", "alpha"], cwd=REPO, capture_output=True, check=True, timeout=10)
            carry = cli + ["carry", "--mail", mail]
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as pipe:
                result = subprocess.run(carry, cwd=REPO, stdout=pipe, stderr=subprocess.PIPE, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stderr, b"")

            retry = subprocess.run(carry, cwd=REPO, capture_output=True, timeout=10)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(retry.stdout.count(b"\n"), 1)
            self.assertTrue(retry.stdout.endswith(b"\n"))
            self.assertEqual(json.loads(retry.stdout), {
                "ok": True, "written": [], "taken": [], "refused": [], "unwritten": []
            })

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

    def test_cli_reuses_stdout_across_serve(self):
        self.check_shared_stdout(blocking=True)

    def test_cli_reuses_nonblocking_stdout_across_serve(self):
        self.check_shared_stdout(blocking=False)

    def check_shared_stdout(self, blocking):
        result = subprocess.run(
            [sys.executable, "-B", "-u", "-c", """
import os, signal, sys, tempfile
from wake.cli import main

os.set_blocking(sys.stdout.fileno(), sys.argv[1] == "blocking")
with tempfile.TemporaryDirectory() as root:
    def run(*args):
        status = main(["--root", root, *args])
        if status:
            raise SystemExit(status)

    run("register", "a", "--wake", "command", "--argv", '["/usr/bin/true"]')
    for _ in range(2):
        run("send", "--from", "b", "--to", "a", "--subject", "hello", "--body", "world")
    signal.signal(signal.SIGALRM, lambda *_: signal.raise_signal(signal.SIGTERM))
    signal.alarm(2)
    run("serve")
    run("tick")
""", "blocking" if blocking else "nonblocking"], cwd=REPO,
            env=dict(os.environ, PYTHONIOENCODING="utf-8-sig"),
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.decode("utf-8-sig").splitlines()
        self.assertEqual(len(lines), 5)
        reports = [json.loads(line) for line in lines]
        self.assertEqual(len(reports[3]["attempts"]), 1)
        self.assertEqual(reports[4]["attempts"], [])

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
