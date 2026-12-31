"""A successful unbuffered read must deliver the whole JSON line."""
import fcntl
import io
import json
import os
from pathlib import Path
import random
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from typing import NamedTuple, Optional
from unittest.mock import patch

from wake import clock, lifecycle


REPO = Path(__file__).resolve().parents[2]
CLI = str(REPO / "bin" / "bianor-wake")
NOW = "2030-01-01T00:00:00Z"
RID = "r-0123456789"
SIZES = (0, 4096)
STATUS = b'{"ok": true, "open": [], "needs_person": []}\n'


class Fixture(NamedTuple):
    root: Path
    state: Optional[bytes]
    line: bytes


class UnbufferedReads(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.env = dict(PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
                        HOME=home.name, TMPDIR=home.name, BIANOR_WAKE_NOW=NOW,
                        PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1",
                        PYTHONNOUSERSITE="1", PYTHONUTF8="1")
        reader, writer = os.pipe()
        self.reader = os.fdopen(reader, "rb", buffering=0)
        self.writer = os.fdopen(writer, "wb", buffering=0)
        self.addCleanup(self.reader.close)
        self.addCleanup(self.writer.close)
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)
        filler = self.fill()
        self.assertEqual(self.reader.read(), filler)
        self.flags = fcntl.fcntl(writer, fcntl.F_GETFL)
        self.capacity = len(filler)
        self.cases = {}
        for size in SIZES:
            self.make_fixtures(size)

    def fill(self):
        # FileIO returns None on EAGAIN. Probe any remaining tail one byte at a time.
        self.assertFalse(os.get_blocking(self.writer.fileno()))
        total = 0
        for chunk in (b"#" * 65536, b"#"):
            while (written := self.writer.write(chunk)):
                total += written
        return b"#" * total

    def make_fixtures(self, size):
        state = dict(description="d" * size, bots={}, requests=[], events=[])

        def save(label, line):
            root = self.home / f"{label}-{size}"
            root.mkdir(mode=0o700)
            data = json.dumps(state).encode()
            path = root / "state.json"
            path.touch(mode=0o600)
            path.write_bytes(data)
            return Fixture(root, data, line)

        empty = save("empty", STATUS)
        self.cases[size, ("status",)] = empty, empty
        now = clock.parse(NOW)
        request, events = lifecycle.new_request(
            RID, "key", "author", ["luna"], "lunar", "review", 300, None, now)
        events.extend(lifecycle.ack(request, "luna", now)[1])
        events.extend(lifecycle.done(request, "luna", "x", now)[1])
        state.update(bots={"luna": {"wake": "listener", "argv": None}},
                     requests=[request], events=events)

        def line(command, result):
            request["result"] = events[-1]["detail"] = result
            reply = ({"ok": True, "events": events} if command == "log" else
                     {"ok": True, "request": lifecycle.view(request)})
            return (json.dumps(reply) + "\n").encode()

        # A 65536-byte pipe fits 65187 x's in the log. The escaped accent adds six bytes.
        for command in ("log", "status"):
            text = "x" * (self.capacity - len(line(command, "")))
            fit = save(command + "-fit", line(command, text))
            over = save(command + "-over", line(command, text + "é"))
            self.assertEqual(len(fit.line), self.capacity)
            self.assertEqual(len(over.line), self.capacity + 6)
            self.cases[size, (command, RID)] = over, fit
        self.cases[size, ("log",)] = self.cases[size, ("log", RID)]

    def execute(self, argv, stdout):
        return subprocess.run(argv, env=self.env, cwd=self.home, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=subprocess.PIPE, timeout=5)

    def read_pipe(self, fixture, args, replay):
        argv = [CLI, "--root", str(fixture.root), *args]
        if replay:
            with patch.object(sys, "argv", argv), patch.object(sys, "path", sys.path[:]), \
                    redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stopped:
                runpy.run_path(CLI, run_name="__main__")
            code, stderr = stopped.exception.code, err.getvalue()
        else:
            child = self.execute(argv, self.writer)
            code, stderr = child.returncode, child.stderr.decode()
        self.assertNotIn("Traceback", stderr)
        if code == 0:
            self.assertEqual(stderr, "")
        self.assertEqual(fcntl.fcntl(self.writer, fcntl.F_GETFL), self.flags)
        path = fixture.root / "state.json"
        self.assertEqual(path.read_bytes() if path.exists() else None, fixture.state)
        return code, self.reader.read() or b""

    def exercise(self, args, failed, control, replay=False):
        status = args == ("status",)
        filler = self.fill() if status else b""
        code, output = self.read_pipe(failed, args, replay)
        if status:
            self.assertEqual(output, filler)
        else:
            self.assertGreater(len(output), 0)
            self.assertLess(len(output), len(failed.line))
            self.assertTrue(failed.line.startswith(output))

        # Immediately reuse the drained pipe, including an exact-fit log.
        success, line = self.read_pipe(control, args, replay)
        self.assertEqual(success, 0)
        self.assertEqual(line, control.line)
        if not status and not replay:
            root, original, expected = failed
            retry = self.execute([CLI, "--root", str(root), *args], subprocess.PIPE)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(retry.stdout, expected)
            reply = json.loads(retry.stdout)
            result = (reply["events"][-1]["detail"] if args[0] == "log" else
                      reply["request"]["result"])
            self.assertEqual(result, json.loads(original)["requests"][0]["result"])
            self.assertEqual((root / "state.json").read_bytes(), original)
        self.assertGreater(code, 0, f"wrote {len(output) - len(filler)} of {len(failed.line)} bytes")

    def test_empty_root(self):
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "utf-32", "ascii", "iso2022_jp"):
            with self.subTest(encoding=encoding):
                root = self.home / encoding
                root.mkdir(mode=0o700)
                self.env["PYTHONIOENCODING"] = encoding
                ordinary = self.execute([CLI, "--root", self.home, "status"], subprocess.PIPE)
                self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
                self.assertEqual(ordinary.stdout.decode(encoding), STATUS.decode())
                empty = Fixture(root, None, ordinary.stdout)
                self.exercise(("status",), empty, empty)

    def test_executable(self):
        for (size, args), pair in self.cases.items():
            with self.subTest(size=size, args=args):
                self.exercise(args, *pair)

    def test_seeded_reads(self):
        # Bound the entire replay in one unbuffered interpreter, even if a write hangs.
        child = subprocess.run(
            [sys.executable, "-B", "-m", "unittest",
             "wake.tests.test_wake_unbuffered_reads.UnbufferedReads.replay"],
            env=self.env, cwd=REPO, capture_output=True, timeout=20)
        self.assertEqual(child.returncode, 0, child.stderr.decode()[:2000])

    def replay(self):
        os.dup2(self.writer.fileno(), sys.stdout.fileno())
        cases = list(self.cases)
        for seed in range(10):
            rng = random.Random(seed)
            actions = cases + rng.choices(cases, k=50 - len(cases))
            rng.shuffle(actions)
            for step, (size, args) in enumerate(actions):
                with self.subTest(seed=seed, step=step, size=size, args=args):
                    self.exercise(args, *self.cases[size, args], replay=True)
