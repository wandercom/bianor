"""Detaching stderr must not change how the queue parser rejects options."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import random
import runpy
import sys
import tempfile
import unittest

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
