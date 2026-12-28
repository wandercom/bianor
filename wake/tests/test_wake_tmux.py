"""wake-real §2, tmux-type and composition decisions. Real private tmux, raw PTYs."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from test_wake_serve import BODY, HEADER, REPO, WakeCase

ADAPTER = str(REPO / "wake/adapters/tmux-type")
TMUX = shutil.which("tmux")
OPEN, CLOSE = b"\x1b[200~", b"\x1b[201~"
FENCE = b"END-OF-OBSERVATION"

RECORDER = r"""
import os, sys, tty
tty.setraw(0)
with open(sys.argv[1], 'wb', buffering=0) as stream:
    if sys.argv[2] == 'bracketed':
        os.write(1, b'\x1b[?2004hPASTE-READY')
    open(sys.argv[1] + '.ready', 'w').close()
    while True:
        chunk = os.read(0, 65536)
        if not chunk:
            break
        stream.write(chunk)
"""


def until(observe, description):
    deadline = time.monotonic() + 5
    while True:
        if observe():
            return
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for " + description)
        threading.Event().wait(0.01)


def command(socket, target):
    return [ADAPTER, "--socket", socket, "--target", target]


class WithoutTmux(WakeCase):
    def test_missing_binary(self):
        """A machine with Python but no tmux must return a diagnosed delivery failure."""
        (self.home / "python3").symlink_to(sys.executable)
        self.options["env"]["PATH"] = str(self.home)
        p = subprocess.run(command(str(self.home / "sock"), "%0"), **self.options,
                           input=b"review", capture_output=True, timeout=10)
        self.assertEqual(p.returncode, 1)
        self.assertTrue(p.stderr.strip())


@unittest.skipUnless(TMUX, "requires tmux for private PTY observations")
class Panes(WakeCase):
    def setUp(self):
        super().setUp()
        # Keep Unix socket addresses short even on systems with long TMPDIRs.
        private = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(private.cleanup)
        e = self.options["env"]
        e.update(TMUX_TMPDIR=private.name, SHELL="/bin/sh", TERM="xterm-256color",
                 PATH=str(Path(TMUX).parent) + os.pathsep + e["PATH"])
        self.name = "review"
        self.client = [TMUX, "-L", self.name]
        server = subprocess.Popen(self.client + ["-f", "/dev/null", "-D"], **self.options,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.addCleanup(self.shutdown, server)
        until(lambda: self.tmux("list-sessions", check=False).returncode == 0,
              "private tmux server")
        self.files = {}
        self.first = self.pane("new-session")
        self.socket = self.tmux("display-message", "-p", "#{socket_path}").stdout.decode().strip()

    def shutdown(self, server):
        try:
            self.tmux("kill-server", check=False)
            server.wait(timeout=5)
        finally:
            if server.poll() is None:
                server.kill()
                server.wait()

    def tmux(self, *args, data=b"", check=True):
        return subprocess.run(self.client + list(args), **self.options, capture_output=True,
                              input=data, timeout=5, check=check)

    def pane(self, action, mode="bracketed"):
        path = self.home / str(len(self.files))
        args = ["-s", "reviewer"] if action == "new-session" else ["-t", self.first]
        pane = self.tmux(action, "-d", "-P", "-F", "#{pane_id}", *args,
                         sys.executable, "-c", RECORDER, str(path), mode).stdout.decode().strip()
        self.files[pane] = path
        until(Path(str(path) + ".ready").exists, f"ready marker for {pane}")
        if mode == "bracketed":
            # tmux parses the mode escape before drawing the following marker.
            until(lambda: b"PASTE-READY" in self.tmux("capture-pane", "-p", "-t", pane).stdout,
                  f"tmux bracketed paste for {pane}")
        return pane

    def received(self, pane):
        # A sentinel behind all prior input proves even an empty observation is complete.
        path = self.files[pane]
        self.tmux("send-keys", "-t", pane, "-l", FENCE.decode())
        until(lambda: path.read_bytes().endswith(FENCE), f"input fence on {pane}")
        return path.read_bytes()[:-len(FENCE)]

    def buffers_empty(self):
        self.assertEqual(self.tmux("list-buffers").stdout, b"")

    def invoke(self, argv, data=b"review", code=0):
        p = subprocess.run(argv, **self.options, input=data, capture_output=True, timeout=10)
        self.assertEqual(p.returncode, code, p.stderr)
        if code:
            self.assertTrue(p.stderr.strip())

    def test_paste(self):
        """ESC breakout, leaked controls, split pastes, extra Enter or residual buffer fail."""
        raw = "π\t\0\x1b[201~\r\nnext\x7f\x85\nlast".encode()
        self.invoke(command(self.socket, self.first), raw)
        actual = self.received(self.first)
        self.assertEqual(actual.replace(b"\n", b"\r")[:-1],
                         OPEN + "π[201~\rnext\rlast".encode() + CLOSE)
        self.assertEqual(actual[-1:], b"\r")
        self.buffers_empty()

    def test_plain(self):
        """Dropping plain input or sending it to the default pane instead of index 1 fails."""
        other = self.pane("split-window", "plain")
        self.invoke(command(self.name, "reviewer:0.1"), b"one two")
        self.assertEqual(self.received(other).replace(b"\n", b"\r"), b"one two\r")
        self.assertEqual(self.received(self.first), b"")
        self.buffers_empty()

    def wait_flag(self, pane, flag, value):
        until(lambda: self.tmux("display-message", "-p", "-t", pane, flag).stdout.strip() == value,
              f"{pane} {flag} = {value!r}")

    def test_copy_mode(self):
        """Claiming delivery when scroll-back consumes Enter or leaking paste bytes fails."""
        self.tmux("copy-mode", "-t", self.first)
        self.wait_flag(self.first, "#{pane_in_mode}", b"1")
        self.invoke(command(self.socket, self.first), code=1)
        self.buffers_empty()
        self.tmux("send-keys", "-t", self.first, "-X", "cancel")
        self.wait_flag(self.first, "#{pane_in_mode}", b"0")
        self.assertEqual(self.received(self.first), b"")

    def dead_pane(self):
        self.tmux("set-option", "-g", "remain-on-exit", "on")
        dead = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", self.first,
                         sys.executable, "-c", "pass").stdout.decode().strip()
        self.wait_flag(dead, "#{pane_dead}", b"1")
        return dead

    def test_dead_pane(self):
        """Reporting success for an exited program or typing into its live neighbor fails."""
        self.invoke(command(self.socket, self.dead_pane()), code=1)
        self.buffers_empty()
        self.assertEqual(self.received(self.first), b"")

    def test_refusals(self):
        """Prefix, glob, absent socket or missing coordinates must never type anywhere."""
        other = self.pane("split-window")
        for target in ["rev:0.0", "rev*:0.0", "gone:0.0", "reviewer:8.0",
                       "reviewer:0.9", "%9999"]:
            with self.subTest(target=target):
                self.invoke(command(self.socket, target), code=1)
        self.invoke(command(str(self.home / "missing"), self.first), code=1)
        for pane in [self.first, other]:
            self.assertEqual(self.received(pane), b"")
        self.buffers_empty()

    def test_invalid(self):
        """Malformed arguments and blank requests must not inject even a single Enter."""
        valid = command(self.socket, self.first)
        for args in [valid[:3], [ADAPTER, "--target", self.first], valid[:-1],
                     valid + ["--bogus"], [ADAPTER, "--target", self.first, "--socket"]]:
            with self.subTest(args=args):
                self.invoke(args, code=2)
        for data in [b"", b" \t\n"]:
            self.invoke(valid, data, 1)
        self.assertEqual(self.received(self.first), b"")
        self.buffers_empty()

    def test_simultaneous(self):
        """Overlapping adapter launches must not swap, lose or duplicate either paste."""
        other = self.pane("split-window")
        gate = threading.Barrier(2, timeout=5)
        def submit(pane):
            with subprocess.Popen(command(self.name, pane), **self.options,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as p:
                try:
                    gate.wait()  # Both programs started before either stdin is released.
                    _, err = p.communicate(pane.encode() * 400, timeout=10)
                    self.assertEqual(p.returncode, 0, err)
                finally:
                    if p.poll() is None:
                        p.kill()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(submit, self.files))
        for pane in [self.first, other]:
            self.assertEqual(self.received(pane), OPEN + pane.encode() * 400 + CLOSE + b"\r")
        self.buffers_empty()

    def test_registered_delivery(self):
        """A delivered log without the rendered request and non-approval header fails."""
        request = self.send(command(self.socket, self.first))
        self.start("--every", "0.2")
        self.change(request, True, [("delivered", "A")])
        self.stop(request)
        raw = self.received(self.first)
        self.assertTrue(raw.startswith(OPEN) and raw.endswith(CLOSE + b"\r"), raw)
        block = raw[len(OPEN):-len(CLOSE)-1].decode().replace("\r", "\n")
        self.assertEqual(block.splitlines()[0], HEADER)
        self.assertIn("Request: " + request, block)
        self.assertIn(BODY, block)

    def test_registered_failure(self):
        """A nonexistent pane falsely marked delivered or never handed on fails."""
        request = self.send(command(self.socket, "%9999"), backup=True)
        self.failures(request)
        self.assertEqual(self.received(self.first), b"")
        self.buffers_empty()
