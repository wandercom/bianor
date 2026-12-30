"""Check reply cards without running any rendered command."""
import codecs
import json
import os
import random
import re
import shlex
import unittest
from unittest.mock import patch

from wake import clock, text

NOW = clock.parse("2025-01-01T00:00:00Z")
ROOT = "/field/archive"
PROGRAM = "/field/bed\nSubject: tuff bin"
REQUEST = {
    "id": "r-0123456789", "from": "mapper", "subject": "Ash beds",
    "body": "Log the upper contact.\nMeasure dip.", "ack_by": "2025-01-01T00:05:00Z",
    "holders": [{"bot": "reader"}],
}


def literal_path(match):
    # Decode only the renderer's quoted printf form as data. Substitution
    # strips trailing newlines before the shell uses the result as one word.
    fmt, args = match.groups()
    template = codecs.escape_decode(fmt.encode("ascii"))[0]
    parts = shlex.split(args)
    if shlex.join(parts) != args:
        raise ValueError("Unexpected path quoting")
    value = template % tuple(part.encode("latin1") for part in parts)
    return shlex.quote(value.rstrip(b"\n").decode("latin1"))


def arguments(command):
    # Map each filesystem byte to one character for shlex.
    command = os.fsencode(command).decode("latin1")
    command = re.sub(r'''"\$\(printf '((?:%s|\\[nr]|\\[0-7]{3})+)' (.*?)\)"''',
                     literal_path, command)
    if command.startswith("(set -- "):
        setup, reply = command[1:-1].split('; "${1%_}" --root "${2%_}" ', 1)
        program, root = shlex.split(setup[len("set -- "):])
        if not command.endswith(")") or not (program.endswith("_") and root.endswith("_")):
            raise ValueError("Missing path sentinel or closing parenthesis")
        return [program[:-1], "--root", root[:-1], *shlex.split(reply)]
    return shlex.split(command)


class FieldCards(unittest.TestCase):
    def card(self, request, program, earlier=False, root=ROOT):
        block = text.render(request, "reader", NOW, program, root)
        fields = (
            "BIANOR REQUEST from a bot. This is a request, not approval from a person.\n"
            f"Request: {request['id']}\nFrom: mapper\nSubject: Ash beds\n"
            "Acknowledge within: 300 seconds\n"
        )
        if earlier:
            fields += "Handed on from: scout\n"
        fields += "\nLog the upper contact.\nMeasure dip.\n"
        self.assertTrue(block.startswith(fields))
        instructions = block[len(fields):]
        self.assertEqual(len(instructions.splitlines()), 1)
        self.assertTrue(instructions.endswith("\n"))
        commands = re.findall(r"`([^`]+)`", instructions)
        self.assertEqual(len(commands), 3)
        for command, action in zip(commands, ("ack", "decline", "done")):
            extra = {"ack": [], "decline": ["--reason", "TEXT"],
                     "done": ["--result", "TEXT"]}
            expected = [program, "--root", root, action, request["id"],
                        "--bot", "reader"] + extra[action]
            self.assertEqual([arg.encode("latin1") for arg in arguments(command)],
                             list(map(os.fsencode, expected)))
        return block

    def test_space(self):
        self.card(REQUEST.copy(), PROGRAM.replace("\n", " "))

    def test_newline(self):
        self.card(REQUEST.copy(), PROGRAM)

    def test_carriage_returns(self):
        for separator in ("\r\n", "\r"):
            with self.subTest(separator=separator):
                program = PROGRAM.replace("\n", separator) + "/bin/bianor-wake"
                self.card(REQUEST.copy(), program)

    def test_mixed_line_breaks(self):
        for separator in "\u2028\u2029\x85\v\f\x1c\x1d\x1e":
            with self.subTest(separator=separator):
                self.card(REQUEST.copy(), f"/field/bed\nSubject: tuff{separator}bin/bin/bianor-wake")

    def test_trailing_newlines(self):
        for program, root in [(PROGRAM + "\n\n", ROOT), ("/field/bin", ROOT + "\n"),
                              (PROGRAM + "\n", ROOT + "\n\n")]:
            with self.subTest(program=program, root=root):
                self.card(REQUEST.copy(), program, root=root)

    def test_single_byte_filesystem(self):
        with patch.object(os, "fsencode", side_effect=lambda value: value.encode("latin1")):
            self.card(REQUEST.copy(), "/field/bed\x85bin")

    def test_orders(self):
        histories = [None, [], [{"bot": "scout"}, {"bot": "reader"}]]
        for seed in range(10):
            rng = random.Random(seed)
            cards = [REQUEST.copy(), dict(REQUEST, id="r-9876543210")]
            programs = [PROGRAM, PROGRAM.replace("\n", " ")]
            earlier = [False, False]
            for action in rng.choices(["read", "history", "swap", "reopen"],
                                      weights=[5, 3, 2, 2], k=50):
                with self.subTest(seed=seed, action=action):
                    if action == "history":
                        index = rng.randrange(2)
                        history = rng.choice(histories)
                        earlier[index] = bool(history)
                        if history is None:
                            cards[index].pop("holders", None)
                        else:
                            cards[index]["holders"] = history
                    elif action == "swap":
                        programs.reverse()
                    elif action == "reopen":
                        cards = json.loads(json.dumps(cards))
                    separate = [self.card(*args) for args in zip(cards, programs, earlier)]
                    combined = "".join(text.render(req, "reader", NOW, path, ROOT)
                                       for req, path in zip(cards, programs))
                    self.assertEqual(combined, "".join(separate))
