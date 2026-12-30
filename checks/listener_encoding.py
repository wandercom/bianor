"""Exercise listener batch serialization through the CLI."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ListenerEncoding(unittest.TestCase):
    def test_retry_mixed_batch_after_correcting_body(self):
        cli = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
        with tempfile.TemporaryDirectory() as root:
            def run(*args, code=0):
                result = subprocess.run(
                    [sys.executable, "-B", str(cli), "--root", root, *args],
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stderr)
                return result

            for bot in ("a", "b"):
                run("register", bot, "--wake", "listener")
            for body in (b"bad\xff", "good"):
                run("send", "--from", "a", "--to", "b", "--subject", "hi", "--body", body)

            state = Path(root) / "state.json"
            before = json.loads(state.read_bytes())
            wait = ("wait", "b", "--timeout", "1")
            failed = run(*wait, code=1)
            self.assertIn(b"UnicodeEncodeError", failed.stderr)
            self.assertEqual(failed.stdout, b"")
            self.assertEqual(json.loads(state.read_bytes()), before)

            # Repair only the malformed body in this isolated store.
            before["requests"][0]["body"] = "café 東京"
            state.write_text(json.dumps(before), encoding="utf-8")
            output = run(*wait).stdout
            self.assertIn("café 東京".encode("utf-8"), output)
            self.assertIn(b"good", output)
            run(*wait, code=3)


if __name__ == "__main__":
    unittest.main()
