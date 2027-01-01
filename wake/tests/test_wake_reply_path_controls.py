"""Decode the three replies after offline tmux cleanup, without running them."""
import os
from pathlib import Path
import random
import runpy
import shlex
import unicodedata
import unittest

from wake import clock, text
from wake.errors import StoreError, shown
from wake.tests.test_wake_field_render_orders import arguments

clean = runpy.run_path(str(Path(__file__).resolve().parents[1] / "adapters/tmux-type"))["clean"]
NOW = clock.parse("2025-01-01T00:00:00Z")
REPLIES = (("ack", []), ("decline", ["--reason", "TEXT"]), ("done", ["--result", "TEXT"]))


def request(name, layout, description):
    message = f"cannot read {name}:{layout}loose leg"
    if description:
        message += "\n" + description
    return {
        "id": "r-0000000001", "from": "tray", "subject": name, "ack_by": None,
        "body": shown(StoreError(message))["message"],
    }


class ReplyPathControls(unittest.TestCase):
    def check_replies(self, req, program, root, ordinary=False):
        block = text.render(req, "rack", NOW, program, root)
        body, replies = clean(block).split("\n\n", 1)[1].rsplit("\n", 1)
        self.assertEqual(body, req["body"])
        fields = replies.split("`")
        self.assertEqual(len(fields), 7)
        for command, (verb, extra) in zip(fields[1::2], REPLIES):
            expected = [program, "--root", root, verb, req["id"], "--bot", "rack", *extra]
            self.assertEqual([arg.encode("latin1") for arg in arguments(command)],
                             list(map(os.fsencode, expected)))
            if ordinary:
                self.assertEqual(command, shlex.join(expected))

    def test_seeded_previews(self):
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                name = rng.choice(("chair.json", "stool.json"))
                layout = rng.choice((" ", "\n  "))
                description = rng.choice(("", "x" * 120))
                req = request(name, layout, description)
                program, root = rng.choice((
                    ("/set/view1", "/set/oak\t1"),
                    ("/set/view\t1", "/set/oak1"),
                    ("/set/view\t1", "/set/oak\t1"),
                ))
                with self.subTest(seed=seed, step=step, program=program, root=root):
                    self.check_replies(req, program, root)
                    self.check_replies(req, program.replace("\t", " "), root.replace("\t", " "),
                                       ordinary=True)

    def test_non_nul_controls(self):
        controls = "".join(chr(n) for n in range(1, 160) if unicodedata.category(chr(n)) == "Cc")
        self.assertEqual(clean("a" + controls + "b"), "a\nb")
        self.check_replies(request("chair.json", " ", ""), "/set/view" + controls + "1",
                           "/set/oak`\t1\n")
