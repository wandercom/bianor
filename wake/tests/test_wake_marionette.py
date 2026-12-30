"""Offline audit reads across replacements of a local state snapshot."""
import io
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wake import audit, clock, lifecycle


NOW = clock.parse("2030-01-01T00:00:00Z")


def request(number, body):
    return lifecycle.new_request(f"r-{number:010d}", None, "sender", ["reader"],
                                 "Écho", body, 60, None, NOW)


class Marionette(unittest.TestCase):
    def setUp(self):
        audit_time = patch.object(audit.clock, "now", return_value=NOW)
        audit_time.start()
        self.addCleanup(audit_time.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "box"
        self.root.mkdir()
        settings = dict(roots={"box": str(self.root)}, admins=["observer"],
                        looks=str(base / "looks"))
        for name, value in (("settings", settings), ("asker", "observer")):
            mock = patch.object(audit, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def write(self, entries):
        state = dict(node="box", bots={}, requests=[r for r, _ in entries],
                     events=[e for _, events in entries for e in events])
        (self.root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def read(self, *args, missing=False):
        out, err = io.StringIO(), io.StringIO()
        code = audit.main(["--settings", "local", *args], out, err)
        if missing and code == 1:
            self.assertEqual(out.getvalue(), "")
            self.assertIn("damaged", json.loads(err.getvalue())["message"])
            return None
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertTrue(result["ok"])
        return result

    def check_history(self, retain, body):
        req, events = request(0, body)
        mid = "box/r-0000000000"
        self.assertEqual([e["kind"] for e in events], ["sent"])
        self.write([(req, events)])
        rows = self.read("threads")["threads"]
        self.assertEqual([(r["message"], r["subject"]) for r in rows], [(mid, "Écho")])
        self.write([(req, events if retain else [])])
        summary = self.read("threads", missing=not retain)
        if summary is not None:
            self.assertEqual(summary["threads"], rows)
        words = self.read("words", mid, "--why", "cue", missing=not retain)
        if words is not None:
            self.assertEqual((words["message"], words["body"], words["answers"]), (mid, body, []))

    def test_retained_sent_event(self):
        for body in ("", "Écho\n  café  "):
            with self.subTest(body=body):
                self.check_history(True, body)

    def test_removed_sent_event(self):
        for body in ("", "Écho\n  café  "):
            with self.subTest(body=body):
                self.check_history(False, body)

    def test_reopen_after_isolated_updates(self):
        for seed in range(10):
            rng = random.Random(seed)
            entries, expected = {}, {}
            for step in range(50):
                number = rng.randrange(5)
                mid = f"box/r-{number:010d}"
                with self.subTest(seed=seed, step=step, message=mid):
                    if mid not in entries or rng.randrange(2):
                        body = f"Body {seed}/{step}\n  café  "
                        req, events = request(number, body)
                        answers = []
                        if rng.randrange(2):
                            reply = f"Reply {seed}/{step}\n✓"
                            events.extend(lifecycle.ack(req, "reader", NOW)[1])
                            events.extend(lifecycle.done(req, "reader", reply, NOW)[1])
                            answers.append(reply)
                        entries[mid] = req, events
                        expected[mid] = body, answers
                        self.write(entries.values())

                    rows = self.read("threads")["threads"]
                    self.assertCountEqual([r["message"] for r in rows], expected.keys())
                    summary = json.dumps(rows, ensure_ascii=False)
                    self.assertNotIn("Body ", summary)
                    self.assertNotIn("Reply ", summary)
                    for key, (body, answers) in expected.items():
                        args = ("words", key, "--why", "cue")
                        words = self.read(*args)
                        self.assertEqual((words["message"], words["body"]), (key, body))
                        self.assertEqual([a["words"] for a in words["answers"]], answers)
                        if key == mid:
                            self.assertEqual(self.read(*args), words)
