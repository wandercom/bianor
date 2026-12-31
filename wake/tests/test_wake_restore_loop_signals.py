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

    def check_caller_signals(self):
        self.assertIs(signal.getsignal(signal.SIGINT), self.handlers[signal.SIGINT])
        invoke(signal.SIGTERM)
        self.handlers[signal.SIGTERM].assert_called_once_with(signal.SIGTERM, None)
        self.assertIs(signal.getsignal(signal.SIGTERM), self.handlers[signal.SIGTERM])

    def test_carry_then_wait_without_timeout(self):
        # A third sleep exhausts the iterator, bounding a wait that swallows Ctrl-C.
        signals = iter((signal.SIGTERM, signal.SIGINT))
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as mail:
            args = ["--root", root]
            with redirect_stdout(io.TextIOWrapper(io.BytesIO())):
                self.assertEqual(cli.main(args + ["node", "alpha"]), 0)
                self.assertEqual(cli.main(args + ["register", "A", "--wake", "listener"]), 0)
                with patch("time.sleep", side_effect=lambda _: signal.raise_signal(next(signals))):
                    self.assertEqual(cli.main(args + ["carry", "--mail", mail, "--every", "1"]), 0)
                    self.assertEqual(cli.main(args + ["wait", "A"]), 130)
        self.check_caller_signals()

    def test_term_first_restores_ignored_interrupt(self):
        self.handlers[signal.SIGINT] = signal.SIG_IGN
        signal.signal(signal.SIGINT, signal.SIG_IGN)

        def step(stop):
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGINT)

        self.check_loop(step, 0)

    def test_ctrl_c_while_installing_handlers(self):
        install = signal.signal

        # Deliver Ctrl-C just after the real SIGTERM change, before setup continues.
        def interrupt_after_term(signum, handler):
            previous = install(signum, handler)
            if signum == signal.SIGTERM and handler is not self.handlers[signum]:
                signal.raise_signal(signal.SIGINT)
            return previous

        with tempfile.TemporaryDirectory() as root, patch("signal.signal", interrupt_after_term):
            with patch("wake.serve.time.sleep", side_effect=AssertionError("loop did not stop")):
                self.assertEqual(cli.main(["--root", root, "serve"]), 130)
        self.check_caller_signals()

    def test_ctrl_c_while_restoring_handlers(self):
        install = signal.signal

        # A second signal can arrive while unwinding a normal SIGTERM shutdown.
        def before_restore(signum, handler):
            if signum == signal.SIGTERM and handler is self.handlers[signum]:
                signal.raise_signal(signal.SIGINT)
            return install(signum, handler)

        def stop(_):
            if sleep.call_count > 1:
                raise AssertionError("loop did not stop")
            invoke(signal.SIGTERM)

        with tempfile.TemporaryDirectory() as root, patch("signal.signal", before_restore):
            with patch("wake.serve.time.sleep", side_effect=stop) as sleep:
                status = cli.main(["--root", root, "serve"])
        self.check_caller_signals()
        # At this boundary Ctrl-C can reach either the loop or the caller.
        self.assertIn(status, (0, 130))
