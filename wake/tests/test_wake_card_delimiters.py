"""Offline reply boundaries for the wake unittest discovery step."""
import os
import random
import shlex
import unittest

from test_wake_field_render_orders import arguments
from wake import clock, text

NOW = clock.parse("2025-01-01T00:00:00Z")
REQUEST = {
    "id": "r-0000000000", "from": "rack", "subject": "hat",
    "body": "Pack hat", "ack_by": None,
}
REPLIES = [
    ("ack", []),
    ("decline", ["--reason", "TEXT"]),
    ("done", ["--result", "TEXT"]),
]


class CardDelimiters(unittest.TestCase):
    def check_card(self, block, request, program, root):
        lines = block.splitlines()
        self.assertEqual(lines[-2], "Pack hat")
        self.assertEqual("Handed on from: rail" in lines, bool(request.get("holders")))
        fields = lines[-1].split("`")
        self.assertEqual(len(fields) - 1, 6, lines[-1])
        for command, (verb, extra) in zip(fields[1::2], REPLIES):
            expected = [program, "--root", root, verb, request["id"], "--bot", "stage", *extra]
            decoded = [arg.encode("latin1") for arg in arguments(command)]
            self.assertEqual(decoded, list(map(os.fsencode, expected)))
            if not any(c in program + root for c in "`\n\r"):
                self.assertEqual(command, shlex.join(expected))

    def test_ticket_pair(self):
        for root in ("/props bin", "/props`bin"):
            with self.subTest(root=root):
                block = text.render(REQUEST, "stage", NOW, "/bin/prop", root)
                self.check_card(block, REQUEST, "/bin/prop", root)

    def test_read_orders(self):
        histories = [None, [], [{"bot": "rail"}, {"bot": "stage"}]]
        paths = [
            ("/bin/prop", "/props`bin"),
            ("/bin/pr`op", "/props bin"),
            ("/bin/`prop", "/props`bin"),
            ("/bin/é'%s``prop", "/props`\r\nbin\n\n"),
        ]
        for seed in range(10):
            rng = random.Random(seed)
            for step in range(50):
                index = step % len(paths) if step < 12 else rng.randrange(len(paths))
                program, root = paths[index]
                history = histories[step % 3]
                req = REQUEST.copy()
                if history is not None:
                    req["holders"] = history
                control = dict(req, id="r-0000000001")
                cards = [(req, program, root),
                         (control, program.replace("`", " "), root.replace("`", " "))]
                if rng.randrange(2):
                    cards.reverse()
                with self.subTest(seed=seed, step=step, paths=index):
                    staged = []
                    for card, executable, directory in cards:
                        block = text.render(card, "stage", NOW, executable, directory)
                        self.check_card(block, card, executable, directory)
                        staged.append(block)
                    batch = "".join(text.render(card, "stage", NOW, exe, folder)
                                    for card, exe, folder in cards)
                    self.assertEqual(batch, "".join(staged))
