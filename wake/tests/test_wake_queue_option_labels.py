"""Keep the filename in the first stderr line of a rejected queue option."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import random
import runpy
import tempfile
import unittest

from wake import runner
from wake.errors import UsageError, shown

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex-queue"
Args = runpy.run_path(str(ADAPTER))["Args"]


class QueueOptionLabels(unittest.TestCase):
    def setUp(self):
        self.parser = Args(prog="codex-queue", allow_abbrev=False)
        self.parser.add_argument("--thread", required=True)

    def reject(self, record):
        with self.assertRaises(SystemExit) as stopped:
            self.parser.parse_args(["--thread", "plot", record["message"]])
        self.assertEqual(stopped.exception.code, 2)
        return stopped.exception.code

    def test_staged_and_batch_diagnostics(self):
        records = [
            (shown(UsageError(f"missing height:{gap}{name}")),
             f"codex-queue: unrecognized arguments: missing height: {name}")
            for name in ("vine-1.json", "vine-2.json")
            for gap in ("\n", " ", "\r\n", "\r", "\u2028")
        ]
        for seed in range(10):
            actions = records * 5  # 50 actions, including every control in each seed.
            random.Random(seed).shuffle(actions)
            with self.subTest(seed=seed):
                staged = []
                for record, expected in actions:
                    with tempfile.TemporaryFile("w+", encoding="utf-8") as err:
                        with redirect_stderr(err):
                            status = self.reject(record)
                        detail = runner._with_reason(f"exit status {status}", err)
                        self.assertEqual(detail, "exit status 2: " + expected, record)
                        err.seek(0)
                        staged.append(err.read())
                    self.assertEqual(staged[-1], expected + "\n", record)

                with redirect_stderr(io.StringIO()) as batch:
                    for record, _ in actions:
                        self.reject(record)
                self.assertEqual(batch.getvalue(), "".join(staged))

    def test_single_line_spacing(self):
        record = shown(UsageError("missing  height: vine-1.json"))
        with redirect_stderr(io.StringIO()) as err:
            self.reject(record)
        self.assertEqual(err.getvalue(),
                         "codex-queue: unrecognized arguments: missing  height: vine-1.json\n")
