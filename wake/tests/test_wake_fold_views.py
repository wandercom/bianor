"""Check message identity when a stored thread has no events."""
import io
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from wake import audit, clock, lifecycle


def snapshot(order, sent):
    requests, events = [], []
    for number in sorted(order):
        created = clock.parse(f"2032-02-{order.index(number) + 1:02d}T00:00:00Z")
        request, history = lifecycle.new_request(
            f"r-{number:010d}", None, "paper", ["ink"], f"Fold {number - 1}",
            f"crease-{number}", 60, None, created)
        requests.append(request)
        if sent:
            events.extend(history)
    return json.dumps(dict(node="fold", bots={}, requests=requests, events=events)).encode()


class FoldViews(unittest.TestCase):
    @patch.object(audit, "account", return_value="scribe")
    def check_views(self, sent, account):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / "fold"
            root.mkdir()
            state = root / "state.json"
            settings = home / "audit.json"
            settings.write_text(json.dumps({
                "schema": "bianor-audit/1", "roots": {"fold": str(root)},
                "runs_as": None, "admins": ["scribe"], "readers": [], "looks": str(home / "looks.jsonl"),
            }))
            settings.chmod(0o600)

            def read(*args):
                out, err = io.StringIO(), io.StringIO()
                try:
                    code = audit.main(["--settings", str(settings), *args], out, err)
                finally:
                    self.assertEqual(state.read_bytes(), original)
                self.assertEqual(code, 0, err.getvalue())
                return json.loads(out.getvalue())

            for seed in range(10):
                order = [1, 2, 11]
                random.Random(seed).shuffle(order)
                for dates in ([1], order, order[::-1], order):
                    original = snapshot(dates, sent)
                    # Reopen the earlier snapshot after the dates have changed.
                    state.write_bytes(original)
                    expected = [(f"fold/r-{n:010d}", f"crease-{n}") for n in reversed(dates)]
                    rows = read("threads")["threads"]
                    self.assertEqual([(r["thread"], r["message"]) for r in rows],
                                     [(mid, mid) for mid, _ in expected])
                    for mid, body in expected + expected[::-1]:
                        with self.subTest(seed=seed, dates=dates, message=mid):
                            answer = read("words", mid, "--why", "fold")
                            self.assertIs(answer["ok"], True)
                            self.assertEqual(answer["thread"], mid)
                            self.assertEqual(answer["message"], mid)
                            self.assertEqual(answer["body"], body)
                            self.assertEqual(answer["answers"], [])

    def test_eventless(self):
        self.check_views(False)

    def test_sent(self):
        self.check_views(True)
