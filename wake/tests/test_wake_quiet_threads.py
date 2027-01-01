"""Offline audit reads of stored requests with and without a sent event."""
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

from test_wake_audit import AUDIT, ME
from wake import clock, lifecycle


RID = "r-0000000001"
MESSAGE = "ridge/" + RID
ADMIN = "atlas"


def at(second):
    return f"2031-04-05T12:00:{second:02d}Z"


def sent(rid=RID, second=0):
    return lifecycle.new_request(rid, None, "fern", ["peak"], "survey", "contour",
                                 60, None, clock.parse(at(second)))


class QuietThreads(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        root = home / "ridge"
        root.mkdir()
        self.state = root / "state.json"
        self.looks = home / "looks.jsonl"
        self.settings = home / "audit.json"
        self.settings.write_text(json.dumps({
            "schema": "bianor-audit/1", "roots": {"ridge": str(root)},
            "admins": [ADMIN], "readers": [], "runs_as": ME, "looks": str(self.looks),
        }))
        self.settings.chmod(0o600)

    def store(self, requests, events):
        self.state.write_text(json.dumps(dict(node="ridge", bots={}, requests=requests,
                                              events=events)))

    def log(self):
        return self.looks.read_text().splitlines() if self.looks.exists() else []

    def audit(self, *args, error=None):
        before, previous = self.state.read_bytes(), self.log()
        # Exercise the delegated identity path locally, without invoking sudo.
        result = subprocess.run(
            [sys.executable, AUDIT, "--settings", self.settings, *args],
            cwd=self.settings.parent, capture_output=True, text=True, timeout=5,
            env={"SUDO_USER": ADMIN, "BIANOR_WAKE_NOW": at(50), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(result.returncode, 2 if error else 0,
                         (args, result.stdout, result.stderr, self.log()))
        if error:
            self.assertEqual(result.stdout, "")
            self.assertIn(error, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(self.log(), previous)
            return
        self.assertEqual(result.stderr, "")
        if args[0] == "feed":
            self.assertEqual(self.log(), previous)
            return [json.loads(line) for line in result.stdout.splitlines()]
        lines = self.log()
        self.assertEqual(lines[:-1], previous)
        self.assertEqual(len(lines), len(previous) + 1)
        look = json.loads(lines[-1])
        clock.parse(look.pop("at"))
        self.assertEqual(look, dict(who=ADMIN, looked_at=args[0],
                                    about=args[1] if len(args) > 1 else None,
                                    why="map" if args[0] == "words" else None))
        return json.loads(result.stdout)

    def test_words_as_first_and_only_read(self):
        request, _ = sent()
        self.store([request], [])
        answer = self.audit("words", MESSAGE, "--why", "map")
        self.assertIs(answer["ok"], True)
        self.assertEqual(answer["message"], MESSAGE)
        self.assertEqual(answer["body"], "contour")
        self.assertEqual(answer["answers"], [])

    def test_views_agree(self):
        request, events = sent()
        for count in (None, 1, 0):
            with self.subTest(events=count):
                self.store([] if count is None else [request], events if count else [])
                export = self.audit("export")
                thread = self.audit("thread", MESSAGE)
                self.assertIs(export["ok"], True)
                if count is None:
                    self.assertEqual(export["threads"], [])
                    self.assertEqual(thread, dict(ok=False, reason="unknown-thread"))
                    self.assertEqual(self.audit("words", MESSAGE, "--why", "map"),
                                     dict(ok=False, reason="unknown-message"))
                    continue
                view, = export["threads"]
                self.assertEqual(thread, dict(view, ok=True))
                self.assertEqual(view["thread"], MESSAGE)
                row, = view["messages"]
                self.assertEqual(row["message"], MESSAGE)
                self.assertEqual(row["state"], "sent")
                self.assertNotIn("contour", json.dumps(export))
                self.assertEqual([s["kind"] for s in view["steps"]], ["sent"] * count)
                self.assertEqual(self.audit("words", MESSAGE, "--why", "map"),
                                 dict(row, ok=True, body="contour", answers=[]))

    def test_blank_options_and_unknown_group(self):
        request, _ = sent()
        self.store([request], [])
        for blank in ("", "   "):
            self.audit("words", MESSAGE, "--why", blank, error="--why must say something")
            self.audit("export", "--since", blank, error="--since")
        self.audit("groups", "valley", error="invalid choice")
        self.assertEqual(self.audit("thread", "valley/" + RID),
                         dict(ok=False, reason="unknown-thread"))

    def test_adjacent_feed_windows(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                sizes = [0, 1, 3, 4]
                rng.shuffle(sizes)
                requests, events, windows = [], [], []
                for start, size in zip(range(0, 40, 10), sizes):
                    expected = []
                    offsets = [0] + sorted(rng.sample(range(1, 10), max(0, size - 1)))
                    for offset in offsets[:size]:
                        rid = f"r-{len(requests) + 1:010d}"
                        request, steps = sent(rid, start + offset)
                        requests.append(request)
                        events.extend(steps)
                        expected.append((at(start + offset), "ridge/" + rid, "sent"))
                    windows.append((start, expected))
                self.store(requests, events)
                for start, expected in windows:
                    rows = self.audit("feed", at(start), at(start + 10))
                    self.assertEqual([(r["at"], r["message"], r["kind"]) for r in rows],
                                     expected)


if __name__ == "__main__":
    unittest.main()
