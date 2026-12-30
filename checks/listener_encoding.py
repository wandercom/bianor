"""Exercise listener batch serialization through the CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ListenerEncoding(unittest.TestCase):
    def test_retry_mixed_batch_after_correcting_body(self):
        self.check_batch((b"bad\xff", "good"))

    def test_valid_first_with_unrelated_handoff(self):
        self.check_batch(("good", b"bad\xff"), handoff=True)

    def check_batch(self, bodies, handoff=False):
        cli = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
        with tempfile.TemporaryDirectory() as root:
            now = "2030-01-01T00:00:00Z"

            def run(*args, code=0):
                result = subprocess.run(
                    [sys.executable, "-B", str(cli), "--root", root, *args],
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
