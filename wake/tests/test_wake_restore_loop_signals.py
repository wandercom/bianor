"""A caller can keep using the CLI after the serve or carry loop returns."""
import io
import signal
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from wake import cli, serve


def invoke(signum):
    signal.getsignal(signum)(signum, None)


class LoopSignals(unittest.TestCase):
    def setUp(self):
        self.handlers = {signal.SIGTERM: Mock(), signal.SIGINT: signal.default_int_handler}
        for signum, handler in self.handlers.items():
            previous = signal.signal(signum, handler)
            self.addCleanup(signal.signal, signum, previous)

    def check_loop(self, step, status, out=None):
        if out is None:
            out = io.StringIO()
        with patch("wake.serve.time.sleep", side_effect=AssertionError("loop did not stop")):
            self.assertEqual(serve.loop(1, out, step), status)
        for signum, handler in self.handlers.items():
            with self.subTest(signum=signum):
                self.assertIs(signal.getsignal(signum), handler)

    def test_ctrl_c_interrupts_wait_after_sigterm(self):
        def step(stop):
            invoke(signal.SIGTERM)

        self.check_loop(step, 0)
        with tempfile.TemporaryDirectory() as root, redirect_stdout(io.TextIOWrapper(io.BytesIO())):
            args = ["--root", root]
            self.assertEqual(cli.main(args + ["register", "A", "--wake", "listener"]), 0)
            with patch("wake.delivery.time") as clock:
                clock.monotonic.side_effect = [0, 0, 1]
                clock.sleep.side_effect = lambda delay: invoke(signal.SIGINT)
                self.assertEqual(cli.main(args + ["wait", "A", "--timeout", "1"]), 130)
                clock.sleep.assert_called_once()

    def test_first_signal_sets_exit_status(self):
        def step(stop):
            invoke(signal.SIGINT)
            invoke(signal.SIGTERM)

        self.check_loop(step, 130)

    def test_broken_report_restores_handlers(self):
        out = Mock()
        out.write.side_effect = BrokenPipeError
        self.check_loop(lambda stop: {"ok": True}, 1, out)
