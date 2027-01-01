"""Compare chart previews with words read by independent audit processes."""
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

from test_wake_audit import AUDIT, ME
from wake import clock, lifecycle


def tile(number, second):
    return lifecycle.new_request(
        f"r-{number:010d}", None, "kiln", ["studio"], f"Blue tile {number:02d}",
        f"glaze-{number}", 60, None, clock.parse(f"2031-04-05T12:00:{second:02d}Z"))


class ChartReopen(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        root = home / "chart"
        root.mkdir()
        self.state = root / "state.json"
        self.settings = home / "audit.json"
        self.settings.write_text(json.dumps({
            "schema": "bianor-audit/1", "roots": {"chart": str(root)},
            "admins": [ME], "readers": [], "runs_as": None,
            "looks": str(home / "looks.jsonl"),
        }))
        self.settings.chmod(0o600)

    def store(self, requests, events):
        self.state.write_text(json.dumps(dict(node="chart", bots={}, requests=requests,
                                              events=events)))

    def read(self, *args):
        result = subprocess.run(
            [sys.executable, AUDIT, "--settings", self.settings, *args],
            cwd=self.settings.parent, capture_output=True, text=True, timeout=5,
            env={"BIANOR_WAKE_NOW": "2031-04-05T12:00:50Z", "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = json.loads(result.stdout)
        self.assertIs(answer["ok"], True)
        return answer

    def test_first_read(self):
        request, sent = tile(1, 1)
        for events in ([], sent):
            with self.subTest(events=len(events)):
                self.store([request], events)
                detail = self.read("words", "chart/r-0000000001", "--why", "chart")
                self.assertEqual(detail["message"], "chart/r-0000000001")
                self.assertEqual(detail["subject"], "Blue tile 01")
                self.assertEqual(detail["body"], "glaze-1")
                self.assertEqual(detail["answers"], [])

    def test_updates_and_reopening(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                order = random.Random(seed).sample(range(2, 10), 2)
                requests, events, newest = [], [], []
                for second, number in enumerate([1] + order, 1):
                    request, sent = tile(number, second)
                    requests.append(request)
                    if second == 2:
                        events.extend(sent)
                    newest.insert(0, number)
                    self.store(requests, events)
                    before = self.state.read_bytes()
                    rows = self.read("threads")["threads"]
                    self.assertEqual([(r["message"], r["subject"]) for r in rows],
                                     [(f"chart/r-{n:010d}", f"Blue tile {n:02d}") for n in newest])
                    for row, n in zip(rows, newest):
                        for _ in range(2):
                            detail = self.read("words", row["message"], "--why", "chart")
                            self.assertEqual(detail, dict(row, ok=True, body=f"glaze-{n}", answers=[]))
                    self.assertEqual(self.read("threads")["threads"], rows)
                    self.assertEqual(self.state.read_bytes(), before)
