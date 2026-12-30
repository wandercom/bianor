"""Check message identity when a stored thread has no events."""
import io
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from wake import audit, clock, lifecycle


def snapshot(order, sent, suffix=""):
    requests, events = [], []
    for number in sorted(order):
        created = clock.parse(f"2032-02-{order.index(number) + 1:02d}T00:00:00Z")
        request, history = lifecycle.new_request(
            f"r-{number:010d}", None, "paper", ["ink"], f"Fold {number - 1}",
            f"crease-{number}{suffix}", 60, None, created)
        requests.append(request)
        if sent:
            events.extend(history)
    return json.dumps(dict(node="fold", bots={}, requests=requests, events=events)).encode()


class FoldViews(unittest.TestCase):
    @patch.object(audit, "account", return_value="scribe")
    def check_views(self, sent, account):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)

            def setup(name):
                root = home / name
                root.mkdir()
                settings = home / f"{name}.json"
                settings.write_text(json.dumps({
                    "schema": "bianor-audit/1", "roots": {"fold": str(root)},
                    "runs_as": None, "admins": ["scribe"], "readers": [],
                    "looks": str(home / f"{name}.jsonl"),
                }))
                settings.chmod(0o600)
                return root / "state.json", settings

            live, saved = setup("live"), setup("saved")
            fixtures = {}

            def read(settings, *args):
                out, err = io.StringIO(), io.StringIO()
                try:
                    code = audit.main(["--settings", str(settings), *args], out, err)
                finally:
                    for state, original in fixtures.items():
                        self.assertEqual(state.read_bytes(), original)
                self.assertEqual(code, 0, err.getvalue())
                return json.loads(out.getvalue())

            def check(view, dates, suffix=""):
                state, settings = view
                expected = [(f"fold/r-{n:010d}", f"Fold {n - 1}", f"crease-{n}{suffix}")
                            for n in reversed(dates)]
                rows = read(settings, "threads")["threads"]
                self.assertEqual([(r["thread"], r["message"], r["subject"]) for r in rows],
                                 [(mid, mid, title) for mid, title, _ in expected])
                for mid, title, body in expected + expected[::-1]:
                    with self.subTest(seed=seed, root=state.parent.name, dates=dates, message=mid):
                        answer = read(settings, "words", mid, "--why", "fold")
                        self.assertIs(answer["ok"], True)
                        self.assertEqual(answer["thread"], mid)
                        self.assertEqual(answer["message"], mid)
                        self.assertEqual(answer["subject"], title)
                        self.assertEqual(answer["body"], body)
                        self.assertEqual(answer["answers"], [])

            def store(view, data):
                state, _ = view
                fixtures[state] = data
                state.write_bytes(data)

            for seed in range(10):
                order = [1, 2, 11]
                random.Random(seed).shuffle(order)
                store(live, snapshot([1], sent))
                check(live, [1])
                store(live, snapshot(order, sent))
                check(live, order)
                store(saved, live[0].read_bytes())
                store(live, snapshot(order[::-1], sent, "-updated"))
                check(live, order[::-1], "-updated")
                check(saved, order)
                check(live, order[::-1], "-updated")

    def test_eventless(self):
        self.check_views(False)

    def test_sent(self):
        self.check_views(True)
