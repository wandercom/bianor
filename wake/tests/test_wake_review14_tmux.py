"""Review 14 #1–3 and #13. Observe submissions at the private pane PTY."""

from concurrent.futures import ThreadPoolExecutor
import subprocess
import threading
import unittest

import test_wake_tmux as panes
from test_wake_tmux import OPEN, CLOSE, command


@unittest.skipUnless(panes.TMUX, "requires a private tmux server")
class Submission(unittest.TestCase):
    def setUp(self):
        # Compose the recorder without collecting its existing tests a second time.
        self.p = panes.Panes()
        self.addCleanup(self.p.doCleanups)
        self.p.setUp()

    def refusal(self):
        p = self.p
        return subprocess.run(command(p.socket, p.first), **p.options, input=b"review",
                              capture_output=True, timeout=10)

    def check_refusal(self, result):
        p = self.p
        for target in p.files:
            self.assertEqual(p.received(target), b"", target)
        p.buffers_empty()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(result.stderr.strip())

    def test_synchronized(self):
        """Even a lone Enter in the neighboring pane can submit unrelated work."""
        p = self.p
        p.pane("split-window")
        p.tmux("set-window-option", "-t", p.first, "synchronize-panes", "on")
        p.wait_flag(p.first, "#{pane_synchronized}", b"1")
        result = self.refusal()
        # Keep observation fences local to their respective panes.
        p.tmux("set-window-option", "-t", p.first, "synchronize-panes", "off")
        self.check_refusal(result)

    def test_disabled(self):
        """Silent success or queued input surfacing on re-enable fails."""
        p = self.p
        p.tmux("select-pane", "-t", p.first, "-d")
        p.wait_flag(p.first, "#{pane_input_off}", b"1")
        result = self.refusal()
        p.tmux("select-pane", "-t", p.first, "-e")
        self.check_refusal(result)

    def test_same_pane(self):
        """Two pastes then two Enters, even across socket aliases, merge distinct jobs."""
        p = self.p
        messages = [f"job-{i}".encode() for i in range(6)]
        gate = threading.Barrier(len(messages), timeout=5)

        def submit(i):
            socket = p.name if i % 2 else p.socket
            with subprocess.Popen(command(socket, p.first), **p.options, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    gate.wait()  # All adapters started before any request is available.
                    _, err = proc.communicate(messages[i], timeout=15)
                    self.assertEqual(proc.returncode, 0, err)
                finally:
                    if proc.poll() is None:
                        proc.kill()

        with ThreadPoolExecutor(len(messages)) as pool:
            list(pool.map(submit, range(len(messages))))
        # Payloads contain no CR. Each Enter must terminate exactly one complete paste.
        *submitted, tail = p.received(p.first).split(b"\r")
        self.assertEqual(tail, b"")
        self.assertCountEqual(submitted, [OPEN + msg + CLOSE for msg in messages])
        p.buffers_empty()

    def test_grouped_sessions(self):
        """Two listings of one pane must neither prevent nor duplicate submission."""
        p = self.p
        p.tmux("new-session", "-d", "-s", "linked", "-t", "reviewer")
        ids = p.tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.splitlines()
        self.assertEqual(ids.count(p.first.encode()), 2)
        p.invoke(command(p.socket, p.first))
        self.assertEqual(p.received(p.first), OPEN + b"review" + CLOSE + b"\r")
        p.buffers_empty()
