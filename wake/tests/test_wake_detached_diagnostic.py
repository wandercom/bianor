"""Detaching stderr must not change how the queue parser rejects options."""
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import random
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from wake import runner

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex-queue"
Args = runpy.run_path(str(ADAPTER))["Args"]
EXTRA = "codex-queue: unrecognized arguments: "
CASES = (
    ([], "codex-queue: the following arguments are required: --thread\n"),
    (["--thread", "garden", "sundial diary:\nnoon"], EXTRA + "sundial diary: noon\n"),
)


class DetachedDiagnostic(unittest.TestCase):
    def setUp(self):
        self.parser = Args(prog="codex-queue", allow_abbrev=False)
        self.parser.add_argument("--thread", required=True)

    def reject(self, argv):
        with self.assertRaises(SystemExit) as stopped:
            self.parser.parse_args(argv)
        self.assertEqual(stopped.exception.code, 2)

    def test_detach_before_parse(self):
        for argv, _ in CASES:
            with self.subTest(argv=argv), io.BytesIO() as buffer:
                stream = io.TextIOWrapper(buffer, encoding="utf-8")
                with redirect_stderr(stream):
                    stream.detach()
                    self.reject(argv)
                    # A detached stderr would turn exit 2 into 120 at shutdown.
                    self.assertIsNone(sys.stderr)
                self.assertEqual(buffer.getvalue(), b"")

    def test_detach_between_probe_and_write(self):
        class DetachingStream(io.TextIOWrapper):
            def seekable(self):
                result = super().seekable()
                # Model the pipe owner detaching just after the last probe.
                self.detach()
                return result

        for encoding in ("utf-8", "utf-16"):
            with self.subTest(encoding=encoding):
                previous = "previous entry\n".encode(encoding)
                reader, writer = os.pipe()
                with os.fdopen(reader, "rb") as capture:
                    with os.fdopen(writer, "wb") as sink:
                        sink.write(previous)
                        with redirect_stderr(DetachingStream(sink, encoding=encoding)):
                            self.reject(CASES[1][0])
                            self.assertIsNone(sys.stderr)
                    self.assertEqual(capture.read(), previous)

    def test_rebind_between_write_and_flush(self):
        with io.BytesIO() as buffer, io.StringIO() as rebound:
            stream = io.TextIOWrapper(buffer, encoding="utf-8")
            write = stream.write

            def write_and_rebind(line):
                count = write(line)
                stream.detach()
                sys.stderr = rebound
                return count

            with redirect_stderr(stream), patch.object(stream, "write", write_and_rebind):
                self.reject(CASES[0][0])
                self.assertIs(sys.stderr, rebound)
                self.reject(CASES[1][0])
            self.assertEqual(buffer.getvalue(), CASES[0][1].encode())
            self.assertEqual(rebound.getvalue(), CASES[1][1])

    def test_encoding_failure_does_not_discard_open_stderr(self):
        with io.BytesIO() as buffer:
            stream = io.TextIOWrapper(buffer, encoding="ascii")
            with redirect_stderr(stream):
                self.reject(["--thread", "garden", "sundial diary:\ncafé"])
                self.assertIs(sys.stderr, stream)
                self.reject([])
                stream.detach()
                self.reject([])
                self.assertIsNone(sys.stderr)
            self.assertEqual(buffer.getvalue(), CASES[0][1].encode())

    def test_interleaved_parsers_share_detached_stderr(self):
        first = Args(prog="codex-queue", allow_abbrev=False)
        first.add_argument("--thread", required=True)

        class SharedSys:
            def __getattr__(shared, name):
                value = getattr(sys, name)
                if name == "stderr":
                    # Pause the first read while the other parser clears stderr.
                    # Subsequent reads use the shared attribute directly.
                    shared.stderr = value
                    self.reject(CASES[1][0])
                    self.assertIsNone(shared.stderr)
                    if rebound is not None:
                        shared.stderr = rebound
                return value

        for rebound in (None, io.StringIO()):
            with self.subTest(rebound=rebound), io.BytesIO() as buffer:
                shared = SharedSys()
                stream = io.TextIOWrapper(buffer, encoding="utf-8")
                stream.write("previous entry\n")
                with redirect_stderr(stream), patch.dict(Args.error.__globals__, sys=shared):
                    stream.detach()
                    with self.assertRaises(SystemExit) as stopped:
                        first.parse_args(CASES[0][0])
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertIs(shared.stderr, rebound)
                    if rebound is not None:
                        self.reject(CASES[1][0])
                        self.assertEqual(rebound.getvalue(), CASES[1][1])
                self.assertEqual(buffer.getvalue(), b"previous entry\n")

    def test_rebind_after_detach(self):
        for argv, line in CASES:
            with self.subTest(argv=argv), io.BytesIO() as buffer:
                stream = io.TextIOWrapper(buffer, encoding="utf-8")
                with redirect_stderr(stream):
                    self.reject(argv)
                    self.assertIs(sys.stderr, stream)
                    stream.detach()
                    self.reject(argv)
                    self.assertIsNone(sys.stderr)
                self.assertEqual(buffer.getvalue(), line.encode())
                with redirect_stderr(None):
                    self.reject(argv)
                with io.TextIOWrapper(buffer, encoding="utf-8") as rebound:
                    with redirect_stderr(rebound):
                        self.reject(argv)
                        self.assertIs(sys.stderr, rebound)
                    self.assertEqual(buffer.getvalue(), (line * 2).encode())
                with redirect_stderr(rebound):
                    self.reject(argv)
                    self.assertIs(sys.stderr, rebound)

    def test_wrapped_diary_and_repeated_reads(self):
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                heading = rng.choice(("sundial diary:", "sundial\ndiary:", "sundial\r\ndiary:"))
                description = rng.choice(("", "noon", "é" * rng.randint(150, 400)))
                footer = rng.choice(("", "\nEnd of entry"))
                entry = heading + "\n" + description + footer
                expected = EXTRA + "sundial diary: " + description + footer.replace("\n", " ")
                expected = expected.rstrip()
                with self.subTest(seed=seed, step=step), tempfile.TemporaryFile() as log:
                    stream = io.TextIOWrapper(log, encoding="utf-8")
                    with redirect_stderr(stream):
                        self.reject(["--thread", "garden", entry])
                        stream.detach()
                        self.reject(["--thread", "garden", entry])
                    for _ in range(2):
                        self.assertEqual(runner._with_reason("exit status 2", log),
                                         "exit status 2: " + expected[:200])
                        log.seek(0)
                        self.assertEqual(log.read(), (expected + "\n").encode())
