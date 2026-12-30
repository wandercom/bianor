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

    def audit(self, *args, code=0, **options):
        done = self.run_audit(*args, **options)
        self.assertEqual(done.returncode, code, (args, done.stdout, done.stderr))
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout

    def run_audit(self, *args, places="ab", admins=(ME,), readers=(), now=30,
                  mode=0o600, env=(), **changes):
        chosen = {"schema": "bianor-audit/1", "roots": {p: str(self.root(p)) for p in places},
                  "admins": list(admins), "readers": list(readers), "looks": str(self.looked),
                  "runs_as": None}
        path = self.home / "audit.json"
        path.write_text(json.dumps({**chosen, **changes}))
        path.chmod(mode)
        return subprocess.run(
            [sys.executable, AUDIT, "--settings", path, *args], cwd=self.home, timeout=20,
            capture_output=True, text=True,
            env=dict(self.environment, BIANOR_WAKE_NOW=at(now).isoformat(), **dict(env)))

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
        self.listen("a", "Idle")
        self.assertIn(dict(zero, bot="Idle@a"), self.shown("bots")["bots"])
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

    def test_run_as_another_account(self):
        """Catch settings brought by the person asking, and a name believed on the wrong account."""
        self.issue()
        ana = {"SUDO_USER": "ana"}
        self.shown("bots", admins=["ana"], runs_as=ME, env=ana)
        self.assertEqual([l["who"] for l in self.looks()], ["ana"])
        answer = {"ok": False, "reason": "not-allowed", "who": ME}
        self.assertEqual(self.shown("bots", admins=["ana"], env=ana, code=3), answer)
        self.assertEqual(self.shown("bots", runs_as="somebody-else", env=ana, code=3), answer)
        for mode in (0o620, 0o602):
            self.audit("bots", mode=mode, code=2)

    def test_only_the_receiving_machine(self):
        """Catch one request read as several because each hand-over left a copy."""
        self.listen("b", "Z")
        rid = self.issue(to="X@b,Z@b")
        for bot in "XZ":
            for node in "aab":
                self.now[node] += 5
                self.raw(node, "carry", "--mail", self.mail)
            copy = self.ok("b", "status")["open"][0]["id"]
            if bot == "X":
                self.ok("b", *action("decline", copy, "X"))
                self.raw("b", "carry", "--mail", self.mail)
        window = (at(0).isoformat(), at(60).isoformat())
        for places in ("b", "ab"):
            rows = self.shown("threads", places=places)["threads"]
            self.assertEqual([(r["thread"], r["holder"]) for r in rows], [("a/" + rid, "Z@b")])
            self.assertEqual(self.shown("bot", "X@b", places=places)["threads"], rows)
            tally = {b["bot"]: (b["sent"], b["asked"]) for b in
                     self.shown("bots", places=places)["bots"] if "@b" in b["bot"]}
            self.assertEqual(tally, {"X@b": (0, 1), "Z@b": (0, 1)})
            lines = [json.loads(l) for l in self.audit("feed", *window, places=places).splitlines()]
            self.assertEqual([(l["kind"], l["bot"]) for l in lines if not l["repeat"]
                              and l["kind"] in ("sent", "handed-on", "declined")],
                             [("sent", "X@b"), ("declined", "X@b"), ("handed-on", "Z@b")])

    def test_a_damaged_record_is_not_known(self):
        self.finished()
        state = self.root("a") / "state.json"
        good = json.loads(state.read_text())
        window = (at(1).isoformat(), at(60).isoformat())
        for damage in (lambda d: d["events"][0].pop("kind"), lambda d: d["events"][0].update(at="soon"),
                       lambda d: d.update(events=7), lambda d: d.update(bots=[]),
                       lambda d: d["requests"][0].update(holders=[]),
                       lambda d: d["requests"][0].update(origin="b"),
                       lambda d: d["requests"][0].update(to="X@b"),
                       lambda d: d["requests"][0].update(state="finished"),
                       lambda d: d["requests"].append(d["requests"][0]),
                       lambda d: d["events"][-1].update(kind="dnoe"),
                       lambda d: d["events"][-1].update(request="r-gone")):
            bad = json.loads(json.dumps(good))
            damage(bad)
            state.write_text(json.dumps(bad))
            self.assertIsNone(self.shown("count", "done", *window))
            self.audit("feed", *window, code=1)
            self.assertEqual(self.audit("bots", code=1), "")

    def test_an_error_never_quotes_the_record(self):
        """Catch words that ended up in the wrong field and came out in an error."""
        self.finished()
        state = self.root("a") / "state.json"
        good, secret = json.loads(state.read_text()), "SECRET-words"
        window = (at(1).isoformat(), at(60).isoformat())
        for damage in (lambda d: d["events"][0].update(at=secret),
                       lambda d: d["events"][0].update(kind=secret),
                       lambda d: d["events"][0].update(request=secret),
                       lambda d: d["requests"][0].update(created=secret),
                       lambda d: d["requests"][0].update(state=secret),
                       lambda d: d["events"][0].update(at="0001-01-01T00:00:00+23:00"),
                       lambda d: d["requests"][0].update(to={secret: 1}),
                       lambda d: d["requests"].append(secret),
                       lambda d: d.update(node=secret)):
            bad = json.loads(json.dumps(good))
            damage(bad)
            state.write_text(json.dumps(bad))
            for command in (("count", "done", *window), ("feed", *window), ("bots",), ("export",)):
                done = self.run_audit(*command)
                self.assertEqual(done.returncode, 0 if command[0] == "count" else 1)
                self.assertTrue(done.stderr)
                self.assertNotIn(secret, done.stdout + done.stderr)

    def test_the_person_to_tell_is_words(self):
        """Catch the free text of --escalate in a list, where no reason was given."""
        rid = self.issue(to="Y")
        self.ok("a", *action("decline", rid, "Y"))
        for output in (self.audit("thread", "a/" + rid), self.audit("export")):
            self.assertNotIn("Pat", output)
        last = self.shown("thread", "a/" + rid)["steps"][-1]
        self.assertEqual((last["kind"], last["has_words"], last["detail"]), ("unclaimed", True, None))
        shown = self.shown("words", "a/" + rid, "--why", "Who was told?")
        self.assertIn("Pat", shown["answers"][-1]["words"])

    def test_the_same_bot_asked_twice(self):
        """Catch a second no lost because the first one looks the same."""
        rid = self.issue(to="X@b,X@b")
        for _turn in range(2):
            for node in "aab":
                self.now[node] += 5
                self.raw(node, "carry", "--mail", self.mail)
            copy = self.ok("b", "status")["open"][0]["id"]
            self.ok("b", *action("decline", copy, "X"))
            self.raw("b", "carry", "--mail", self.mail)
        self.raw("a", "carry", "--mail", self.mail)
        self.assertEqual(self.status("a", rid)["state"], "unclaimed")
        window = (at(5).isoformat(), at(60).isoformat())
        self.assertEqual(self.shown("count", "declined", *window), 2)
        state = self.root("b") / "state.json"
        data = json.loads(state.read_text())
        data["events"] = [e for e in data["events"] if (e["request"], e["kind"]) != (copy, "declined")]
        state.write_text(json.dumps(data))
        self.assertEqual(self.shown("count", "declined", *window), 2)

    def test_a_private_word_does_not_change_the_stream(self):
        rid = self.issue(to="Y")
        self.ok("a", *action("decline", rid, "Y"))
        window = (at(0).isoformat(), at(60).isoformat())
        before = self.audit("feed", *window, places="a")
        state = self.root("a") / "state.json"
        data = json.loads(state.read_text())
        for event in data["events"]:
            event["detail"] = event["detail"] and "something else"
        state.write_text(json.dumps(data))
        self.assertEqual(self.audit("feed", *window, places="a"), before)

    def test_half_a_look_is_no_look(self):
        """Catch words shown, or half a line left behind, when the disk is full."""
        rid = self.issue()
        self.shown("bots")
        kept = self.looked.read_bytes()
        settings = self.home / "audit.json"
        limited = subprocess.run(
            [sys.executable, "-c", "import resource, runpy, signal, sys\n"
             "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
             "resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[1]),) * 2)\n"
             "sys.argv = sys.argv[2:]\nrunpy.run_path(sys.argv[0], run_name='__main__')",
             str(len(kept) + 20), AUDIT, "--settings", settings, "words", "a/" + rid, "--why", "x"],
            capture_output=True, text=True, timeout=20, env=self.environment)
        self.assertEqual((limited.returncode, limited.stdout), (1, ""), limited.stderr)
        self.assertEqual(self.looked.read_bytes(), kept)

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
        self.shown("words", "a/r-none", "--why", "x")
        state = self.root("a") / "state.json"
        (self.home / "other name").symlink_to(state)
        os.link(state, self.home / "third name")
        before = state.read_bytes()
        for path in (state, self.root("a") / "looks", self.home / "other name", self.home / "third name"):
            self.audit("bots", code=2, looks=str(path))
        self.assertEqual(state.read_bytes(), before)
        (self.home / "third name").unlink()
        self.audit("bots", code=1, roots={"b": str(self.root("a"))})  # that root is a
        self.assertEqual(self.shown("thread", "a/r-none"),
                         {"ok": False, "reason": "unknown-thread"})
        self.assertEqual([(l["looked_at"], l["about"]) for l in self.looks()],
                         [("words", "a/r-none"), ("thread", "a/r-none")])


if __name__ == "__main__":
    import unittest
    unittest.main()
