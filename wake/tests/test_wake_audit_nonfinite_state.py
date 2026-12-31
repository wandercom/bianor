"""Audit must not publish a partial stream when a root has a non-finite number."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wake import audit, clock, commands
from wake.store import Store


START, END = "2030-04-03T10:00:00Z", "2030-04-03T10:05:00Z"
SUBJECT, BODY = "Private subject about NaN", "Private message body"


class AuditNonfiniteState(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        roots = {name: str(home / name) for name in ("east", "west")}
        with patch.object(clock, "now", return_value=clock.parse(START)):
            for root in roots.values():
                store = Store(root)
                commands.register(store, "receiver", "listener", None)
                sent = commands.send(store, "sender", ["receiver"], SUBJECT, BODY, 60, None)
                self.assertTrue(sent["ok"], sent)
        self.states = {name: Path(root) / "state.json" for name, root in roots.items()}
        self.settings = home / "audit.json"
        self.settings.touch(mode=0o600)
        self.settings.write_text(json.dumps({
            "schema": audit.SETTINGS_SCHEMA, "roots": roots, "runs_as": None,
            "admins": [], "readers": ["reader"], "looks": str(home / "looks.jsonl"),
        }), encoding="utf-8")

    def query(self, *args):
        before = {path: path.read_bytes() for path in self.states.values()}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(audit, "account", return_value="reader"):
            code = audit.main(["--settings", str(self.settings), *args, START, END], out, err)
        for path, original in before.items():
            self.assertEqual(path.read_bytes(), original)
        return code, out.getvalue(), err.getvalue()

    def test_nonfinite_attempts_in_second_root(self):
        path = self.states["west"]
        valid = path.read_bytes()
        self.assertEqual(valid.count(b'"attempts": 0'), 1)
        for token in (b"NaN", b"Infinity", b"-Infinity", b"1e999"):
            path.write_bytes(valid.replace(b'"attempts": 0', b'"attempts": ' + token))
            for command, expected in ((("feed",), (1, "")), (("count", "sent"), (0, "null\n"))):
                with self.subTest(token=token, command=command):
                    code, out, err = self.query(*command)
                    self.assertEqual((code, out), expected)
                    message = json.loads(err)["message"]
                    self.assertIn("root west", message)
                    self.assertIn("non-finite", message)
                    self.assertNotIn(SUBJECT, err)
                    self.assertNotIn(BODY, err)

    def test_nan_in_subject_is_text(self):
        code, out, err = self.query("feed")
        self.assertEqual((code, err), (0, ""))
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([(row["place"], row["kind"], row["at"]) for row in rows],
                         [("east", "sent", START), ("west", "sent", START)])
        self.assertEqual(self.query("count", "sent"), (0, "2\n", ""))
