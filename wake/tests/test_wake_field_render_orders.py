"""Check reply cards without running any rendered command."""
import codecs
import json
import random
import re
import shlex
import unittest

from wake import clock, text

NOW = clock.parse("2025-01-01T00:00:00Z")
ROOT = "/field/archive"
PROGRAM = "/field/bed\nSubject: tuff bin"
REQUEST = {
    "id": "r-0123456789", "from": "mapper", "subject": "Ash beds",
    "body": "Log the upper contact.\nMeasure dip.", "ack_by": "2025-01-01T00:05:00Z",
    "holders": [{"bot": "reader"}],
}


class FieldCards(unittest.TestCase):
    def card(self, request, program, earlier=False, separator="\n"):
        block = text.render(request, "reader", NOW, program, ROOT)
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
            # Decode the fixed printf form as data, without evaluating shell input.
            if separator in program:
                expression, command = command.split(')" ', 1)
                printf, fmt, *parts = shlex.split(expression[3:])
                self.assertTrue(expression.startswith('"$('))
                if program.count(separator) == 1 and len(program.splitlines()) == 2:
                    escaped = separator.replace("\r", r"\r").replace("\n", r"\n")
                    self.assertEqual(fmt, "%s" + escaped + "%s")
                    self.assertEqual(len(parts), 2)
                self.assertEqual(printf, "printf")
                breaks = fmt.split("%s")
                self.assertEqual((breaks[0], breaks[-1]), ("", ""))
                self.assertEqual(len(parts), len(breaks) - 1)
                path = parts[0]
                for encoded, part in zip(breaks[1:-1], parts[1:]):
                    path += codecs.escape_decode(encoded.encode("ascii"))[0].decode() + part
                argv = [path] + shlex.split(command)
            else:
                argv = shlex.split(command)
            extra = {"ack": [], "decline": ["--reason", "TEXT"],
                     "done": ["--result", "TEXT"]}
            self.assertEqual(argv, [program, "--root", ROOT, action, request["id"],
                                    "--bot", "reader"] + extra[action])
        return block

    def test_space(self):
        self.card(REQUEST.copy(), PROGRAM.replace("\n", " "))

    def test_newline(self):
        self.card(REQUEST.copy(), PROGRAM)

    def test_carriage_returns(self):
        for separator in ("\r\n", "\r"):
            with self.subTest(separator=separator):
                program = PROGRAM.replace("\n", separator) + "/bin/bianor-wake"
                self.card(REQUEST.copy(), program, separator=separator)

    def test_mixed_line_breaks(self):
        for separator in "\u2028\u2029\x85\v\f\x1c\x1d\x1e":
            with self.subTest(separator=separator):
                self.card(REQUEST.copy(), f"/field/bed\nSubject: tuff{separator}bin/bin/bianor-wake")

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
