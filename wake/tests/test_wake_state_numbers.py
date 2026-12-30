"""Local state must contain only finite JSON numbers."""
import json
import subprocess

from test_wake_serve import WakeCase
from wake.errors import StoreError
from wake.store import Store, peek_node


class StateNumbers(WakeCase):
    def setUp(self):
        super().setUp()
        self.root.mkdir()
        self.path = self.root / "state.json"
        self.register = ["register", "alpha", "--wake", "listener"]

    def write_number(self, number):
        original = b'{"bots":{},"requests":[],"events":[],"extra":' + number + b'}'
        self.path.write_bytes(original)
        return original

    def test_registration_rejects_nonfinite_numbers(self):
        for number in (b"1e400", b"-1e400", b"NaN", b"Infinity", b"-Infinity"):
            with self.subTest(number=number):
                original = self.write_number(number)
                result = subprocess.run(self.cli + self.register, **self.options,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(self.path.read_bytes(), original)

    def test_registration_preserves_finite_number(self):
        self.write_number(b"1e4")
        self.assertTrue(self.wake(*self.register)["ok"])
        saved = json.loads(self.path.read_bytes(), parse_constant=self.fail)
        self.assertIn("alpha", saved["bots"])
        self.assertEqual(saved["extra"], 10000)

    def test_peek_rejects_nested_overflow(self):
        self.path.write_bytes(b'{"node":"east","extra":[1e400]}')
        self.assertIsNone(peek_node(self.root))

    def test_save_rejects_nonfinite_numbers(self):
        original = self.write_number(b"1e4")
        for number in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(number=number):
                with self.assertRaises(StoreError):
                    with Store(self.root).transaction() as data:
                        data["extra"] = number
                self.assertEqual(self.path.read_bytes(), original)
