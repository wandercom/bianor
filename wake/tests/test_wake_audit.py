"""bianor-audit against real roots: by bot, by thread, who may look, and the stream."""
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

from test_wake_across_support import Across, BODY
from test_wake_contract import action, at, send

AUDIT = str(Path(__file__).resolve().parents[2] / "bin" / "bianor-audit")
ME = pwd.getpwuid(os.geteuid()).pw_name
ANSWER = "Two notes, both small"


class Audit(Across):
    def setUp(self):
        super().setUp()
        self.pair()
        self.listen("a", "Y")
        self.listen("b", "X")
        self.looked = self.home / "looks.jsonl"

    def audit(self, *args, places="ab", admins=(ME,), readers=(), code=0, now=30, **changes):
        chosen = {"schema": "bianor-audit/1", "roots": {p: str(self.root(p)) for p in places},
                  "admins": list(admins), "readers": list(readers), "looks": str(self.looked)}
        path = self.home / "audit.json"
        path.write_text(json.dumps({**chosen, **changes}))
        done = subprocess.run(
            [sys.executable, AUDIT, "--settings", path, *args], cwd=self.home, timeout=20,
            capture_output=True, text=True,
            env=dict(self.environment, BIANOR_WAKE_NOW=at(now).isoformat()))
        self.assertEqual(done.returncode, code, (args, done.stdout, done.stderr))
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout

    def shown(self, *args, **options):
        return json.loads(self.audit(*args, **options))

    def looks(self):
        return [json.loads(line) for line in self.looked.read_text().splitlines()]

    def finished(self):
        """a asks X on b, which takes it and answers; both roots know the end."""
        rid = self.issue()
        for node in "ab":
            self.now[node] = 5
            self.raw(node, "carry", "--mail", self.mail)
        copy = self.ok("b", "status")["open"][0]["id"]
        self.now["b"] = 10
        self.reply("b", "ack", copy)
        self.now["b"] = 12
        self.ok("b", "done", copy, "--bot", "X", "--result", ANSWER)
        self.raw("b", "carry", "--mail", self.mail)
        self.now["a"] = 20
        self.raw("a", "carry", "--mail", self.mail)
        return rid, copy

    def test_one_thread_across_two_machines(self):
        """Catch a thread split in two by a machine, a step counted twice, or words shown in a list."""
        rid, copy = self.finished()
        thread = self.shown("thread", "a/" + rid)
        self.assertEqual({m["message"] for m in thread["messages"]}, {"a/" + rid, "b/" + copy})
        self.assertEqual({m["state"] for m in thread["messages"]}, {"done"})
        once = [(s["kind"], s["bot"]) for s in thread["steps"] if not s["repeat"]]
        self.assertEqual([k for k in once if k[0] in ("sent", "acknowledged", "done")],
                         [("sent", "X@b"), ("acknowledged", "X@b"), ("done", "X@b")])
        for output in (self.audit("thread", "a/" + rid), self.audit("bots"), self.audit("threads"),
                       self.audit("bot", "X@b"), self.audit("export")):
            self.assertNotIn("café", json.dumps(json.loads(output), ensure_ascii=False))
            self.assertNotIn(ANSWER, output)
        self.assertEqual([r["thread"] for r in self.shown("threads")["threads"]], ["a/" + rid])
        export = self.shown("export")
        self.assertEqual(export["threads"][0]["steps"], thread["steps"])

    def test_by_bot(self):
        rid, _copy = self.finished()
        self.now["a"] = 21
        other = self.issue(to="Y", subject="second")
        self.ok("a", *action("decline", other, "Y"))
        rows = {b["bot"]: b for b in self.shown("bots")["bots"]}
        zero = dict(sent=0, asked=0, took=0, done=0, said_no=0, ran_out=0, open=0)
        sender = self.shown("thread", "a/" + rid)["messages"][0]["from"]
        self.assertRegex(sender, "@a$")
        self.assertEqual(rows, {
            sender: dict(zero, bot=sender, sent=2),
            "X@b": dict(zero, bot="X@b", asked=1, took=1, done=1),
            "Y@a": dict(zero, bot="Y@a", asked=1, said_no=1)})
        self.assertEqual([r["subject"] for r in self.shown("bot", "Y@a")["threads"]], ["second"])
        self.assertEqual([r["subject"] for r in self.shown("bot", sender)["threads"]],
                         ["second", "review"])
        since = at(21).isoformat()
        self.assertEqual([r["subject"] for r in self.shown("threads", "--since", since)["threads"]],
                         ["second"])

    def test_late_is_shown_without_changing_the_state(self):
        """Catch an audit that hands a request on, or creates a root, by looking at it."""
        rid = self.issue(to="Y")
        before = (self.root("a") / "state.json").read_bytes()
        self.assertIs(self.shown("threads", now=61)["threads"][0]["late"], True)
        self.assertIs(self.shown("threads", now=60)["threads"][0]["late"], False)
        self.assertEqual((self.root("a") / "state.json").read_bytes(), before)
        self.assertEqual(self.status("a", rid)["state"], "sent")
        self.audit("threads", places="ac", code=1)
        self.assertFalse(self.root("c").exists())

    def test_words_one_message_at_a_time_and_every_look_is_kept(self):
        rid, _copy = self.finished()
        self.audit("words", "a/" + rid, code=2)
        self.audit("words", "a/" + rid, "--why", " \n", code=2)
        self.assertFalse(self.looked.exists())
        shown = self.shown("words", "a/" + rid, "--why", "The review went wrong")
        self.assertEqual(shown["body"], BODY)
        self.assertEqual([(a["kind"], a["bot"], a["words"]) for a in shown["answers"]],
                         [("done", "X@b", ANSWER)])
        self.shown("bot", "X@b")
        self.assertEqual([(l["who"], l["looked_at"], l["about"], l["why"]) for l in self.looks()],
                         [(ME, "words", "a/" + rid, "The review went wrong"),
                          (ME, "bot", "X@b", None)])
        self.assertEqual(self.looked.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.shown("looks")["looks"]), 3)  # its own look included

    def test_nothing_is_shown_when_the_look_cannot_be_kept(self):
        rid = self.issue()
        for command in (("words", "a/" + rid, "--why", "x"), ("bots",), ("export",)):
            self.assertEqual(self.audit(*command, code=1, looks=str(self.home / "no" / "looks")), "")

    def test_who_may_look(self):
        rid = self.issue()
        for command in (("bots",), ("threads",), ("thread", "a/" + rid), ("looks",), ("export",),
                        ("words", "a/" + rid, "--why", "x")):
            answer = json.loads(self.audit(*command, admins=["somebody-else"], readers=[ME], code=3))
            self.assertEqual(answer, {"ok": False, "reason": "not-allowed", "who": ME})
        window = (at(0).isoformat(), at(60).isoformat())
        self.audit("feed", *window, admins=[], readers=[], code=3)
        self.assertIn("a/" + rid, self.audit("feed", *window, admins=[], readers=[ME]))

    def test_the_stream(self):
        """Catch a subject, a word or a changing id in what programs read."""
        rid, _copy = self.finished()
        lines = [json.loads(l) for l in self.audit(
            "feed", at(0).isoformat(), at(60).isoformat()).splitlines()]
        self.assertEqual({frozenset(l) for l in lines}, {frozenset(
            ("schema", "id", "at", "place", "thread", "message", "kind", "bot", "repeat"))})
        self.assertEqual({l["thread"] for l in lines}, {"a/" + rid, None})
        self.assertEqual(len({l["id"] for l in lines}), len(lines))
        self.assertEqual([l["at"] for l in lines], sorted(l["at"] for l in lines))
        pieces = "".join(self.audit("feed", at(x).isoformat(), at(y).isoformat())
                         for x, y in ((0, 10), (10, 60)))
        self.assertEqual([json.loads(l) for l in pieces.splitlines()], lines)

    def test_counts_and_what_is_not_known(self):
        """Catch a missing record read as nothing happened, and a hand-over counted on both machines."""
        self.finished()
        start, end = at(5).isoformat(), at(60).isoformat()
        self.assertEqual(self.shown("count", "sent", at(0).isoformat(), end, places="a"), 1)
        self.assertEqual(self.shown("count", "done", start, end), 1)
        self.assertEqual(self.shown("count", "done", start, end, places="a"), 1)
        self.assertEqual(self.shown("count", "done", start, end, places="b"), 1)
        self.assertEqual(self.shown("count", "declined", start, end), 0)
        self.assertIsNone(self.shown("count", "done", at(-1).isoformat(), end))
        self.assertIsNone(self.shown("count", "done", start, end, places="ac"))
        self.audit("count", "dones", start, end, code=2)
        self.audit("count", "done", end, start, code=2)

    def test_settings_are_checked_whole(self):
        self.issue()
        for wrong in ({"admin": [ME]}, {"schema": "bianor-audit/2"}, {"roots": {}},
                      {"roots": {"a": "relative"}}, {"admins": [""]}, {"looks": "relative"}):
            self.assertEqual(self.audit("bots", code=2, **wrong), "")
        self.audit("bots", code=1, roots={"b": str(self.root("a"))})  # that root is a
        self.assertEqual(self.shown("thread", "a/r-none"),
                         {"ok": False, "reason": "unknown-thread"})


if __name__ == "__main__":
    import unittest
    unittest.main()
