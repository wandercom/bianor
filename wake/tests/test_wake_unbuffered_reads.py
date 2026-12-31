"""A successful unbuffered read must deliver the whole JSON line."""
import codecs
import fcntl
import io
import json
import os
from pathlib import Path
import random
import runpy
import select
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from typing import NamedTuple, Optional
from unittest.mock import patch

from wake import clock, lifecycle, text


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
        # The launcher's env python3 must use this interpreter even when its
        # installation only supplies a versioned executable.
        (self.home / "python3").symlink_to(sys.executable)
        self.env = dict(PATH=home.name + os.pathsep + os.defpath,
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

    def run_launcher(self, argv):
        with patch.object(sys, "argv", argv), patch.object(sys, "path", sys.path[:]), \
                redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stopped:
            runpy.run_path(CLI, run_name="__main__")
        return stopped.exception.code, err.getvalue()

    def read_pipe(self, fixture, args, replay):
        argv = [CLI, "--root", str(fixture.root), *args]
        if replay:
            original_write = sys.stdout.buffer.write
            code, stderr = self.run_launcher(argv)
            self.assertEqual(sys.stdout.buffer.write, original_write)
        else:
            child = self.execute(argv, self.writer)
            code, stderr = child.returncode, child.stderr.decode()
        # BrokenPipeError is handled silently. An internal error can also exit 1.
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
        self.assertEqual(code, 1, f"wrote {len(output) - len(filler)} of {len(failed.line)} bytes")

    def pending_wait(self):
        cli = [CLI, "--root", str(self.home)]
        body = self.home / "body"
        body.write_text("x" * self.capacity + "é", encoding="utf-8")
        for args in (["register", "luna", "--wake", "listener"],
                     ["send", "--from", "author", "--to", "luna", "--subject", "lunar",
                      "--body", "@" + str(body)]):
            child = self.execute(cli + args, subprocess.PIPE)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertTrue(json.loads(child.stdout)["ok"])

        request, = json.loads((self.home / "state.json").read_bytes())["requests"]
        expected = text.render(request, "luna", clock.parse(NOW), CLI, str(self.home))
        return cli + ["wait", "luna", "--timeout", "0"], expected.encode("utf-8")

    def test_wait_stalls_after_short_write(self):
        argv, expected = self.pending_wait()
        child = self.execute(argv, self.writer)
        self.assertEqual(child.returncode, 1, child.stderr)
        # A short first write is progress. The retry finds the pipe full.
        self.assertTrue(child.stderr, "wait stopped at the first short write")
        self.assertIn("listener output made no progress", json.loads(child.stderr)["message"])
        prefix = self.reader.read() or b""
        self.assertGreater(len(prefix), 0)
        self.assertLess(len(prefix), len(expected))
        self.assertTrue(expected.startswith(prefix))
        self.assertEqual(fcntl.fcntl(self.writer, fcntl.F_GETFL), self.flags)

    def test_wait_retries_short_write(self):
        argv, expected = self.pending_wait()
        chunks = []
        reader = self.reader

        class DrainingPipe(io.FileIO):
            def write(self, data):
                # Free space between real writes without racing a reader thread.
                written = super().write(data)
                chunks.append(reader.read())
                return written

        raw = DrainingPipe(self.writer.fileno(), "wb", closefd=False)
        with io.TextIOWrapper(raw, write_through=True) as out, redirect_stdout(out), \
                patch.dict(os.environ, self.env, clear=True):
            code, stderr = self.run_launcher(argv)
        self.assertEqual((code, stderr), (0, ""))
        self.assertGreater(len(chunks), 1)
        self.assertEqual(b"".join(chunks), expected)
        self.assertEqual(fcntl.fcntl(self.writer, fcntl.F_GETFL), self.flags)
        state = json.loads((self.home / "state.json").read_bytes())
        self.assertEqual(state["requests"][0]["state"], "delivered")

    def test_empty_root(self):
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "utf-32", "ascii", "iso2022_jp", "idna"):
            with self.subTest(encoding=encoding):
                root = self.home / encoding
                root.mkdir(mode=0o700)
                self.env["PYTHONIOENCODING"] = encoding
                ordinary = self.execute([CLI, "--root", self.home, "status"], subprocess.PIPE)
                self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
                self.assertEqual(ordinary.stdout.decode(encoding), STATUS.decode())
                empty = Fixture(root, None, ordinary.stdout)
                self.exercise(("status",), empty, empty)

    def test_buffered_stdout_also_finishes_status(self):
        # Buffering bytes below the encoder doesn't release its pending text.
        del self.env["PYTHONUNBUFFERED"]
        self.env["PYTHONIOENCODING"] = "idna"
        empty = Fixture(self.home, None, STATUS)
        self.exercise(("status",), empty, empty)

    def test_buffered_encoder_finishes_log(self):
        # The fractional timestamp and dotted bot keep every IDNA label short
        # enough to encode, but the last label is held until finalization.
        self.env["BIANOR_WAKE_NOW"] = "2030-01-01T00:00:00.125Z"
        cli = [CLI, "--root", self.home]
        for args in (["register", "a.b", "--wake", "listener"],
                     ["send", "--from", "author", "--to", "a.b",
                      "--subject", "lunar", "--body", "review"]):
            child = self.execute(cli + args, subprocess.PIPE)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertTrue(json.loads(child.stdout)["ok"])

        state = (self.home / "state.json").read_bytes()
        event, = json.loads(state)["events"]
        line = json.dumps({"ok": True, "events": [event]}) + "\n"
        self.assertEqual(line.encode("idna"), line.encode("ascii"))
        fixture = Fixture(self.home, state, line.encode("ascii"))
        self.env["PYTHONIOENCODING"] = "idna"
        for args in (("log",), ("log", event["request"])):
            with self.subTest(args=args):
                filler = self.fill()
                self.assertEqual(self.read_pipe(fixture, args, False), (1, filler))
                self.assertEqual(self.read_pipe(fixture, args, False), (0, fixture.line))

    def test_unencodable_log_fails_before_writing(self):
        args = ("log",)
        _, fixture = self.cases[0, args]
        with self.assertRaises(UnicodeError):
            fixture.line.decode("ascii").encode("idna")
        for encoding in ("idna", "undefined"):
            with self.subTest(encoding=encoding):
                self.env["PYTHONIOENCODING"] = encoding
                self.assertEqual(self.read_pipe(fixture, args, False), (1, b""))
        self.env["PYTHONIOENCODING"] = "utf-8"
        self.assertEqual(self.read_pipe(fixture, args, False), (0, fixture.line))

    def test_stdout_becomes_nonblocking_while_waiting_for_lock(self):
        root = self.home / "locked"
        root.mkdir(mode=0o700)
        # Signal the real flock call on a separate pipe so neither CLI stream
        # is used for synchronization and there is no startup sleep to guess.
        observe_lock = """
import os, runpy, sys
ready_fd = int(sys.argv[1])
def notify(event, args):
    if event == "fcntl.flock":
        os.write(ready_fd, b"L")
sys.addaudithook(notify)
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        with (root / "lock").open("w") as held, ExitStack() as children:
            fcntl.flock(held, fcntl.LOCK_EX)
            ready, notify = os.pipe()
            children.callback(os.close, ready)
            children.callback(os.close, notify)

            def start_status():
                child = children.enter_context(subprocess.Popen(
                    [sys.executable, "-B", "-c", observe_lock, str(notify),
                     CLI, "--root", root, "status"],
                    cwd=self.home, env=self.env, pass_fds=(notify,),
                    stdin=subprocess.DEVNULL, stdout=self.writer, stderr=subprocess.PIPE))
                children.callback(child.kill)
                self.assertTrue(select.select([ready], [], [], 5)[0], "no lock attempt")
                self.assertEqual(os.read(ready, 1), b"L")
                return child

            os.set_blocking(self.writer.fileno(), True)
            first = start_status()
            # A duplicate shares the file status flags, as in asyncio.connect_write_pipe.
            with os.fdopen(os.dup(self.writer.fileno()), "wb", buffering=0) as duplicate:
                self.assertTrue(os.get_blocking(duplicate.fileno()))
                os.set_blocking(duplicate.fileno(), False)
            filler = self.fill()
            second = start_status()
            fcntl.flock(held, fcntl.LOCK_UN)
            for child in (first, second):
                self.assertEqual(child.communicate(timeout=5)[1], b"")

        self.assertEqual(self.reader.read(), filler)
        self.assertEqual(fcntl.fcntl(self.writer, fcntl.F_GETFL), self.flags)
        self.assertFalse((root / "state.json").exists())
        retry = self.read_pipe(Fixture(root, None, STATUS), ("status",), replay=False)
        self.assertEqual(retry, (0, STATUS))
        self.assertEqual((first.returncode, second.returncode), (1, 1))

    def test_executable(self):
        for (size, args), pair in self.cases.items():
            with self.subTest(size=size, args=args):
                self.exercise(args, *pair)

    def test_seeded_reads(self):
        self.run_replay("replay")

    def test_shared_stdout_keeps_one_bom(self):
        self.env["PYTHONIOENCODING"] = "utf-8-sig"
        self.run_replay("replay_shared_stdout")

    def run_replay(self, method):
        # Bound the entire replay in one unbuffered interpreter, even if a write hangs.
        child = subprocess.run(
            [sys.executable, "-B", "-m", "unittest",
             f"wake.tests.test_wake_unbuffered_reads.UnbufferedReads.{method}"],
            env=self.env, cwd=REPO, capture_output=True, timeout=20)
        self.assertEqual(child.returncode, 0, child.stderr.decode()[:2000])

    def replay_shared_stdout(self):
        os.dup2(self.writer.fileno(), sys.stdout.fileno())
        prefix = codecs.BOM_UTF8
        for size in SIZES:
            # A second BOM corrupts the JSON stream and overflows an exact-fit log.
            for step, command in enumerate(("status", "status", "log")):
                with self.subTest(size=size, step=step, command=command):
                    args = (command,)
                    _, control = self.cases[size, args]
                    code, line = self.read_pipe(control, args, replay=True)
                    self.assertEqual(code, 0)
                    self.assertEqual(line, prefix + control.line)
                prefix = b""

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
