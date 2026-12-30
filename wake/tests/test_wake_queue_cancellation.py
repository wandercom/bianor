"""Cancellation of local fake queue invocations."""
import fcntl
import os
import signal
import subprocess
import time
from unittest.mock import patch

from wake import runner
from test_wake_serve import REPO, WakeCase

ARGV = [str(REPO / "wake/adapters/codex-queue"), "--thread", "demo"]
FAKE = """#!/usr/bin/env python3
import fcntl, os, sys, time
from pathlib import Path

if '--help' in sys.argv:
    sys.exit(0)
mode = sys.argv[-1]
home = Path(__file__).parent
if mode == 'slow':
    if os.fork():
        time.sleep(29)
        sys.exit(0)
    time.sleep(27)
else:
    if mode in ('intermediate', 'redirected', 'closed') and os.fork():
        os.wait()
        time.sleep(5)
        sys.exit(0)
    parent = os.getpid()
    if os.fork():
        sys.exit(0)
    os.setsid()
    while os.getppid() == parent:
        time.sleep(.01)
    if mode in ('redirected', 'closed'):
        with open(os.devnull, 'w') as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    if mode == 'closed':
        os.closerange(3, os.sysconf('SC_OPEN_MAX'))
    lock = (home / 'lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    (home / 'ready').touch()
    time.sleep(2)
(home / 'sent').touch()
"""


class Cancellation(WakeCase):
    def setUp(self):
        super().setUp()
        fake = self.home / "codex"
        fake.write_text(FAKE)
        fake.chmod(0o700)
        env = self.options["env"]
        env["PATH"] = str(self.home) + os.pathsep + env["PATH"]

    def cancel(self, mode):
        with subprocess.Popen(ARGV, stdin=subprocess.PIPE, **self.options) as proc:
            proc.stdin.write(mode.encode())
            proc.stdin.close()
            deadline = time.monotonic() + 5
            while not (self.home / "ready").exists():
                self.assertIsNone(proc.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            proc.terminate()
            status = proc.wait(timeout=5)
            with (self.home / "lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(status, -signal.SIGTERM)
        time.sleep(3)
        self.assertFalse((self.home / "sent").exists())

    def test_direct_orphan(self):
        self.cancel("direct")

    def test_intermediate_orphan(self):
        self.cancel("intermediate")

    def test_redirected_orphan(self):
        self.cancel("redirected")

    def test_orphan_without_inherited_descriptors(self):
        self.cancel("closed")

    def test_timeout(self):
        with patch.dict(os.environ, self.options["env"], clear=True):
            result = runner.run(ARGV, "slow", "demo", ARGV[0], str(self.home))
        self.assertEqual(result, (False, "exit status 1: codex-queue: codex timed out"))
        time.sleep(3)
        self.assertFalse((self.home / "sent").exists())
