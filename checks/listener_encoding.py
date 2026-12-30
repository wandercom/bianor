"""Exercise listener batch serialization through the CLI."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"


class ListenerEncoding(unittest.TestCase):
    def test_short_writes(self):
        with patch.object(sys, "path", [str(CLI.parents[1]), *sys.path]):
            from wake.delivery import _write_all

        class ShortWriter(io.BytesIO):
            def write(self, data):
                return super().write(data[:2])

        payload = "hi 東京".encode("utf-8")
        out = ShortWriter()
        _write_all(out, payload)
        self.assertEqual(out.getvalue(), payload)
        with patch.object(out, "write", side_effect=[2, 0]):
            with self.assertRaises(OSError):
                _write_all(out, payload)

    def test_listener_pipe(self):
        self.check_listener_pipe("-Bu")

    def test_buffered_listener_pipe(self):
        self.check_listener_pipe("-B")

    def check_listener_pipe(self, flags):
        with tempfile.TemporaryDirectory() as root:
            def run(*args, code=0, stdout=subprocess.PIPE):
                result = subprocess.run(
                    [sys.executable, flags, str(CLI), "--root", root, *args],
                    stdout=stdout, stderr=subprocess.PIPE, timeout=10,
                    env=dict(os.environ, PYTHONUNBUFFERED="",
                             BIANOR_WAKE_NOW="2030-01-01T00:00:00Z"))
                self.assertEqual(result.returncode, code, result.stderr)
                return result.stdout

            for bot in ("a", "b"):
                run("register", bot, "--wake", "listener")

            def send(subject):
                run("send", "--from", "a", "--to", "b", "--subject", subject, "--body", "東京")

            wait = ("wait", "b", "--timeout", "0")
            send("hi")
            reader, writer = os.pipe()
            try:
                os.set_blocking(writer, False)
                for chunk in (b"x" * 4096, b"x"):
                    with self.assertRaises(BlockingIOError):
                        while True:
                            os.write(writer, chunk)
                run(*wait, stdout=writer, code=1)
            finally:
                os.close(writer)
                os.close(reader)
            state = json.loads((Path(root) / "state.json").read_bytes())
            self.assertEqual(state["requests"][0]["state"], "delivered")
            run(*wait, code=3)

            send("second")
            state = json.loads((Path(root) / "state.json").read_bytes())
            with patch.object(sys, "path", [str(CLI.parents[1]), *sys.path]):
                from wake import clock
                from wake.text import render
            expected = render(state["requests"][-1], "b", clock.parse("2030-01-01T00:00:00Z"),
                              str(CLI), root)
            output = run(*wait)
            self.assertIn("\n\n東京\n".encode("utf-8"), output)
            self.assertEqual(output, expected.encode("utf-8"))

    def test_retry_mixed_batch_after_correcting_body(self):
        self.check_batch((b"bad\xff", "good"))

    def test_valid_first_with_unrelated_handoff(self):
        self.check_batch(("good", b"bad\xff"), handoff=True)

    def check_batch(self, bodies, handoff=False):
        with tempfile.TemporaryDirectory() as root:
            now = "2030-01-01T00:00:00Z"

            def run(*args, code=0):
                result = subprocess.run(
                    [sys.executable, "-B", str(CLI), "--root", root, *args],
                    env=dict(os.environ, BIANOR_WAKE_NOW=now),
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stderr)
                return result

            for bot in ("a", "b"):
                run("register", bot, "--wake", "listener")
            for body in bodies:
                run("send", "--from", "a", "--to", "b", "--subject", "hi", "--body", body)

            if handoff:
                for bot in ("c", "d"):
                    run("register", bot, "--wake", "listener")
                run("send", "--from", "a", "--to", "c,d", "--subject", "other",
                    "--body", "pending", "--ack-within", "1")
                now = "2030-01-01T00:00:02Z"

            state = Path(root) / "state.json"
            before = json.loads(state.read_bytes())
            wait = ("wait", "b", "--timeout", "1")
            failed = run(*wait, code=1)
            self.assertIn(b"UnicodeEncodeError", failed.stderr)
            self.assertEqual(failed.stdout, b"")
            after = json.loads(state.read_bytes())
            if handoff:
                self.assertEqual(after["requests"][:2], before["requests"][:2])
                self.assertEqual(after["requests"][2]["holders"][-1]["bot"], "d")
                added = after["events"][len(before["events"]):]
                self.assertEqual([(e["kind"], e["bot"]) for e in added],
                                 [("timed-out", "c"), ("handed-on", "d")])
            else:
                self.assertEqual(after, before)

            # Repair only the malformed body in this isolated store.
            after["requests"][bodies.index(b"bad\xff")]["body"] = "café 東京"
            state.write_text(json.dumps(after), encoding="utf-8")
            output = run(*wait).stdout
            self.assertIn("café 東京".encode("utf-8"), output)
            self.assertIn(b"good", output)
            run(*wait, code=3)


if __name__ == "__main__":
    unittest.main()
