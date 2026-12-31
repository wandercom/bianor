"""Check queue option diagnostics without starting the adapter."""
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import random
import runpy
import tempfile
import unittest
from unittest.mock import patch

from wake import runner

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex-queue"
Args = runpy.run_path(str(ADAPTER))["Args"]
EXTRA_PREFIX = "codex-queue: unrecognized arguments: "
CASES = [
    ([], "codex-queue: the following arguments are required: --thread\n"),
    (["--thread", "notebook", "field diary:\npage 7"], EXTRA_PREFIX + "field diary: page 7\n"),
]


class ClosedDiagnosticStream(unittest.TestCase):
    def setUp(self):
        self.parser = Args(prog="codex-queue", allow_abbrev=False)
        self.parser.add_argument("--thread", required=True)

    def reject(self, argv, stream):
        with redirect_stderr(stream), self.assertRaises(SystemExit) as stopped:
            self.parser.parse_args(argv)
        self.assertEqual(stopped.exception.code, 2)

    def test_close_before_parse(self):
        for argv, _ in CASES:
            with self.subTest(argv=argv):
                stream = io.StringIO()
                stream.close()
                with patch.object(stream, "seekable", wraps=stream.seekable) as probe:
                    self.reject(argv, stream)
                    probe.assert_not_called()

    def test_parse_before_close_and_after_reopen(self):
        for argv, expected in CASES:
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "diagnostics"
                with log.open("w", encoding="utf-16") as stream:
                    self.reject(argv, stream)
                self.assertEqual(log.read_bytes(), expected.encode("utf-16"))
                self.reject(argv, None)
                with log.open("a", encoding="utf-16") as reopened:
                    self.reject(argv, reopened)
                self.assertEqual(log.read_bytes(), (expected * 2).encode("utf-16"))

    def test_stream_orders(self):
        for seed in range(10):
            rng = random.Random(seed)
            actions = ["close", "reopen", "absent", "reuse", "reuse"] * 10
            rng.shuffle(actions)
            stream = io.StringIO()
            expected = ""
            for step, action in enumerate(actions):
                argv, line = rng.choice(CASES)
                with self.subTest(seed=seed, step=step, action=action, argv=argv):
                    if action in ("close", "reopen"):
                        stream.close()
                    if action == "reopen":
                        stream = io.StringIO()
                        expected = ""
                    was_open = not stream.closed
                    if was_open and action != "absent":
                        expected += line
                    self.reject(argv, None if action == "absent" else stream)
                    if was_open:
                        self.assertEqual(stream.getvalue(), expected)

    def test_wrapped_text_and_summary_limit(self):
        for length in (199, 200, 201):
            for footer in (False, True):
                with self.subTest(length=length, footer=footer):
                    lines = ["field diary:", "café"]
                    if footer:
                        lines.append("End of entry")
                    lines[1] += "x" * (length - len(EXTRA_PREFIX + " ".join(lines)))
                    expected = EXTRA_PREFIX + " ".join(lines)
                    with tempfile.TemporaryFile("w+", encoding="utf-8") as err:
                        self.reject(["--thread", "notebook", "\n".join(lines)], err)
                        self.assertEqual(runner._with_reason("exit status 2", err),
                                         "exit status 2: " + expected[:200])
                        err.seek(0)
                        self.assertEqual(err.read(), expected + "\n")

    def test_writable_utf16_pipe(self):
        for argv, expected in CASES:
            with self.subTest(argv=argv):
                reader, writer = os.pipe()
                with os.fdopen(reader, "rb") as capture:
                    with os.fdopen(writer, "w", encoding="utf-16") as stream:
                        self.reject(argv, stream)
                    self.assertEqual(capture.read(), expected.encode("utf-16"))
