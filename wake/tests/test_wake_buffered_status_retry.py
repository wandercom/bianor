"""A failed status must not leave bytes for the next read on shared stdout."""
import codecs
import fcntl
import io
import json
import os
from pathlib import Path
import random
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch


CLI = str(Path(__file__).resolve().parents[2] / "bin" / "bianor-wake")
NOW = "2032-01-01T00:00:00Z"
RID = "r-0000000001"


class BufferedStatusRetry(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        frozen = patch.dict(os.environ, BIANOR_WAKE_NOW=NOW)
        frozen.start()
        self.addCleanup(frozen.stop)
        self.states, self.lines = {}, {}
        for group in ("ochre", "blue"):
            (self.home / group).mkdir(mode=0o700)
            (self.home / group / "lock").touch(mode=0o600)
            self.save(group)

        reader, writer = os.pipe()
        self.reader = os.fdopen(reader, "rb", buffering=0)
        self.raw = os.fdopen(writer, "wb", buffering=0)
        self.addCleanup(self.reader.close)
        self.addCleanup(self.raw.close)
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)
        filler = self.fill()
        self.assertEqual(self.reader.read(), filler)
        self.capacity = len(filler)

    def save(self, group, suffix=""):
        holder = {"bot": "tray", "from": NOW, "until": None, "outcome": None}
        view = {
            "id": RID, "from": "shelf", "subject": "Rim glaze", "state": "sent",
            "to": "tray", "then": [], "ack_by": "2032-01-01T00:05:00Z",
            "holders": [holder], "result": None, "escalate": None,
            "body": '> "edge"\n' + group + suffix, "ack_within": 300, "created": NOW,
        }
        request = dict(view, to=["tray"], idx=0, key=None, attempts=0, claim=None)
        del request["then"]
        state = {"bots": {}, "requests": [request], "events": []}
        path = self.home / group / "state.json"
        self.states[path] = json.dumps(state).encode()
        path.write_bytes(self.states[path])
        self.lines[group] = (json.dumps({"ok": True, "request": view}) + "\n").encode()

    def fill(self):
        # A rejected large write can still leave room for a smaller one.
        total = 0
        for chunk in (b"#" * 65536, b"#"):
            while (count := self.raw.write(chunk)):
                total += count
        self.assertGreater(total, 0)
        return b"#" * total

    def start_stream(self, buffered=True, encoding="utf-8", override=False):
        stream = io.BufferedWriter(self.raw) if buffered else self.raw
        if override:
            for writer in (stream, self.raw):
                writer.write = lambda data, write=writer.write: write(data)
        self.out = io.TextIOWrapper(stream, encoding=encoding, write_through=not buffered)
        self.addCleanup(self.out.close)
        self.settings = self.stream_settings()

    def stream_settings(self):
        return (self.out.buffer, self.out.encoding, self.out.errors, self.out.line_buffering,
                self.out.write_through, fcntl.fcntl(self.raw, fcntl.F_GETFL),
                self.out.buffer.write, vars(self.out.buffer).get("write"),
                self.raw.write, vars(self.raw).get("write"))

    def read_status(self, group):
        argv = [CLI, "--root", str(self.home / group), "status", RID]
        with patch.object(sys, "argv", argv), patch.object(sys, "path", sys.path[:]), \
                redirect_stdout(self.out), redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as stopped:
            runpy.run_path(CLI, run_name="__main__")
        self.assertEqual(self.stream_settings(), self.settings)
        for path, original in self.states.items():
            files = {entry.name: entry.read_bytes() for entry in path.parent.iterdir()}
            self.assertEqual(files, {"state.json": original, "lock": b""})
        return stopped.exception.code, self.reader.read() or b"", err.getvalue()

    def success(self, group, prefix=b""):
        code, output, stderr = self.read_status(group)
        self.assertEqual(output, prefix + self.lines[group])
        self.assertEqual((code, stderr), (0, ""))

    def blocked(self, first, second):
        filler = self.fill()
        code, output, stderr = self.read_status(first)
        self.assertEqual(output, filler)
        if first == second:
            self.save(first, " (revised)")
        # No explicit flush or stream replacement between launcher invocations.
        self.success(second)
        self.assertEqual((code, stderr), (1, ""))

    def test_blocked_ochre_then_blue(self):
        self.start_stream()
        self.blocked("ochre", "blue")

    def test_edit_one_record_after_failure(self):
        self.start_stream(override=True)
        self.blocked("ochre", "ochre")

    def test_unbuffered_retry(self):
        self.start_stream(buffered=False)
        self.blocked("ochre", "blue")

    def test_writable(self):
        self.start_stream()
        self.success("ochre")
        self.success("blue")

    def test_shared_encoder_writes_one_bom(self):
        self.start_stream(encoding="utf-8-sig")
        self.success("ochre", codecs.BOM_UTF8)
        self.success("blue")

    def boundary(self, first, second, extra):
        padding = "x" * (self.capacity - len(self.lines[first]))
        self.save(first, padding + "x" * extra)
        self.assertEqual(len(self.lines[first]), self.capacity + extra)
        if not extra:
            self.success(first)
        else:
            code, prefix, stderr = self.read_status(first)
            self.assertGreater(len(prefix), 0)
            self.assertLess(len(prefix), len(self.lines[first]))
            self.assertTrue(self.lines[first].startswith(prefix))
            self.success(second)
            self.assertEqual((code, stderr), (1, ""))
        self.save(first)

    def test_exact_fit_then_one_byte_over(self):
        self.start_stream()
        self.boundary("ochre", "blue", 0)
        self.boundary("ochre", "blue", 1)

    def test_seeded_shared_reads(self):
        self.start_stream()
        for seed in range(139, 149):
            rng = random.Random(seed)
            actions = ["writable", "blocked", "edit", "fit", "over"] * 10
            rng.shuffle(actions)
            with self.subTest(seed=seed):
                self.save("ochre")
                self.save("blue")
                for action in actions:
                    first, second = rng.sample(["ochre", "blue"], 2)
                    if action == "writable":
                        self.success(first)
                    elif action == "blocked":
                        self.blocked(first, second)
                    elif action == "edit":
                        self.blocked(first, first)
                        self.save(first)
                    else:
                        extra = 0 if action == "fit" else rng.randint(1, 256)
                        self.boundary(first, second, extra)

    def test_first_blocked_write_preserves_signature(self):
        self.start_stream(encoding="utf-8-sig")
        filler = self.fill()
        self.assertEqual(self.read_status("ochre"), (1, filler, ""))
        # No signature reached the pipe. The first delivered line still needs it.
        self.success("blue", codecs.BOM_UTF8)
        self.success("blue")

    def start_paired_stream(self):
        # A notebook can expose both ends of the pipe through one text stream.
        pair = io.BufferedRWPair(self.reader, self.raw)
        self.out = io.TextIOWrapper(pair, encoding="utf-8")
        self.addCleanup(self.out.close)
        self.settings = self.stream_settings()

    def test_blocked_paired_stream(self):
        self.start_paired_stream()
        self.blocked("ochre", "blue")

    def test_partial_paired_stream(self):
        self.start_paired_stream()
        self.boundary("ochre", "blue", 0)
        self.boundary("ochre", "blue", 37)
