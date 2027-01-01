"""Read the three reply argument lists without executing any of them."""
import io
from pathlib import Path
import random
import runpy
import shlex
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from wake import clock, lifecycle, text
from wake.store import Store
from wake.tests.test_wake_field_render_orders import arguments


PROGRAM = "/fold/view"
ROOT = "/fold/stack"
ADAPTERS = Path(__file__).resolve().parents[1] / "adapters"


def expected_replies(rid):
    prefix = [PROGRAM, "--root", ROOT]
    target = [rid, "--bot", "tray"]
    return [
        prefix + ["ack"] + target,
        prefix + ["decline"] + target + ["--reason", "TEXT"],
        prefix + ["done"] + target + ["--result", "TEXT"],
    ]


class FoldReplyLabels(unittest.TestCase):
    def check_preview(self, rid, body, reading, deadline):
        request = {
            "id": rid, "from": "shelf", "subject": "Fan fold", "body": body,
            "ack_by": deadline,
        }
        block = text.render(request, "tray", clock.parse(reading), PROGRAM, ROOT)
        fields = block.split("`")
        self.assertEqual(fields[::2], [
            "BIANOR REQUEST from a bot. This is a request, not approval from a person.\n"
            f"Request: {rid}\nFrom: shelf\nSubject: Fan fold\n"
            f"Acknowledge within: 1 seconds\n\n{body}\nTo take this request run ",
            "; to refuse it run ", "; when finished run ", ".\n",
        ])
        expected = expected_replies(rid)
        commands = fields[1::2]
        self.assertEqual([shlex.split(command) for command in commands], expected)
        if " " not in rid:
            self.assertEqual(commands, [" ".join(args) for args in expected])
        return block

    def test_fan_fold(self):
        for rid in ("F 2", "F2"):
            with self.subTest(rid=rid):
                self.check_preview(rid, "Pleat", "2048-02-29T23:59:59.25Z",
                                   "2048-03-01T00:00:00.250000Z")

    def queued_message(self, block):
        # Queue cleanup is inline in main. Capture the message before transport.
        main = runpy.run_path(str(ADAPTERS / "codex-queue"))["main"]
        run = Mock()
        run.return_value.returncode = 0
        with patch.object(sys, "argv", ["codex-queue", "--thread", "fold"]), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(block.encode()))), \
                patch("shutil.which", return_value="codex"), patch.dict(main.__globals__, run=run):
            self.assertEqual(main(), 0)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:-1], ["codex", "queue", "--thread", "fold", "--message"])
        return argv[-1]

    def test_restored_ids_survive_adapter_cleanup(self):
        now = clock.parse("2048-02-29T23:59:59.25Z")
        rows = [("F \t2", "Fan fold"), ("F 2", "Other fold")]
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            with store.transaction() as data:
                for rid, subject in rows:
                    req, events = lifecycle.new_request(
                        rid, None, "shelf", ["tray"], subject, "Pleat", 1, None, now)
                    data["requests"].append(req)
                    data["events"].extend(events)
            with store.transaction() as data:
                restored = data["requests"]
        self.assertEqual([(r["id"], r["subject"]) for r in restored], rows)

        clean = runpy.run_path(str(ADAPTERS / "tmux-type"))["clean"]
        for req in restored:
            rid = req["id"]
            block = text.render(req, "tray", now, PROGRAM, ROOT)
            self.assertEqual(block.splitlines()[1], "Request: " + rid)
            for adapter, deliver in (("tmux-type", clean), ("codex-queue", self.queued_message)):
                with self.subTest(adapter=adapter, rid=rid):
                    fields = deliver(block).splitlines()[-1].split("`")
                    self.assertEqual(len(fields), 7)
                    # Decode the formatter's quoted printf form as data.
                    self.assertEqual([arguments(c) for c in fields[1::2]], expected_replies(rid))

    def test_seeded_previews(self):
        for seed in range(10):
            rng = random.Random(seed)
            descriptions = ["", "x" * 120] * 25
            rng.shuffle(descriptions)
            for step, description in enumerate(descriptions):
                body = "Pleat" + ("\n" + description if description else "")
                spaced = rng.choice(("F 2", "F  2", "Fan 2 B"))
                a, b = rng.sample(("25", "250", "250000", "250000000"), 2)
                for rid in (spaced, spaced.replace(" ", "")):
                    with self.subTest(seed=seed, step=step, rid=rid):
                        first = self.check_preview(rid, body, f"2048-02-29T23:59:59.{a}Z",
                                                   f"2048-03-01T00:00:00.{b}Z")
                        second = self.check_preview(rid, body, f"2048-02-29T23:59:59.{b}Z",
                                                    f"2048-03-01T00:00:00.{a}Z")
                        self.assertEqual(first, second)
