"""Registration must not overwrite ambiguous state."""

import json
import subprocess

from test_wake_serve import WakeCase
from wake.errors import StoreError
from wake.store import Store


class DuplicateFields(WakeCase):
    def setUp(self):
        super().setUp()
        self.root.mkdir()
        self.path = self.root / "state.json"
        self.register = ["register", "owl", "--wake", "command", "--argv", '["/fake"]']
        self.events = [{"at": "2030-01-01T00:00:00Z", "kind": "sent",
                        "request": "r-0000000001", "bot": "fox", "detail": None}]
        self.state = json.dumps({"bots": {}, "requests": [], "events": self.events})

    def test_duplicate_events_prevents_registration(self):
        original = (self.state[:-1] + ',"events":[]}').encode()
        self.path.write_bytes(original)
        result = subprocess.run(self.cli + self.register, **self.options,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaises(StoreError):
            with Store(self.root).transaction():
                self.fail("duplicate events accepted")

    def test_registration_preserves_events(self):
        self.path.write_text(self.state, encoding="utf-8")
        self.assertTrue(self.wake(*self.register)["ok"])
        saved = json.loads(self.path.read_bytes())
        self.assertIn("owl", saved["bots"])
        self.assertEqual(saved["events"], self.events)

    def test_registration_preserves_deep_valid_state(self):
        depth = 986
        extra = '{"a":' * depth + '0' + '}' * depth
        self.path.write_text(self.state[:-1] + ',"extra":' + extra + '}', encoding="utf-8")
        self.assertTrue(self.wake(*self.register)["ok"])
        # Avoid decoding the deep object under unittest's extra stack frames.
        saved = self.path.read_text(encoding="utf-8")
        serialized = '{"a": ' * depth + '0' + '}' * depth
        self.assertIn(serialized, saved)
        state = json.loads(saved.replace(serialized, '0'))
        self.assertIn("owl", state["bots"])
        self.assertEqual(state["events"], self.events)
