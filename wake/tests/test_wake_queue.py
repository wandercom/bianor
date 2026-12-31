"""wake-real §2, common adapter and codex-queue decisions. No real agent."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from test_wake_serve import REPO, WakeCase

QUEUE = str(REPO / "wake/adapters/codex-queue")
THREAD = "Review team 'β'"
TEXT = "café\x00\t\x1b[201~\r\n'quoted' $HOME \x7f\x85\u2028end"
CLEAN = "café[201~\n'quoted' $HOME \u2028end"

STAND_IN = r"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

home = Path(__file__).parent
args = sys.argv[1:]
with (home / 'calls').open('a') as out:
    print(json.dumps(args), file=out)
mode = (home / 'mode').read_text()
if args == ['--version']:
    print('codex-cli 0.179.0')
elif args[:1] != ['queue'] or mode == 'unsupported':
    print("error: unrecognized subcommand 'queue'", file=sys.stderr)
    sys.exit(2)
elif '--help' in args:
    print('Usage: codex queue --thread <THREAD> --message <TEXT>')
elif mode == 'reject':
    print('unknown thread', file=sys.stderr)
    sys.exit(9)
"""


class Queue(WakeCase):
    def setUp(self):
        super().setUp()
        self.program = self.home / "codex"
        self.program.write_text(STAND_IN)
        self.program.chmod(0o700)
        e = self.options["env"]
        e["PATH"] = str(self.home) + os.pathsep + e["PATH"]

    def invoke(self, code, mode="accept", args=("--thread", THREAD), text=TEXT):
        path = self.options["env"]["PATH"]
        expected = None if mode == "absent" else str(self.program)
        self.assertEqual(shutil.which("codex", path=path), expected,
                         "unsafe PATH: refusing to start adapter")
        (self.home / "mode").write_text(mode)
        calls = self.home / "calls"
        calls.write_text("")
        p = subprocess.run([QUEUE, *args], input=text.encode(), capture_output=True,
                           timeout=10, **self.options)
        self.assertEqual(p.returncode, code, p.stderr)
        if code:
            self.assertTrue(p.stderr.strip())
        return [json.loads(line) for line in calls.read_text().splitlines()]

    def test_queue(self):
        """Splitting, altering, duplicating or losing the submission or hiding rejection fails."""
        for mode, code in [("accept", 0), ("reject", 1)]:
            with self.subTest(mode=mode):
                calls = self.invoke(code, mode)
                messages = [a for a in calls if "--message" in a]
                self.assertEqual(len(messages), 1, calls)
                argv = messages[0]
                self.assertEqual(argv[0], "queue")
                self.assertNotIn("--help", argv)
                for flag, value in [("--thread", THREAD), ("--message", CLEAN)]:
                    self.assertEqual(argv.count(flag), 1)
                    self.assertEqual(argv[argv.index(flag) + 1], value)

    def test_unsupported(self):
        """Reporting success with no queue or sending a message in a probe fails."""
        calls = self.invoke(1, "unsupported")
        self.assertTrue(calls)
        self.assertFalse(any("--message" in a for a in calls), calls)

    def test_missing(self):
        """No executable must be a hand-over failure, not success or usage error."""
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        self.options["env"]["PATH"] = str(tools)
        self.invoke(1, "absent")

    def test_invalid(self):
        """Missing or empty thread, invalid options and blank input must never submit."""
        valid = ["--thread", THREAD]
        cases = [(2, args, TEXT) for args in
                 ([], ["--thread"], ["--thread", ""], valid + ["--bogus"])]
        for code, args, text in cases + [(1, valid, ""), (1, valid, " \t\n")]:
            with self.subTest(args=args, text=text):
                calls = self.invoke(code, args=args, text=text)
                self.assertFalse(any("--message" in a for a in calls), calls)

    def test_validation_stderr_encoding(self):
        for encoding in ("utf-16-le", "utf-16"):
            with self.subTest(encoding=encoding):
                self.check_stderr_encoding(encoding)

    def check_stderr_encoding(self, encoding):
        self.options["env"]["PYTHONIOENCODING"] = encoding
        path = self.options["env"]["PATH"]
        self.assertEqual(shutil.which("codex", path=path), str(self.program))
        for code, args, reason in [(1, ["--thread", "demo"], "nothing to queue (empty request)"),
                                   (2, [], "--thread")]:
            with self.subTest(args=args):
                p = subprocess.run([QUEUE, *args], input=b" ", capture_output=True,
                                   timeout=10, **self.options)
                self.assertFalse((self.home / "calls").exists())
                self.assertEqual(p.returncode, code, p.stderr)
                # A stream reader requires the UTF-16 BOM even on native-endian input.
                with io.TextIOWrapper(io.BytesIO(p.stderr), encoding=encoding) as reader:
                    diagnostic = reader.read()
                self.assertTrue(diagnostic.startswith("codex-queue: "), diagnostic)
                self.assertIn(reason, diagnostic)

    def test_validation_utf16_stderr_closed_pipe(self):
        self.options["env"]["PYTHONIOENCODING"] = "utf-16"
        path = self.options["env"]["PATH"]
        self.assertEqual(shutil.which("codex", path=path), str(self.program))
        for code, args in [(1, ["--thread", "demo"]), (2, [])]:
            with self.subTest(args=args):
                reader, writer = os.pipe()
                with os.fdopen(writer, "wb") as stream:
                    os.close(reader)  # Ensure the first diagnostic write fails.
                    p = subprocess.run([QUEUE, *args], input=b" ", stderr=stream,
                                       timeout=10, **self.options)
                self.assertEqual(p.returncode, code)
                self.assertFalse((self.home / "calls").exists())

    def test_validation_stderr_append(self):
        self.options["env"]["PYTHONIOENCODING"] = "utf-16"
        path = self.options["env"]["PATH"]
        self.assertEqual(shutil.which("codex", path=path), str(self.program))
        log = self.home / "error.log"
        for code, args, reason in [(1, ["--thread", "demo"], "nothing to queue (empty request)"),
                                   (2, [], "--thread")]:
            with self.subTest(args=args):
                log.write_text("previous entry\n", encoding="utf-16")
                with log.open("ab") as stream:
                    p = subprocess.run([QUEUE, *args], input=b" ", stderr=stream,
                                       timeout=10, **self.options)
                diagnostic = log.read_text(encoding="utf-16")
                self.assertEqual(p.returncode, code, diagnostic)
                self.assertFalse((self.home / "calls").exists())
                self.assertTrue(diagnostic.startswith("previous entry\ncodex-queue: "), diagnostic)
                self.assertIn(reason, diagnostic)

    def test_validation_stderr(self):
        """A failed diagnostic must not change validation status or invoke codex."""
        limited = """
import os, resource, signal, sys
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
os.execv(sys.argv[1], sys.argv[1:])
"""
        path = self.options["env"]["PATH"]
        self.assertEqual(shutil.which("codex", path=path), str(self.program))
        cases = [(1, ["--thread", "demo"], b"nothing to queue (empty request)"),
                 (2, [], b"--thread")]
        for code, args, reason in cases:
            for blocked in (False, True):
                with self.subTest(args=args, blocked=blocked):
                    prefix = [sys.executable, "-c", limited] if blocked else []
                    with (self.home / "error.log").open("w+b") as log:
                        p = subprocess.run([*prefix, QUEUE, *args], input=b" ",
                                           stderr=log, timeout=10, **self.options)
                        log.seek(0)
                        diagnostic = log.read()
                    self.assertFalse((self.home / "calls").exists())
                    self.assertEqual(p.returncode, code, diagnostic)
                    if blocked:
                        self.assertEqual(diagnostic, b"")
                    else:
                        self.assertTrue(diagnostic.startswith(b"codex-queue: "), diagnostic)
                        self.assertIn(reason, diagnostic)
