"""Check that where only reports a node from unambiguous state."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class WhereDuplicateFields(unittest.TestCase):
    def check_where(self, fields, expected):
        self.check_state(b'{"bots":{},"requests":[],"events":[],' + fields + b'}', expected)

    def check_state(self, original, expected):
        cli = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "state.json"
            state.write_bytes(original)
            result = subprocess.run(
                [sys.executable, "-B", str(cli), "--root", root, "where"],
                capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            reply = json.loads(result.stdout)
            self.assertIs(reply["ok"], True)
            self.assertEqual(reply["node"], expected)
            self.assertEqual(state.read_bytes(), original)
            self.assertFalse((Path(root) / "lock").exists())

    def test_invalid_state_shape(self):
        valid = {"bots": {}, "requests": [], "events": [], "node": "east"}
        for key, wrong_type in (("bots", []), ("requests", {}), ("events", {})):
            data = valid.copy()
            del data[key]
            with self.subTest(missing=key):
                self.check_state(json.dumps(data).encode(), None)
            data[key] = wrong_type
            with self.subTest(wrong_type=key):
                self.check_state(json.dumps(data).encode(), None)

    def test_duplicate_node(self):
        self.check_where(b'"node":"east","node":"west"', None)

    def test_duplicate_node_reversed(self):
        self.check_where(b'"node":"west","node":"east"', None)

    def test_single_node(self):
        self.check_where(b'"node":"east"', "east")

    def test_single_node_with_deep_extra(self):
        extra = b'{"a":' * 990 + b'0' + b'}' * 990
        self.check_where(b'"node":"east","extra":' + extra, "east")

    def test_nested_duplicate(self):
        self.check_where(b'"node":"east","extra":{"x":1,"x":2}', None)


if __name__ == "__main__":
    unittest.main()
