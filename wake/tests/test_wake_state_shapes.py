"""Check state container types through the store and status command."""

import json
import subprocess

from test_wake_serve import WakeCase
from wake.errors import StoreError
from wake.store import Store


class StateShapes(WakeCase):
    def setUp(self):
        super().setUp()
        self.root.mkdir()
        self.path = self.root / "state.json"
        self.empty = {"bots": {}, "requests": [], "events": []}

    def test_wrong_container_types(self):
        for key, value in (("requests", {}), ("bots", []), ("events", {})):
            with self.subTest(key=key):
                original = json.dumps({**self.empty, key: value}, separators=(",", ":")).encode()
                self.path.write_bytes(original)
                result = subprocess.run(self.cli + ["status"], **self.options,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(json.loads(result.stderr)["error"], "internal")
                self.assertEqual(self.path.read_bytes(), original)
                with self.assertRaises(StoreError):
                    with Store(self.root).transaction():
                        self.fail("malformed state was loaded")

    def test_empty_state(self):
        self.path.write_text(json.dumps(self.empty), encoding="utf-8")
        self.assertEqual(self.wake("status"), {"ok": True, "open": [], "needs_person": []})
